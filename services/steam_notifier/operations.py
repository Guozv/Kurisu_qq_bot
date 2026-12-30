"""Shared Steam reads. Command parsing and message delivery belong to callers."""
from __future__ import annotations

import asyncio

from .board import Board
from .catalog import SteamDataError
from .lookup import cold_lookup
from .queries import GENRES, SteamFilters, SteamQuery


def preview_query(scope, params):
    mode = {"steam_price": "lookup", "steam_deals": "deals", "steam_new": "new"}[params["kind"]]
    selector = params.get("query", "") if mode == "lookup" else ""
    if mode == "lookup" and (not isinstance(selector, str) or not selector.strip() or len(selector) > 500):
        raise ValueError("请填写游戏名称或商店链接。")
    budget = params.get("budget", 0)
    if type(budget) is not int or not 0 <= budget <= 100000:
        raise ValueError("预算无效。")
    players, language, genre = (params.get(key, "") for key in ("players", "language", "genre"))
    if players not in ("", "单人", "联机") or language not in ("", "zh"):
        raise ValueError("玩法或语言无效。")
    if not isinstance(genre, str) or (genre and genre.casefold() not in GENRES):
        raise ValueError("游戏类型无效。")
    filters = SteamFilters(budget=budget * 100 or None, single=players == "单人", online=players == "联机",
                           chinese=language == "zh", genre=GENRES.get(genre.casefold()))
    return SteamQuery(scope, scope.target_id, mode, selector.strip(), filters)


async def read(service, query, *, lookup=cold_lookup, remember=True):
    settings = service.settings

    def permitted():
        return (service.db.get_state("features", "steam", settings.steam_enabled)
                and service.queries.permitted(query))

    if not permitted():
        return None
    if settings.steam_country != "CN" or settings.steam_currency != "CNY":
        raise ValueError("Steam 查询需要配置为国区 CN 和人民币 CNY。")
    if query.mode == "new":
        result = await service.queries.query(query)
    else:
        board = Board(service.db, remember=remember)
        result = await asyncio.to_thread(board.respond, query)
        if result is None:
            if not permitted():
                return None
            try:
                async with asyncio.timeout(settings.steam_query_timeout):
                    result = await lookup(service, board, query)
            except TimeoutError:
                raise SteamDataError("timeout") from None
    return result if permitted() else None
