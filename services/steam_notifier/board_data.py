"""Build a CN/Steam-only edition in the elected Steam worker."""
import asyncio
import json
import logging
import re
import time
from datetime import date, datetime
from uuid import UUID

from bs4 import BeautifulSoup

from .cards import ZONE
from .catalog import SteamDataError, review_summary
from .pricing import price_cents
from .queries import wilson

PAGE_SIZE = 16
PRICE_WINDOW = 2 * 3600
HISTORY_WINDOW = 24 * 3600
ALIASES = {
    1086940: ("博德之门3", "博德之门三", "博德3", "Baldur's Gate 3", "BG3"),
    2358720: ("黑神话：悟空", "黑神话", "Black Myth: Wukong"),
    1091500: ("赛博朋克 2077", "赛博朋克", "2077", "Cyberpunk 2077"),
    367520: ("空洞骑士", "Hollow Knight"),
    620: ("传送门2", "Portal 2"),
    2246340: ("怪物猎人：荒野", "怪猎", "怪猎荒野", "Monster Hunter Wilds"),
    582010: ("怪物猎人：世界", "怪猎", "怪猎世界", "Monster Hunter: World"),
    1446780: ("怪物猎人：崛起", "怪猎", "怪猎崛起", "Monster Hunter Rise"),
}

GRADES = ("好评如潮", "特别好评", "多半好评", "好评", "褒贬不一", "多半差评", "特别差评", "差评如潮", "差评")
EXTRA = re.compile(r"\b(?:soundtrack|demo|playtest|dedicated server|prologue)\b|原声带|试玩版|专用服务器", re.I)


def normalized(name):
    import unicodedata
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", name).casefold())


def uuid_string(value):
    try:
        return str(UUID(value)) if isinstance(value, str) else None
    except ValueError:
        return None


def read_cache(db):
    conn = db.connect()
    try:
        cache = {k: json.loads(v) for k, v in conn.execute(
            "SELECT key,value FROM state WHERE namespace='steam_query_cache'")}
        offers = {r["game_id"]: dict(r) for r in conn.execute(
            "SELECT * FROM steam_prices WHERE active=1 AND country='CN' AND currency='CNY'")}
    finally:
        conn.close()
    return cache, offers


async def listings(catalog, lang):
    """Use one bounded store search per page, including localized titles and official tooltips."""
    async def fetch():
        rows = {}
        for start in range(0, catalog.settings.steam_query_candidate_limit, 50):
            d = await catalog.request("https://store.steampowered.com/search/results/", params={
                "cc": "cn", "l": lang, "filter": "topsellers", "specials": "1", "category1": "998",
                "start": start, "count": 50, "infinite": "1"})
            if not isinstance(d, dict) or not isinstance(d.get("results_html"), str):
                raise SteamDataError("format")
            nodes = BeautifulSoup(d["results_html"], "html.parser").select("a.search_result_row")
            for node in nodes:
                match = re.search(r"/app/(\d+)(?:/|$)", node.get("href", ""))
                appid = node.get("data-ds-appid", "")
                title = node.select_one(".title")
                if not match or match[1] != appid or not title:
                    continue
                badge = node.select_one(".search_review_summary")
                tip = badge.get("data-tooltip-html", "") if badge else ""
                grade = BeautifulSoup(tip, "html.parser").get_text("|", strip=True).split("|")[0].strip()
                tags = re.findall(r"\d+", node.get("data-ds-tagids", ""))[:10]
                rows[appid] = {"title": title.get_text(" ", strip=True)[:200], "tags": tags,
                               "grade": grade if grade in GRADES else "", "reviews": review_summary(tip)}
            if len(nodes) < 50:
                break
        return rows
    return await catalog.cache.load(catalog.cache.key("board_store", lang), 3600, fetch)


async def store_extras(catalog):
    async def cached(kind, url, ttl, transform):
        async def fetch():
            return transform(await catalog.request(url))
        return await catalog.cache.load(catalog.cache.key("board_extra", kind), ttl, fetch)

    def tags(raw):
        if not isinstance(raw, list):
            raise SteamDataError("format")
        return {str(x["tagid"]): x["name"] for x in raw if isinstance(x, dict)
                and isinstance(x.get("name"), str) and isinstance(x.get("tagid"), int)}

    def specials(raw):
        if not isinstance(raw, dict):
            raise SteamDataError("format")
        return {str(x["id"]): x for x in raw.get("specials", {}).get("items", [])
                if isinstance(x, dict) and x.get("type") == 0 and x.get("currency") == "CNY"
                and type(x.get("id")) is int}

    out = []
    for operation in (lambda: listings(catalog, "schinese"), lambda: listings(catalog, "english"),
                      lambda: cached("tags", "https://store.steampowered.com/tagdata/populartags/schinese", 604800, tags),
                      lambda: cached("sale", "https://store.steampowered.com/api/featuredcategories/?cc=cn&l=schinese",
                                     3600, specials)):
        try:
            out.append(await operation())
        except SteamDataError:
            out.append({})
    return out


