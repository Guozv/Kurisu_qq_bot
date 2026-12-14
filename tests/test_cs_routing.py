"""Verify CS command scope and the actual QQ merged-forward payload."""

import asyncio
import base64
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from apps.qqbot.router import Request, Router
from packages.core.config import Settings
from packages.core.cs_hltv import HltvCandidate
from packages.core.db import Database
from packages.core.napcat import NapCatClient
from packages.core.notifications import Dispatcher

MATCH_URL = "https://www.hltv.org/matches/2397618/alliance-vs-magic-fissure-playground-3"
EVENT_URL = "https://www.hltv.org/events/9999/test-event"
PNG_PREFIX = b"\x89PNG\r\n\x1a\n"
REPORT = {
    "kind": "series", "match_id": 2397618, "source_url": MATCH_URL,
    "team_ids": [21, 22], "team_names": ["Alliance", "magic"], "series_score": [2, 0],
    "start_at": 1794680000, "event_name": "FISSURE Playground 3", "stage": "",
    "maps": [{"number": 1, "name": "Ancient", "score": [16, 13], "players": []},
             {"number": 2, "name": "Inferno", "score": [13, 7], "players": []}],
    "series_players": [],
}


@pytest.fixture
def state(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
                        allowed_groups="301", onebot_access_token="synthetic", notification_interval=0.5,
                        websearch_enabled=False, group_context_enabled=False)
    db = Database(settings.database_path)
    return settings, db


async def test_cs_settings_work_in_owner_private_even_with_collection_disabled(state):
    s, db = state
    bot = Router(s, db)

    async def ask(text):
        return await bot.handle(Request(800, 900, "private", 900, text))

    await bot.cs.tick()
    assert s.cs_enabled is False
    assert "自动采集已关闭" in await ask("#cs 状态")
    assert "已添加" in await ask(f"#cs 关注 301 赛事 {EVENT_URL}")
    assert "已存在" in await ask(f"#cs 关注 301 赛事 {EVENT_URL}")
    assert "9999" in await ask("#cs 列表 301")
    assert "允许名单" in await ask(f"#cs 关注 302 赛事 {EVENT_URL}")
    assert "类型" in await ask(f"#cs 关注 301 战队 {EVENT_URL}")
    assert "赛果速报" in await ask("-help 赛果")
    assert await bot.handle(Request(800, 901, "private", 901, f"#cs 取消 301 赛事 {EVENT_URL}")) is None
    assert "私聊" in await bot.handle(Request(800, 900, "group", 301, "#cs 状态"))
    assert "已取消" in await ask(f"#cs 取消 301 赛事 {EVENT_URL}")
    assert "没有" in await ask("#cs 列表 301")


class ScheduleSource:
    def __init__(self, rows):
        self.rows = rows

    async def list_matches(self):
        return self.rows

    async def list_results(self):
        return ()

    async def match(self, url):
        return SimpleNamespace(stage="Swiss round 3 (teams with a 2-0 record). Winner advances to playoffs.",
                               best_of=3)

    async def map_stats(self, *args, **kwargs):
        raise AssertionError("the schedule query must not fetch map stats")


async def test_group_schedule_only_lists_that_groups_matches(state):
    s, db = state
    bot = Router(s, db)
    now = time.time()
    bot.cs.source = ScheduleSource((
        HltvCandidate(1, MATCH_URL, "upcoming", now, 9999, (21, 22),
                      ("Alliance", "magic"), "FISSURE Playground 3"),
        HltvCandidate(2, MATCH_URL, "upcoming", now, 7777, (31, 32), ("Other", "Team"), "Other Cup"),
    ))
    assert bot.cs.subscribe(301, "event", 9999)
    answer = await bot.handle(Request(800, 901, "group", 301, "#cs 赛程"))
    assert "今日赛程" in answer and "Alliance vs magic" in answer
    assert "FISSURE Playground 3" in answer and "共 1 场" in answer
    assert "Swiss round 3" in answer and "赛事：" in answer
    assert "Other" not in answer
    assert "私聊" in await bot.handle(Request(800, 901, "group", 301,
                                             f"#cs 关注 301 赛事 {EVENT_URL}"))
    assert "用法" in await bot.handle(Request(800, 900, "private", 900, "#cs 赛程"))
    assert "Alliance" in await bot.handle(Request(800, 900, "private", 900, "#cs 赛程 301"))


