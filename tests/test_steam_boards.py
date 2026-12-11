import base64
import json
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace

import pytest
from nonebot.adapters.onebot.v11.exception import ActionFailed
from PIL import Image

from packages.core.chat import ConversationScope
from packages.core.db import Database
from packages.core.outbound_media import MediaReply, outbound_plan, rejected_image_fallback
from services.steam_notifier import cards
from services.steam_notifier.board import Board, SCHEMA, pages_for
from services.steam_notifier.board_data import ALIASES, low_fields, make_rows, update_history
from services.steam_notifier.catalog import QueryCache
from services.steam_notifier.queries import SteamFilters, parse_query

NOW = 1800000000
SCOPE = ConversationScope(1, "group", 3)


def query(arg, who=2):
    return parse_query(SCOPE, who, arg)


def game(i, title):
    return {"appid": i, "title": title, "store_title": title, "english": f"English {i}", "price": i % 3000+100,
            "regular": 5000, "discount": 50, "historical_low": i % 3000+100, "low_label": "平史低",
            "score": .91, "tags": ["动作", "冒险"], "grade": "特别好评", "positive": 910, "review_count": 1000,
            "expiry": NOW+3600, "valid_until": NOW+3600, "eligible": True, "release_date": "2022-11-06",
            "early_access": True, "online": True, "single": True, "chinese": True, "genre_ids": ["3"]}


@pytest.fixture
def board(tmp_path):
    db = Database(tmp_path / "bot.sqlite")
    db.execute_script(SCHEMA)
    board = Board(db)
    gs = [game(i, names[0]) for i, names in ALIASES.items()] + [game(i, f"动作游戏{i}") for i in range(500, 530)]
    board.publish(gs, NOW)
    return board


def test_sheet_selection_text_cursor_expiry_and_version(board, monkeypatch):
    cards.check_font()
    monkeypatch.setattr(cards, "render", lambda *a: pytest.fail("default page must reuse its PNG"))
    res = board.respond(query("优惠"), NOW)
    assert isinstance(res, MediaReply) and "16 款" in res.text
    part = outbound_plan(res)[0]
    assert [s.type for s in part.message] == ["text", "image"]
    raw = base64.b64decode(part.message[1].data["file"].removeprefix("base64://"))
    assert Image.open(BytesIO(raw)).size == (1680, 2553) and len(raw) < 4*1024*1024
    assert rejected_image_fallback(res, part, ActionFailed(status="failed", retcode=100))
    assert not rejected_image_fallback(res, part, TimeoutError())
    assert not rejected_image_fallback(res, part, ActionFailed(status="async", retcode=1))
    assert "#steam 详情" in board.respond(query("文字"), NOW+1)
    before = board.respond(query("详情 1"), NOW+1)
    assert "steamdb.info/app/" in before
    assert "过期" in board.respond(query("详情 1", 9), NOW+2)
    monkeypatch.undo()
    board.publish([game(155, "新版本游戏")], NOW+10)
    assert board.respond(query("详情 1"), NOW+11) == before
    assert "第 2/" in board.respond(query("下一页"), NOW+12).text
    assert "过期" in board.respond(query("详情 1"), NOW+613)
    assert "没有满足" in board.respond(query("优惠"), NOW+3600)


@pytest.mark.parametrize("term,marker", [("博德之门3", "1086940/"), ("黑神话", "2358720/"),
                                       ("赛博朋克", "1091500/"), ("2077", "1091500/"), ("怪猎", "请选择"),
                                       ("Hollow Knight", "367520/"), ("620", "620/")])
def test_bilingual_names_and_numbers(board, term, marker):
    text = board.respond(query(term), NOW)
    if term == "怪猎":
        assert "多个游戏" in text and "详情 编号" in text
        assert "steamdb.info/app/" in board.respond(query("详情 1"), NOW+1)
    else:
        assert marker in text and len(text.splitlines()) == 3


