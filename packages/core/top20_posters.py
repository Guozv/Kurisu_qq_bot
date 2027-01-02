"""Durable poster work, shared across Top 20 subscribers."""

import asyncio
import json
import uuid
from contextlib import closing
from pathlib import Path

from packages.core.model_center import pins
from packages.core.model_center.runtime import track
from . import top20_art as art

SCHEMA = """
CREATE TABLE IF NOT EXISTS top20_cards(
 year INTEGER, rank INTEGER, original BLOB, source TEXT, art BLOB, fan BLOB,
 info TEXT DEFAULT '{}', model TEXT, prompt_version TEXT, version INTEGER DEFAULT 0,
 state TEXT DEFAULT 'fetch', error TEXT DEFAULT '', attempts INTEGER DEFAULT 0,
 due REAL DEFAULT 0, PRIMARY KEY(year,rank));
CREATE TABLE IF NOT EXISTS top20_targets(
 year INTEGER, rank INTEGER, gid INTEGER, subscribed REAL, expires REAL,
 PRIMARY KEY(year,rank,gid));
CREATE TABLE IF NOT EXISTS top20_sends(
 key TEXT PRIMARY KEY, year INTEGER, rank INTEGER, gid INTEGER, subscribed REAL,
 kind TEXT, version INTEGER, manual INTEGER);
"""


def enabled(c, key):
    row = c.execute("SELECT value FROM state WHERE namespace='top20_cards' AND key=?", (str(key),)).fetchone()
    return json.loads(row[0]) is True if row else key != "auto"


def schedule(c, year, rank, group, now, *, bot=None, revision=None):
    if enabled(c, group) and (year, rank) != (2026, 20):  # first card is a private sample
        created = c.execute("INSERT OR IGNORE INTO top20_cards(year,rank) VALUES(?,?)", (year, rank))
        if bot and created.rowcount:
            pins.remember(c, bot, "top20_inspect", f"{year}:{rank}", revision=revision)
        c.execute(
            "INSERT OR IGNORE INTO top20_targets SELECT ?,?,group_id,created_at,? FROM cs_top20_subscriptions WHERE group_id=?",
            (year, rank, now + 86400, group),
        )


def queue(service, c, year, rank, gid, kind, manual=False):
    if kind not in ("original", "fan") or not service._enabled(c) or gid not in service._allowed_groups(c):
        return False
    sub = c.execute("SELECT created_at FROM cs_top20_subscriptions WHERE group_id=?", (gid,)).fetchone()
    if not sub or not enabled(c, gid) or (kind == "fan" and not manual and not enabled(c, "auto")):
        return False
    where = f"{kind} IS NOT NULL" + (" AND state='ready'" if kind == "fan" and not manual else "")
    card = c.execute(
        f"SELECT version FROM top20_cards WHERE year=? AND rank=? AND {where}", (year, rank)
    ).fetchone()
    if not card:
        return False
    key = f"cs:top20:{year}:{rank}:group:{gid}:{kind}"
    if manual:
        key += ":" + uuid.uuid4().hex
    if not c.execute(
        "INSERT OR IGNORE INTO top20_sends VALUES(?,?,?,?,?,?,?,?)",
        (key, year, rank, gid, sub[0], kind, card[0], int(manual)),
    ).rowcount:
        return False
    service.db.enqueue(key, "group", gid, key, service.clock() + 21600, c, message_format="image")
    return True


def asset(service, row):
    if row["target_kind"] != "group" or row["message_format"] != "image" or row["body"] != row["dedupe_key"]:
        return None
    with closing(service.db.connect()) as c:
        gid = row["target_id"]
        if not service._enabled(c) or gid not in service._allowed_groups(c) or not enabled(c, gid):
            return None
        result = c.execute(
            """SELECT s.kind,s.manual,a.state,CASE WHEN s.kind='original' THEN a.original
            WHEN s.version=a.version THEN a.fan END AS image,a.info
            FROM top20_sends s JOIN top20_cards a USING(year,rank)
            JOIN cs_top20_subscriptions t ON t.group_id=s.gid AND t.created_at=s.subscribed
            WHERE s.key=? AND s.gid=?""",
            (row["dedupe_key"], gid),
        ).fetchone()
        if not result or not result["image"]:
            return None
        if result["kind"] == "fan":
            if not result["manual"] and (not enabled(c, "auto") or result["state"] != "ready"):
                return None
            return result["image"], "偷谱榜 · 娱乐二创｜" + json.loads(result["info"])["comment"]
        return result["image"], ""


def dispatch(service, c, now):
    for t in c.execute(
        """SELECT t.* FROM top20_targets t JOIN cs_top20_subscriptions s
        ON s.group_id=t.gid AND s.created_at=t.subscribed WHERE t.expires>?""",
        (now,),
    ).fetchall():
        y, r, g = t["year"], t["rank"], t["gid"]
        key = f"cs:top20:{y}:{r}:group:{g}"

        def sent(k):
            return c.execute("SELECT 1 FROM outbox WHERE dedupe_key=? AND status='sent'", (k,)).fetchone()

        if sent(key):
            queue(service, c, y, r, g, "original")
            if sent(key + ":original"):
                queue(service, c, y, r, g, "fan")


def _has_target(service, c, pair, now):
    groups = c.execute(
        """SELECT t.gid FROM top20_targets t JOIN cs_top20_subscriptions s
        ON t.gid=s.group_id AND s.created_at=t.subscribed
        WHERE t.year=? AND t.rank=? AND t.expires>?""",
        (*pair, now),
    )
    allowed = service._allowed_groups(c)
    return any(g[0] in allowed and enabled(c, g[0]) for g in groups)