async def test_group_schedule_explains_missing_subscription(state):
    s, db = state
    bot = Router(s, db)
    assert "还没有关注" in await bot.handle(Request(800, 901, "group", 301, "#cs 赛程"))


async def test_dispatcher_sends_the_veto_text_to_the_group(state):
    s, db = state
    bot = Router(s, db)
    assert bot.cs.subscribe(301, "event", 9999)
    db.set_state("features", "cs", True)
    body = "BP 结果 · Alliance vs magic\n1. magic 禁用 Inferno"
    with db.transaction() as conn:
        conn.execute("INSERT INTO cs_veto VALUES(?,?,?,?,?,?)",
                     (2397618, 301, 9999, "[21,22]", body, time.time()))
        db.enqueue("cs:2397618:veto:group:301", "group", 301, body, time.time() + 60, conn)
    sent = []

    def onebot(request):
        if request.url.path == "/send_group_msg":
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"message_id": 7}})
        return httpx.Response(200, json={"status": "ok", "retcode": 0,
                                         "data": {"user_id": 800, "online": True}})

    dispatcher = Dispatcher(s, db, NapCatClient(s, transport=httpx.MockTransport(onebot)), cs_results=bot.cs)
    assert await dispatcher.tick() == "ok"
    assert sent and sent[0]["group_id"] == 301
    assert sent[0]["message"][0]["data"]["text"] == body
    with db.connect() as conn:
        assert conn.execute("SELECT status FROM outbox").fetchone()[0] == "sent"


async def test_removing_group_unsubscribes_and_cancels_pending_results(state):
    s, db = state
    bot = Router(s, db)
    bot.cs.subscribe(301, "event", 9999)
    db.enqueue("cs:2397618:series:301", "group", 301, '{"report_id":1}', message_format="image_forward")
    assert "已更新" in await bot.handle(Request(800, 900, "private", 900, "#group remove 301"))
    assert not bot.cs.subscriptions(301)
    with db.connect() as conn:
        assert conn.execute("SELECT status FROM outbox").fetchone()[0] == "cancelled"


class PackageStore:
    def __init__(self):
        self.allowed = True
        self.report_reads = 0
        self.source = SimpleNamespace(scoreboard_html=None, scoreboard_asset=None)

    def delivery_allowed(self, row):
        return self.allowed and row["target_kind"] == "group" and row["target_id"] == 301

    def report_for_delivery(self, row):
        assert self.delivery_allowed(row)
        self.report_reads += 1
        return REPORT


@pytest.fixture
def captured_panels(monkeypatch):
    async def capture(report, timezone, reader, asset_reader):
        from packages.core.cs_presentation import prepare_cs_package
        summary, _, source, _ = prepare_cs_package(report, timezone, render_cards=False)
        captions = [f"{scope} · {kind}战绩" for scope in ("图 2 · Inferno", "全场") for kind in ("经典", "详细")]
        return summary, [PNG_PREFIX] * 4, source, captions
    monkeypatch.setattr("packages.core.notifications.original_cs_package", capture)


