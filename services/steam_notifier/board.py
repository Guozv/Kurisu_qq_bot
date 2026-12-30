"""Immutable Steam editions and per-requester ten-minute selections."""
import hashlib
import json
import logging
import re
import time
from contextlib import closing
from dataclasses import asdict

from packages.core.outbound_media import MediaReply
from . import cards
from .board_data import ALIASES, PAGE_SIZE, normalized
from .queries import SteamFilters, selector_appid

SCHEMA = """
CREATE TABLE IF NOT EXISTS steam_editions(id INTEGER PRIMARY KEY, published REAL NOT NULL);
CREATE TABLE IF NOT EXISTS steam_edition_games(
 edition INTEGER NOT NULL REFERENCES steam_editions(id) ON DELETE CASCADE,
 appid INTEGER NOT NULL, eligible INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(edition,appid));
CREATE TABLE IF NOT EXISTS steam_edition_names(
 edition INTEGER NOT NULL REFERENCES steam_editions(id) ON DELETE CASCADE,
 name TEXT NOT NULL, appid INTEGER NOT NULL, PRIMARY KEY(edition,name,appid));
CREATE TABLE IF NOT EXISTS steam_edition_images(
 edition INTEGER NOT NULL REFERENCES steam_editions(id) ON DELETE CASCADE,
 mode TEXT NOT NULL, ids TEXT NOT NULL, png BLOB NOT NULL, PRIMARY KEY(edition,mode));
CREATE TABLE IF NOT EXISTS steam_selections(
 scope TEXT PRIMARY KEY, edition INTEGER NOT NULL, expires REAL NOT NULL, payload TEXT NOT NULL);
"""
TITLES = {"deals": "Steam 国区优惠精选", "low": "Steam 国区史低精选"}


def pages_for(games, mode, filters, now):
    result = []
    for g in games:
        if not g["eligible"] or g["valid_until"] <= now:
            continue
        if mode == "low" and g["low_label"] not in ("平史低", "新史低"):
            continue
        if mode == "deals" and g["discount"] < 30:
            continue
        if (filters.budget is not None and g["price"] > filters.budget
                or g["price"] < filters.minimum or filters.genre and filters.genre not in g["genre_ids"]
                or any(getattr(filters, flag) and not g[flag] for flag in ("single", "online", "chinese"))):
            continue
        result.append(g)
    result.sort(key=lambda g: (g["low_label"] in ("上次记录", "待核"), -g["score"], -g["review_count"], g["appid"]))
    pages = [result[i:i+PAGE_SIZE] for i in range(0, len(result), PAGE_SIZE)]
    for page in pages:
        if filters.order == "discount":
            page.sort(key=lambda g: (-g["discount"], g["price"], g["appid"]))
        elif filters.order == "price":
            page.sort(key=lambda g: (g["price"], -g["score"], g["appid"]))
    return pages


def render_safe(*args):
    try:
        return cards.render(*args)
    except (ValueError, OSError, RuntimeError):
        logging.getLogger("steam").exception("Steam sheet rendering failed")
        return None


