"""Verify CS command scope and the actual QQ merged-forward payload."""

import asyncio
import base64
import json
import time

import httpx
import pytest

from apps.qqbot.router import Request, Router
from packages.core.config import Settings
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
    assert "自动采集已关闭" in await ask("/cs 状态")
    assert "已添加" in await ask(f"/cs 关注 301 赛事 {EVENT_URL}")
    assert "已存在" in await ask(f"/cs 关注 301 赛事 {EVENT_URL}")
    assert "9999" in await ask("/cs 列表 301")
    assert "允许名单" in await ask(f"/cs 关注 302 赛事 {EVENT_URL}")
    assert "类型" in await ask(f"/cs 关注 301 战队 {EVENT_URL}")
    assert "赛果速报" in await ask("-help 赛果")
    assert await bot.handle(Request(800, 901, "private", 901, f"/cs 取消 301 赛事 {EVENT_URL}")) is None
    assert "私聊" in await bot.handle(Request(800, 900, "group", 301, "/cs 状态"))
    assert "已取消" in await ask(f"/cs 取消 301 赛事 {EVENT_URL}")
    assert "没有" in await ask("/cs 列表 301")


async def test_removing_group_unsubscribes_and_cancels_pending_results(state):
    s, db = state
    bot = Router(s, db)
    bot.cs.subscribe(301, "event", 9999)
    db.enqueue("cs:2397618:series:301", "group", 301, '{"report_id":1}', message_format="image_forward")
    assert "已更新" in await bot.handle(Request(800, 900, "private", 900, "/group remove 301"))
    assert not bot.cs.subscriptions(301)
    with db.connect() as conn:
        assert conn.execute("SELECT status FROM outbox").fetchone()[0] == "cancelled"


class PackageStore:
    def __init__(self):
        self.allowed = True
        self.report_reads = 0

    def delivery_allowed(self, row):
        return self.allowed and row["target_kind"] == "group" and row["target_id"] == 301

    def report_for_delivery(self, row):
        assert self.delivery_allowed(row)
        self.report_reads += 1
        return REPORT


async def test_dispatcher_sends_score_then_two_png_nodes_and_hltv_source_only_once(state):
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
    assert [node["type"] for node in nodes] == ["text", "image", "image", "image", "image", "image", "text"]
    lines = nodes[0]["data"]["text"].splitlines()
    assert lines[0] == "赛果速报" and lines[1] == "Alliance 2-0 magic"
    assert "13-7" in lines[2]
    for node in nodes[1:-1]:
        raw = node["data"]["file"]
        assert raw.startswith("base64://") and base64.b64decode(raw[9:]).startswith(PNG_PREFIX)
    assert MATCH_URL in nodes[-1]["data"]["text"]
    with db.connect() as conn:
        assert conn.execute("SELECT status FROM outbox").fetchone()[0] == "sent"


async def test_dispatcher_cancels_when_subscription_is_removed_while_rendering(state, monkeypatch):
    s, db = state
    store = PackageStore()

    def render(*_):
        store.allowed = False
        return "赛事结果", [PNG_PREFIX], MATCH_URL

    def onebot(request):
        assert request.url.path in {"/get_login_info", "/get_status"}
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"user_id": 800, "online": True}})

    monkeypatch.setattr("packages.core.notifications.prepare_cs_package", render)
    dispatcher = Dispatcher(s, db, NapCatClient(s, transport=httpx.MockTransport(onebot)), cs_results=store)
    db.enqueue("cs:2397618:series:301", "group", 301, '{"report_id":1}', time.time() + 60,
               message_format="image_forward")
    assert await dispatcher.tick() == "media_uploading"
    await asyncio.wait_for(dispatcher.media_task, timeout=4)
    with db.connect() as conn:
        assert conn.execute("SELECT status FROM outbox").fetchone()[0] == "cancelled"


async def test_unconfirmed_cs_forward_is_not_sent_again_after_restart(state):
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