async def test_dispatcher_sends_final_map_and_series_in_one_forward(state, captured_panels):
    s, db = state
    store, packages = PackageStore(), []

    def onebot(request):
        body = json.loads(request.content)
        if request.url.path == "/get_login_info":
            data = {"user_id": 800}
        elif request.url.path == "/get_status":
            data = {"online": True}
        else:
            assert request.url.path == "/send_group_forward_msg"
            packages.append(body)
            data = {"message_id": 42}
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": data})

    client = NapCatClient(s, transport=httpx.MockTransport(onebot))
    dispatcher = Dispatcher(s, db, client, cs_results=store)
    db.enqueue("cs:2397618:series:301", "group", 301, '{"report_id":1}', time.time() + 60,
               message_format="image_forward")
    assert await dispatcher.tick() == "media_uploading"
    await asyncio.wait_for(dispatcher.media_task, timeout=4)
    await dispatcher.tick()
    assert len(packages) == store.report_reads == 1
    payload = packages[0]
    assert payload["group_id"] == 301
    nodes = [node["data"]["content"][0] for node in payload["messages"]]
    assert [node["type"] for node in nodes] == ["text", "image", "image", "image", "image", "text"]
    lines = nodes[0]["data"]["text"].splitlines()
    assert lines[:3] == ["赛果速报", "全场 · Alliance 2-0 magic", "图 2 · 炼狱小镇 Alliance 13-7 magic"]
    assert [node["data"]["content"][1]["data"]["text"] for node in payload["messages"][1:-1]] == [
        "图 2 · Inferno · 经典战绩", "图 2 · Inferno · 详细战绩", "全场 · 经典战绩", "全场 · 详细战绩",
    ]
    for node in nodes[1:-1]:
        raw = node["data"]["file"]
        assert raw.startswith("base64://") and base64.b64decode(raw[9:]).startswith(PNG_PREFIX)
    assert MATCH_URL in nodes[-1]["data"]["text"]
    with db.connect() as conn:
        assert conn.execute("SELECT status FROM outbox").fetchone()[0] == "sent"


async def test_dispatcher_cancels_when_subscription_is_removed_while_rendering(state, monkeypatch):
    s, db = state
    store = PackageStore()

    async def render(*_):
        store.allowed = False
        return "赛事结果", [PNG_PREFIX], MATCH_URL, []

    def onebot(request):
        assert request.url.path in {"/get_login_info", "/get_status"}
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"user_id": 800, "online": True}})

    monkeypatch.setattr("packages.core.notifications.original_cs_package", render)
    dispatcher = Dispatcher(s, db, NapCatClient(s, transport=httpx.MockTransport(onebot)), cs_results=store)
    db.enqueue("cs:2397618:series:301", "group", 301, '{"report_id":1}', time.time() + 60,
               message_format="image_forward")
    assert await dispatcher.tick() == "media_uploading"
    await asyncio.wait_for(dispatcher.media_task, timeout=4)
    with db.connect() as conn:
        assert conn.execute("SELECT status FROM outbox").fetchone()[0] == "cancelled"


async def test_unconfirmed_cs_forward_is_not_sent_again_after_restart(state, captured_panels):
    s, db = state
    store = PackageStore()
    attempts = []

    def onebot(request):
        if request.url.path == "/send_group_forward_msg":
            attempts.append(1)
            data = {}  # NapCat accepted the call but delivered no message ID.
        else:
            data = {"user_id": 800, "online": True}
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": data})

    client = NapCatClient(s, transport=httpx.MockTransport(onebot))
    dispatcher = Dispatcher(s, db, client, cs_results=store)
    db.enqueue("cs:2397618:series:301", "group", 301, '{"report_id":1}', time.time() + 60,
               message_format="image_forward")
    assert await dispatcher.tick() == "media_uploading"
    await asyncio.wait_for(dispatcher.media_task, timeout=4)
    with db.connect() as conn:
        assert conn.execute("SELECT status FROM outbox").fetchone()[0] == "uncertain"

    restarted = Dispatcher(s, Database(db.path), client, cs_results=store)
    assert await restarted.tick() == "ok"
    assert attempts == [1]


async def test_cs_sender_rejects_an_external_link_or_untyped_file(state):
    s, _ = state

    def never(_):
        pytest.fail("invalid payload must not reach QQ")

    client = NapCatClient(s, transport=httpx.MockTransport(never))
    with pytest.raises(ValueError):
        await client.send_cs_result(301, "赛果速报", [PNG_PREFIX], "https://example.org/matches/2")
    with pytest.raises(ValueError):
        await client.send_cs_result(301, "赛果速报", [b"http://example.org/a.png"], MATCH_URL)
    with pytest.raises(ValueError):
        await client.send_cs_result(301, "赛果速报", [PNG_PREFIX] * 5, MATCH_URL)
    with pytest.raises(ValueError):
        await client.send_cs_result(301, "赛果速报", [PNG_PREFIX] * 4, MATCH_URL, ["缺少图注"])