class Board:
    def __init__(self, db, *, remember=True):
        self.db = db
        self.remember = remember

    def published(self):
        with closing(self.db.connect()) as c:
            return c.execute("SELECT coalesce(max(published),0) FROM steam_editions").fetchone()[0]

    def publish(self, games, timestamp):
        game_rows, names, previews = [], [], []
        for g in games:
            game_rows.append((g["appid"], int(g["eligible"]), json.dumps(g, ensure_ascii=False)))
            for word in {g["title"], g["store_title"], g["english"], *ALIASES.get(g["appid"], ())}:
                if word:
                    names.append((normalized(word), g["appid"]))
        for mode, title in TITLES.items():
            pages = pages_for(games, mode, SteamFilters(), timestamp)
            if pages:
                image = render_safe(title, pages[0], timestamp, 1, len(pages))
                if image:
                    previews.append((mode, json.dumps([g["appid"] for g in pages[0]]), image))
        with self.db.transaction() as c:
            version = c.execute("INSERT INTO steam_editions(published) VALUES(?)", (timestamp,)).lastrowid
            c.executemany("INSERT INTO steam_edition_games VALUES(?,?,?,?)",
                          ((version, *row) for row in game_rows))
            c.executemany("INSERT OR IGNORE INTO steam_edition_names VALUES(?,?,?)",
                          ((version, *row) for row in names))
            c.executemany("INSERT INTO steam_edition_images VALUES(?,?,?,?)", ((version, *row) for row in previews))
            c.execute("DELETE FROM steam_selections WHERE expires<=?", (timestamp,))
            c.execute("DELETE FROM steam_editions WHERE published<? AND id NOT IN (SELECT edition FROM steam_selections)",
                      (timestamp - 3600,))

    def save(self, scope, version, now, payload):
        if not self.remember:
            return
        with self.db.transaction() as c:
            c.execute("INSERT INTO steam_selections VALUES(?,?,?,?) ON CONFLICT(scope) DO UPDATE SET "
                      "edition=excluded.edition,expires=excluded.expires,payload=excluded.payload",
                      (scope, version, now + 600, json.dumps(payload, ensure_ascii=False)))

    @staticmethod
    def scope_key(query):
        return hashlib.sha256(json.dumps([query.scope.bot_id, query.scope.kind, query.scope.target_id,
                                          query.user_id]).encode()).hexdigest()

    def remember_choices(self, query, games, now):
        with closing(self.db.connect()) as c:
            version = c.execute("SELECT max(id) FROM steam_editions").fetchone()[0] or 0
        self.save(self.scope_key(query), version, now, {"mode": "choice", "ids": [g["appid"] for g in games],
                                                       "cold": {str(g["appid"]): g for g in games}})

    def respond(self, query, now=None):
        now = time.time() if now is None else now
        # All fields are part of the scope, including the individual in group chats.
        scope = self.scope_key(query)
        with closing(self.db.connect()) as c:
            c.execute("BEGIN")
            current = c.execute("SELECT id,published FROM steam_editions ORDER BY id DESC LIMIT 1").fetchone()
            version, published = current or (0, now)
            page, filters, mode = query.page, query.filters, query.mode
            continued = mode in ("detail", "next", "swap", "text")
            if continued:
                row = c.execute("SELECT s.edition,coalesce(e.published,0),s.payload FROM steam_selections s "
                                "LEFT JOIN steam_editions e ON e.id=s.edition WHERE s.scope=? AND s.expires>?",
                                (scope, now)).fetchone()
                if not row:
                    return "本人的选择已过期，请重新发送 #steam 优惠 或游戏名。"
                version, published, payload = row
                ctx = json.loads(payload)
                if mode == "detail":
                    n = int(query.selector)
                    if not 1 <= n <= len(ctx["ids"]):
                        return f"请选择 1–{len(ctx['ids'])} 的编号。"
                    selected = c.execute("SELECT data FROM steam_edition_games WHERE edition=? AND appid=?",
                                         (version, ctx["ids"][n-1])).fetchone()
                    g = json.loads(selected[0]) if selected else ctx.get("cold", {}).get(str(ctx["ids"][n-1]))
                    return cards.short_detail(g, now) if g else "此条目已失效，请重新查询。"
                if ctx["mode"] not in TITLES:
                    return "请用 #steam 详情 编号 选择游戏，或 #steam 优惠 打开榜单。"
                mode, filters = ctx["mode"], SteamFilters(**ctx["filters"])
                page = ctx["page"] + int(query.mode in ("next", "swap"))
            if mode == "lookup":
                return self.lookup(c, query.selector, scope, version, now)
            if not version:
                return "Steam 精选榜正在准备，请稍后再试。"
            rows = c.execute("SELECT data FROM steam_edition_games WHERE edition=? AND eligible=1", (version,))
            pages = pages_for((json.loads(r[0]) for r in rows), mode, filters, now)
            if not pages:
                return "当前没有满足条件且仍有效的精选，试试 #steam 优惠 或放宽预算。"
            if page > len(pages):
                if query.mode == "swap":
                    page = 1
                else:
                    return f"当前结果共{len(pages)}页。发送 #steam 换一批 可回到第一页。"
            games = pages[page-1]
            ids = [g["appid"] for g in games]
            image = None
            if query.mode != "text" and page == 1:
                hit = c.execute("SELECT png FROM steam_edition_images WHERE edition=? AND mode=? AND ids=?",
                                (version, mode, json.dumps(ids))).fetchone()
                image = hit[0] if hit else None
        self.save(scope, version, now, {"mode": mode, "filters": asdict(filters), "page": page, "ids": ids})
        title = TITLES[mode]
        plain = cards.text_page(title, games, page, len(pages))
        if query.mode == "text":
            return plain
        image = image or render_safe(title, games, published, page, len(pages))
        if not image:
            return plain
        return MediaReply(text=cards.summary(title, games, page, len(pages), sum(map(len, pages))),
                          image=image, rejected_text=plain)

    def lookup(self, c, selector, scope, version, now):
        if not selector or len(selector) > 200:
            raise ValueError("请提供不超过200字符的游戏名、AppID或Steam链接。")
        term = normalized(selector)
        explicit = re.fullmatch(r"appid\s+([1-9]\d{0,9})", selector, re.I)
        appid = selector_appid(explicit[1] if explicit else selector)
        if appid is not None and (explicit or selector != "2077"):
            hits = c.execute("SELECT data FROM steam_edition_games WHERE edition=? AND appid=?", (version, appid))
        else:
            hits = c.execute("SELECT g.data FROM steam_edition_names n JOIN steam_edition_games g "
                             "ON n.edition=g.edition AND n.appid=g.appid WHERE n.edition=? AND n.name=? "
                             "ORDER BY g.appid LIMIT 5", (version, term))
        games = [json.loads(row[0]) for row in hits]
        if not games:
            return None
        if len(games) == 1:
            return cards.short_detail(games[0], now)
        # Release the read snapshot before the cursor write (also works on a non-WAL test database).
        c.commit()
        self.save(scope, version, now, {"mode": "choice", "ids": [g["appid"] for g in games]})
        choices = "\n".join(f"{n}. {g['title']} · {g['english'] or g['appid']}" for n, g in enumerate(games, 1))
        return "找到多个游戏本体：\n" + choices + "\n发送 #steam 详情 编号（10分钟内）。"