def load_sources(service, cache):
    state = service.db.get_state("steam_board", "sources", {})
    mapping, infos = state.get("map", {}), {}
    for key, entry in cache.items():
        info = entry.get("data")
        if key.startswith("itad_info:") and isinstance(info, dict) and info.get("type") == "game":
            identifier = uuid_string(info.get("id"))
            if type(info.get("appid")) is int and identifier:
                app = str(info["appid"])
                if mapping.get(app, identifier) == identifier:
                    mapping[app], infos[app] = identifier, info
    state["map"] = mapping
    return state, infos


async def update_history(service, sources, apps, now):
    cat = service.queries.catalog
    if not service._key() or cat.itad_retry_until() > now or sources.get("next", 0) > now:
        return
    # Reserve the interval before any network I/O, including across cancellation/restart.
    sources["next"] = now + 3600
    service.db.set_state("steam_board", "sources", sources)
    mapping = sources["map"]
    missing = ["app/" + i for i in apps if i not in mapping][:200]
    try:
        if missing:
            result = await cat.request("https://api.isthereanydeal.com/lookup/id/shop/61/v1",
                                       method="POST", body=missing, authenticated=True)
            if not isinstance(result, dict):
                raise SteamDataError("format")
            for key in missing:
                if identifier := uuid_string(result.get(key)):
                    mapping[key[4:]] = identifier
        ids = list(dict.fromkeys(mapping[i] for i in apps if i in mapping))
        history = sources.setdefault("history", {})
        for offset in range(0, len(ids), 200):
            batch = ids[offset:offset + 200]
            raw = await cat.request("https://api.isthereanydeal.com/games/storelow/v2", method="POST",
                                    params={"shops": "61", "country": "CN"}, body=batch, authenticated=True)
            if not isinstance(raw, list):
                raise SteamDataError("format")
            for row in raw:
                if not isinstance(row, dict) or row.get("id") not in batch:
                    continue
                lows = [(p, x.get("timestamp")) for x in row.get("lows") or [] if isinstance(x, dict)
                        and x.get("shop", {}).get("id") == 61 and (p := price_cents(x.get("price"))) is not None]
                if not lows:
                    continue
                low, stamp = min(lows, key=lambda v: v[0])
                prev = history.get(row["id"], {})
                try:
                    moment = datetime.fromisoformat(stamp)
                    event = moment.timestamp() if moment.tzinfo else 0
                except (ValueError, TypeError):
                    event = 0
                new_at = prev.get("new_at", 0) if prev.get("price") == low else 0
                if prev and low < prev["price"] and prev["checked"] < event <= now:
                    new_at = event
                history[row["id"]] = {"price": low, "checked": now, "new_at": new_at}
    except SteamDataError as exc:
        logging.getLogger("steam").warning("Steam board history deferred: %s", exc.code)
    finally:
        service.db.set_state("steam_board", "sources", sources)


def low_fields(price, evidence, fallback, now):
    low = evidence.get("price")
    if low is None:
        low = fallback
    label = "待核" if low is None else "上次记录"
    confirmed = evidence.get("price") is not None and 0 <= now - evidence.get("checked", 0) <= HISTORY_WINDOW
    if confirmed and price is not None:
        if price == low:
            label = "新史低" if evidence.get("new_at", 0) > now - 86400 else "平史低"
        elif price > low:
            label = "近史低" if low and price-low <= min(1000, low * .1) else "高于史低"
    return low, label