def test_filtered_page_and_render_failure(board, monkeypatch):
    q = query("优惠 50元以内 联机 按现价")
    assert q.filters.budget == 5000 and q.filters.online
    assert query("史低 价格20-80").filters.minimum == 2000
    with pytest.raises(ValueError):
        query("优惠 价格80-20")
    monkeypatch.setattr(cards, "render", lambda *args: (_ for _ in ()).throw(OSError("test")))
    res = board.respond(replace(q, filters=replace(q.filters, budget=1000)), NOW)
    if isinstance(res, MediaReply):
        res = board.respond(query("下一页"), NOW)
    assert isinstance(res, str) and "#steam" in res
    g = game(40, "test")
    assert not pages_for([dict(g, low_label="上次记录")], "low", SteamFilters(), NOW)
    assert not pages_for([dict(g, discount=29)], "deals", SteamFilters(), NOW)
    assert not pages_for([dict(g, valid_until=NOW)], "low", SteamFilters(), NOW)
    assert low_fields(800, {"price": 1000, "checked": NOW}, None, NOW)[1] == "上次记录"
    assert low_fields(1000, {"price": 1000, "checked": NOW-90000}, None, NOW)[1] == "上次记录"


def test_fields_and_selection_source_contract():
    cache = {}
    K = QueryCache.key
    for i in range(1, 7):
        cache[K("metadata", [i, "CN", "schinese"])] = {"data": {"appid": i, "type": "dlc" if i == 2 else "game",
            "title": f"中文{i}", "coming_soon": i == 3, "release_date": "2025-10-04", "early_access": True}}
        cache[K("price", [i, "CN", "CNY"])] = {"data": {"available": True, "price": 100, "regular": 1000,
            "discount": 90, "checked_at": NOW, "free": i == 6}}
    cn = {str(i): {"reviews": {"positive": 799 if i == 5 else 900, "total": 999 if i == 4 else 1000},
                   "tags": ["1", "2", "3", "4"], "grade": "特别好评"} for i in range(1, 7)}
    en = {"1": {"title": "English title"}}
    offer = {"g": {"price": 100, "regular": 1000, "discount": 90, "expiry": NOW+50}}
    service = SimpleNamespace(queries=SimpleNamespace(catalog=SimpleNamespace(cache=QueryCache)))
    rows = make_rows(service, cache, offer, {"map": {"1": "g"}, "history": {"g": {"checked": NOW, "price": 100}}},
                     {}, [{"appid": i, "rank": i} for i in range(1,7)],
                     (cn, en, {"1": "动作", "2": "独立", "3": "策略", "4": "冒险"}, {}), NOW)
    [g] = [r for r in rows if r["eligible"]]
    assert (g["title"], g["english"], g["price"], g["low_label"], g["expiry"], g["tags"], g["grade"],
            g["review_count"], g["release_date"], g["early_access"]) == (
            "中文1", "English title", 100, "平史低", NOW+50, ["动作", "独立", "策略"], "特别好评", 1000, "2025-10-04", True)


async def test_itad_batch_exact_mapping_cooldown_and_reuse(tmp_path):
    db = Database(tmp_path / "bot.sqlite")
    urls = []
    gid = "12345678-1234-1234-1234-123456789012"
    async def request(url, **kwargs):
        urls.append(url)
        if "/lookup/" in url:
            assert kwargs["body"] == ["app/620"]
            return {"app/620": gid, "sub/620": "ignored"}
        assert kwargs["params"] == {"country": "CN", "shops": "61"} and kwargs["body"] == [gid]
        def low(shop, cur, price):
            return {"shop": {"id": shop}, "price": {"amount": price / 100, "amountInt": price, "currency": cur}}
        return [{"id": gid, "lows": [low(61, "CNY", 300), low(61, "USD", 1), low(3, "CNY", 0)]}]
    cat = SimpleNamespace(itad_retry_until=lambda: NOW+10, request=request)
    svc = SimpleNamespace(db=db, _key=lambda: True, queries=SimpleNamespace(catalog=cat))
    state = {"map": {}}
    await update_history(svc, state, ["620"], NOW)
    assert not urls
    await update_history(svc, state, ["620"], NOW+20)
    assert len(urls) == 2 and state["history"][gid]["price"] == 300 and state["map"] == {"620": gid}
    restored = db.get_state("steam_board", "sources")
    await update_history(svc, restored, ["620"], NOW+21)
    assert len(urls) == 2 and json.dumps(restored) == json.dumps(state)
