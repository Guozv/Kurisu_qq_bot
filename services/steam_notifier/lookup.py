"""Cold lookups use the public store. ITAD belongs to the scheduled batch job."""
import asyncio
from dataclasses import replace

from . import cards
from .board_data import ALIASES, PRICE_WINDOW, normalized
from .catalog import SteamDataError
from .queries import selector_appid


async def cold_lookup(service, board, query):
    catalog = service.queries.catalog
    name = query.selector.strip()
    explicit = name.lower().startswith("appid ")
    appid = selector_appid(name[6:].strip() if explicit else name)
    known = [i for i, names in ALIASES.items() if normalized(name) in map(normalized, names)]
    if known and not explicit:
        ids = known
    elif appid:
        ids = [appid]
    else:
        ids = list(dict.fromkeys(row["appid"] for row in await catalog.store_search(name)))
    matches = []
    for identifier in ids[:5]:
        try:
            metadata = await catalog.metadata(identifier)
            if metadata.get("type") == "game":
                matches.append(metadata)
        except SteamDataError:
            continue
    if not matches:
        return "未能确认匹配的 Steam 本体，可改用完整游戏名、AppID 或商店链接。"
    exact = [m for m in matches if normalized(m["title"]) == normalized(name)]
    matches = exact if len(exact) == 1 else matches
    games = []
    for m in matches:
        i = m["appid"]
        if len(matches) == 1:
            answer = await asyncio.to_thread(board.respond, replace(query, selector=f"appid {i}"))
            if answer:
                return answer
        price = await catalog.price(i)
        rec = catalog.cache.peek(catalog.cache.key("reviews", i)) or {}
        review = rec.get("data") or {}
        games.append({**m, **price, "historical_low": None, "low_label": "待核",
                      "valid_until": price.get("checked_at", 0) + PRICE_WINDOW if price["available"] else 0,
                      "review_count": review.get("total", 0), "positive": review.get("positive", 0)})
    if len(games) == 1:
        return cards.short_detail(games[0], catalog.clock())
    board.remember_choices(query, games, catalog.clock())
    return ("请选择游戏本体：\n" + "\n".join(f"{n}. {g['title']}（{g['appid']}）" for n, g in enumerate(games, 1))
            + "\n发送 #steam 详情 编号（10分钟内）。")