def make_rows(service, cache, offers, sources, infos, entries, extras, now):
    cn, en, tag_names, sales = extras
    ranks = {x["appid"]: x["rank"] for x in entries}
    key = service.queries.catalog.cache.key
    def entry(kind, value):
        return cache.get(key(kind, value), {})
    rows = []
    today = datetime.fromtimestamp(now, ZONE).date()
    for k, cell in cache.items():
        m = cell.get("data")
        if not k.startswith("metadata:") or not isinstance(m, dict) or m.get("type") != "game" or m.get("coming_soon"):
            continue
        appid = m["appid"]
        app = str(appid)
        title = m.get("title") or ""
        if not title or EXTRA.search(title):
            continue
        localized = cn.get(app, {})
        info = infos.get(app, {})
        en_title = en.get(app, {}).get("title") or info.get("title") or ""
        quote = entry("price", [appid, "CN", "CNY"]).get("data") or {}
        price = quote.get("price") if quote.get("available") else None
        ident = sources["map"].get(app)
        offer = offers.get(ident, {})
        evidence = sources.get("history", {}).get(ident, {})
        if not evidence and ident:
            rec = entry("history", [ident, 61, "CN", "CNY"])
            if isinstance(rec.get("data"), dict):
                evidence = {"price": rec["data"].get("price"), "checked": rec.get("stored_at", 0)}
        low, label = low_fields(price, evidence, offer.get("historical_low"), now)
        reg, cut = quote.get("regular"), quote.get("discount", 0)
        sale = sales.get(app, {})
        expiry = None
        if offer.get("price") == price and offer.get("regular") == reg and offer.get("discount") == cut:
            expiry = offer.get("expiry")
        if sale and (sale.get("final_price"), sale.get("original_price"), sale.get("discount_percent")) == (price, reg, cut):
            expiry = sale.get("discount_expiration") or expiry
        valid_until = quote.get("checked_at", 0) + PRICE_WINDOW
        if isinstance(expiry, (float, int)):
            valid_until = min(valid_until, expiry)
        review = localized.get("reviews") or entry("reviews", appid).get("data") or {}
        total, positive = review.get("total", 0), review.get("positive", 0)
        fraction = positive / total if total else 0
        genres = [t for t in m.get("genres", []) if t != "抢先体验"]
        tags = list(dict.fromkeys([tag_names[i] for i in localized.get("tags", []) if i in tag_names] + genres))[:3]
        aliases = ALIASES.get(appid, ())
        if aliases and not re.search(r"[\u3400-\u9fff]", title):
            title = aliases[0]
        if not en_title:
            en_title = next((a for a in aliases if re.search("[A-Za-z]", a)), "")
            if not en_title and m["title"].isascii():
                en_title = m["title"]
        rank = ranks.get(appid)
        try:
            released = date.fromisoformat(m["release_date"]) <= today
        except (TypeError, KeyError, ValueError):
            released = False
        eligible = bool(rank and released and price and not quote.get("free") and valid_until > now
                        and cut >= 1 and total >= 1000 and fraction >= .8)
        score = (0.50 * wilson(positive, total) + .30 * (1 - (rank or 200) / 201)
                 + .10 * cut / 100 + .10 * (min(1, low / price) if low is not None and price else 0))
        rows.append({"appid": appid, "title": title, "store_title": m["title"], "english": en_title,
                     "price": price, "regular": reg, "discount": cut, "expiry": expiry,
                     "checked_at": quote.get("checked_at", 0), "valid_until": valid_until,
                     "historical_low": low, "low_label": label, "score": score,
                     "tags": tags, "grade": localized.get("grade", ""), "positive": positive, "review_count": total,
                     "release_date": m.get("release_date"), "early_access": m.get("early_access", False),
                     "genre_ids": m.get("genre_ids", []), "online": m.get("online"), "single": m.get("single"),
                     "chinese": m.get("chinese"), "eligible": eligible})
    return rows


async def publish_if_due(service):
    from .board import Board
    now = time.time()
    board = Board(service.db)
    if board.published() > now - 900:
        return
    cat = service.queries.catalog
    entries = await cat.candidates("deals")
    extras = await store_extras(cat)
    for appid in ALIASES:
        try:
            await cat.metadata(appid)
            await cat.price(appid)
        except SteamDataError:
            continue
    cache, offers = await asyncio.to_thread(read_cache, service.db)
    sources, infos = load_sources(service, cache)
    apps = list(dict.fromkeys([str(i) for i in ALIASES] + [str(e["appid"]) for e in entries]))
    await update_history(service, sources, apps, now)
    rows = make_rows(service, cache, offers, sources, infos, entries, extras, now)
    if any(g["eligible"] and g["discount"] >= 30 for g in rows):
        await asyncio.to_thread(board.publish, rows, time.time())