async def tick(service, gpt):
    now = service.clock()
    keyfile = Path(service.settings.chatgpt_search_dir) / "top20-image.key"
    # Only skip obviously idle queues. Authorization, leases and subscription checks
    # are repeated under the write transaction before dispatching any work.
    with closing(service.db.connect()) as c:
        if not service._enabled(c):
            return
        auto = enabled(c, "auto")
        if not c.execute(
            """SELECT 1 FROM top20_targets WHERE expires>?
               UNION ALL SELECT 1 FROM top20_cards WHERE
                 (due<=? AND (state IN ('fetch','manual') OR (state='generate' AND ?)))
                 OR (state='config' AND ?) LIMIT 1""",
            (now, now, auto, auto and keyfile.is_file()),
        ).fetchone():
            return
    with service.db.transaction() as c:
        if not service._enabled(c):
            return
        dispatch(service, c, now)
        auto = enabled(c, "auto")
        if auto and keyfile.is_file():
            c.execute("UPDATE top20_cards SET state='generate',error='' WHERE state='config'")
        row = c.execute(
            """SELECT e.*,a.state,a.info,a.original,a.version,a.attempts FROM top20_cards a
          JOIN cs_top20_entries e USING(year,rank) WHERE due<=? AND
          (state IN ('fetch','manual') OR (state='generate' AND ?))
          ORDER BY state='fetch' DESC,year DESC,rank ASC LIMIT 1""",
            (now, auto),
        ).fetchone()
        if not row:
            return
        pair = (row["year"], row["rank"])
        ident = f"{row['year']}:{row['rank']}"
        bot = service.settings.bot_qq
        revision = pins.recall(c, bot, "top20_inspect", ident)
        # Initial automatic acquisitions have subscriber targets. Explicit admin
        # acquisitions either start with no targets or increment the card version.
        automatic = row["state"] == "generate" or (
            row["state"] == "fetch" and not row["version"] and c.execute(
                "SELECT 1 FROM top20_targets WHERE year=? AND rank=? LIMIT 1", pair
            ).fetchone() is not None
        )
        if automatic and not _has_target(service, c, pair, now):
            c.execute("UPDATE top20_cards SET state='archived' WHERE year=? AND rank=?", pair)
            pins.forget(c, bot, "top20_inspect", ident)
            return
        c.execute("UPDATE top20_cards SET due=? WHERE year=? AND rank=?", (now + 420, *pair))
    try:
        if row["state"] == "fetch":
            def allowed():
                with closing(service.db.connect()) as conn:
                    return service._enabled(conn) and (
                        not automatic or _has_target(service, conn, pair, service.clock())
                    )

            with pins.pinned(revision):
                async with asyncio.timeout(180):
                    raw, url, info = await art.official(service.source, gpt, row, allowed=allowed)
            with service.db.transaction() as c:
                if not service._enabled(c) or (automatic and not _has_target(service, c, pair, service.clock())):
                    c.execute("UPDATE top20_cards SET state='archived' WHERE year=? AND rank=?", pair)
                    pins.forget(c, bot, "top20_inspect", ident)
                    return
                c.execute(
                    """UPDATE top20_cards SET original=?,source=?,info=?,state='generate',due=0,
                   attempts=0,error='' WHERE year=? AND rank=? AND state='fetch'""",
                    (raw, url, json.dumps(info, ensure_ascii=False), *pair),
                )
                pins.forget(c, bot, "top20_inspect", ident)
                dispatch(service, c, service.clock())
            return
        if not keyfile.is_file():
            with service.db.transaction() as c:
                updated = c.execute(
                    "UPDATE top20_cards SET state='config',due=0,error='待上传二创底图（或配置图片 API）' "
                    "WHERE year=? AND rank=? AND version=? AND state IN ('generate','manual')",
                    (*pair, row["version"]),
                ).rowcount
                if updated and service.settings.owner_qq:
                    service.db.enqueue(
                        "top20notice:missing-image-key",
                        "private",
                        service.settings.owner_qq,
                        "偷谱榜未配置独立图片 API：可直接在管理页下载 HLTV 原图并复制提示词，用 Gemini 生成二创底图后上传自动排版；官方海报照常推送。",
                        now + 86400,
                        c,
                    )
            return
        async with asyncio.timeout(260):
            if json.loads(row["info"]).get("layout") != "left65":
                raise ValueError("unknown layout")
            key = keyfile.read_text().strip()
            with track("cs.poster", "global", "image", art.MODEL):
                background = await art.generate(key, row["original"])
            fan = await asyncio.to_thread(art.compose, background, json.loads(row["info"]), row["original"])
        with service.db.transaction() as c:
            c.execute(
                """UPDATE top20_cards SET art=?,fan=?,model=?,prompt_version=?,version=version+1,
                state='ready',error='',attempts=0,due=0 WHERE year=? AND rank=? AND version=?""",
                (background, fan, art.MODEL, art.VERSION, *pair, row["version"]),
            )
            dispatch(service, c, service.clock())
    except Exception as exc:
        # Only automatically retry read-only acquisition. A lost image response may have been billed.
        retry = row["state"] == "fetch" and row["attempts"] < 3
        with service.db.transaction() as c:
            if not retry:
                pins.forget(c, bot, "top20_inspect", ident)
            c.execute(
                """UPDATE top20_cards SET state=?,error=?,attempts=attempts+1,due=?
                WHERE year=? AND rank=? AND version=?""",
                (
                    "fetch" if retry else "failed",
                    type(exc).__name__,
                    service.clock() + 60 * 2 ** row["attempts"] if retry else 0,
                    *pair,
                    row["version"],
                ),
            )
