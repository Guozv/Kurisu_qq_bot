"""Steam bulletins remain one durable forward packet with a node for each game."""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from apps.qqbot.router import Request, Router
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import NapCatClient
from packages.core.notifications import Dispatcher
from services.steam_notifier import SteamService

NOW = datetime.now(UTC)


class GameAPI:
    def __init__(self, count=2):
        self.count, self.current, self.low = count, 10000, 10000

    def __call__(self, request):
        if request.url.host == "store.steampowered.com":
            path = request.url.path
            if path == "/search/results/":
                rows = "".join(f'<a class="search_result_row" data-ds-appid="{100+i}"></a>'
                               for i in range(1, self.count+1))
                return httpx.Response(200, json={"success": 1, "results_html": rows, "total_count": self.count})
            if path == "/api/storesearch/":
                items = [{"id": 100+i, "name": f"游戏{i}", "type": "app"}
                         for i in range(1, self.count+1) if f"游戏{i}" == request.url.params["term"]]
                return httpx.Response(200, json={"items": items})
            if path.startswith("/appreviews/"):
                return httpx.Response(200, json={"query_summary": {"total_positive": 180, "total_reviews": 200}})
            assert path == "/api/appdetails"
            appid = int(request.url.params["appids"])
            return httpx.Response(200, json={str(appid): {"success": True, "data": {
                "steam_appid": appid, "type": "game", "name": f"游戏{appid-100}",
                "short_description": "探索地图、完成关卡的冒险游戏。", "genres": [], "categories": [],
                "price_overview": {"currency": "CNY", "initial": 20000, "final": self.current,
                                   "discount_percent": 100 - self.current * 100 // 20000},
            }}})
        if request.url.path == "/stats/most-popular/v1":
            return httpx.Response(200, json=[{"id": f"game-{i}", "title": f"游戏{i}", "type": "game", "position": i}
                                             for i in range(1, self.count + 1)])
        if request.url.path == "/games/lookup/v1":
            i = int(request.url.params["appid"]) - 100
            return httpx.Response(200, json={"found": True, "game": {"id": f"game-{i}", "type": "game"}})
        if request.url.path == "/games/info/v2":
            identifier = request.url.params["id"]
            return httpx.Response(200, json={"id": identifier, "type": "game",
                                             "appid": 100 + int(identifier.split("-")[-1]), "tags": []})
        ids = json.loads(request.content)
        def price(amount):
            return {"amountInt": amount, "amount": amount / 100, "currency": "CNY"}
        if request.url.path == "/games/storelow/v2":
            return httpx.Response(200, json=[{"id": identifier, "lows": [{"shop": {"id": 61}, "price": price(self.low)}]}
                                             for identifier in ids])
        assert request.url.path == "/games/prices/v3"
        return httpx.Response(200, json=[{"id": identifier, "deals": [{"shop": {"id": 61},
            "price": price(self.current), "regular": price(20000), "cut": 100 - self.current * 100 // 20000,
            "url": f"https://itad.link/{identifier}/", "voucher": None, "expiry": None}]} for identifier in ids])


def setup(tmp_path, count=2):
    settings = Settings(_env_file=None, data_dir=tmp_path, owner_qq=900, bot_qq=800, allowed_groups="100",
                        itad_api_key="synthetic-itad", onebot_access_token="synthetic-onebot",
                        steam_auto_push=True, steam_digest_hour=0)
    db, api = Database(settings.database_path), GameAPI(count)
    service = SteamService(settings, db, httpx.AsyncClient(transport=httpx.MockTransport(api)))
    service.subscribe("group", 100)
    return settings, db, api, service


def queued(db, pattern="steam:%"):
    conn = db.connect()
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM outbox WHERE dedupe_key LIKE ? ORDER BY id", (pattern,))]
    finally:
        conn.close()


async def test_daily_and_new_low_group_messages_each_have_one_node_per_game(tmp_path):
    _, db, api, service = setup(tmp_path)
    await service.tick(NOW)
    initial = queued(db)
    group = next(row for row in initial if row["target_kind"] == "group")
    private = next(row for row in initial if row["target_kind"] == "private")
    payload = json.loads(group["body"])
    assert group["message_format"] == "forward" and len(payload["nodes"]) == 2
    assert all("探索地图" in node and "¥100.00" in node and "历史低价" in node for node in payload["nodes"])
    assert private["message_format"] == "text" and "探索地图" in private["body"]
    api.current = api.low = 8000
    await service.tick(NOW + timedelta(hours=1))
    group_new = next(row for row in queued(db, "steam:new:%") if row["target_kind"] == "group")
    assert group_new["message_format"] == "forward"
    assert all("新史低" in node and "¥80.00" in node for node in json.loads(group_new["body"])["nodes"])
    before = len(queued(db, "steam:new:%"))
    await service.tick(NOW + timedelta(hours=2))
    assert len(queued(db, "steam:new:%")) == before


async def test_long_new_low_bulletins_split_only_between_games_and_keep_valid_json(tmp_path):
    _, db, api, service = setup(tmp_path, 81)
    await service.tick(NOW)
    api.current = api.low = 8000
    await service.tick(NOW + timedelta(hours=1))
    groups = [row for row in queued(db, "steam:new:%") if row["target_kind"] == "group"]
    packets = [json.loads(row["body"]) for row in groups]
    assert len(groups) == 3 and [len(packet["nodes"]) for packet in packets] == [40, 40, 1]
    assert len(groups[0]["body"]) > 3500
    titles = [node.split("｜", 1)[0] for packet in packets for node in packet["nodes"]]
    assert len(set(titles)) == 81


@pytest.mark.parametrize("command,node_count", [
    ("#steam", 2), ("#steam 游戏1", 1), ("  #steam   游戏1  ", 1),
    ("#steam\t游戏1", 1), ("#steam\n游戏1", 1), ("#steam\u3000游戏1", 1),
    ("#steam 查询", 2), ("#steam 查询 游戏1", 1), ("#steam 查询\t游戏1", 1),
])
async def test_group_and_private_queries_reply_directly_without_queuing(tmp_path, command, node_count, monkeypatch):
    settings, db, _, service = setup(tmp_path)
    router = Router(settings, db)
    router.steam = service
    from packages.core.outbound_media import MediaReply
    from services.steam_notifier.board import Board

    def prepared(self, query):
        if query.mode == "lookup":
            assert query.selector == "游戏1"
            return "游戏1 ¥100.00"
        return MediaReply(text="本期 2 款", image=b"png")

    monkeypatch.setattr(Board, "respond", prepared)
    request = Request(800, 901, "group", 100, command, addressed=False, message_id=123, message_time=1000)
    answer = await router.handle(request)
    if node_count == 2:
        assert isinstance(answer, MediaReply) and answer.image
    else:
        assert answer == "游戏1 ¥100.00"
    assert not queued(db, "steam:query:%")
    answer = await router.handle(Request(800, 900, "private", 900, "#steam"))
    assert isinstance(answer, MediaReply) and "2 款" in answer.text


@pytest.mark.parametrize("text", ["/steamx", "//steam", "steam", "大家看看 #steam", "/help", "#status", "#feature steam off"])
async def test_unaddressed_non_steam_messages_are_ignored(tmp_path, text):
    settings, db, _, service = setup(tmp_path)
    router = Router(settings, db)
    router.steam = service

    async def unexpected(*args, **kwargs):
        raise AssertionError("Untriggered messages must not query games or group history")

    router.steam.queries.query = unexpected
    router.group_history.fetch = unexpected
    assert await router.handle(Request(800, 901, "group", 100, text, addressed=False)) is None
    assert queued(db) == []


@pytest.mark.parametrize("bot,user,kind,target", [
    (800, 901, "group", 999), (801, 901, "group", 100), (800, 800, "group", 100), (800, 901, "private", 901),
])
async def test_direct_steam_commands_respect_account_group_and_private_access(tmp_path, bot, user, kind, target):
    settings, db, _, service = setup(tmp_path)
    router = Router(settings, db)
    router.steam = service
    assert await router.handle(Request(bot, user, kind, target, "#steam", addressed=False)) is None
    assert queued(db) == []


@pytest.mark.parametrize("command", ["#steam subscribe 100", "#steam unsubscribe 100"])
@pytest.mark.parametrize("user", [900, 901])
async def test_plain_group_steam_management_requires_owner_private_chat(tmp_path, command, user):
    settings, db, _, service = setup(tmp_path)
    router = Router(settings, db)
    router.steam = service
    before = service.subscriptions()
    answer = await router.handle(Request(800, user, "group", 100, command, addressed=False))
    assert "私聊" in answer and service.subscriptions() == before
    assert queued(db) == []


def test_legacy_database_and_writers_keep_text_rows_during_concurrent_migration(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE outbox(id INTEGER PRIMARY KEY,dedupe_key TEXT UNIQUE NOT NULL,"
                     "target_kind TEXT NOT NULL,target_id INTEGER NOT NULL,body TEXT NOT NULL,status TEXT DEFAULT 'pending',"
                     "created_at REAL NOT NULL,expires_at REAL,next_attempt REAL DEFAULT 0,attempts INTEGER DEFAULT 0,last_error TEXT)")
        conn.execute("INSERT INTO outbox(dedupe_key,target_kind,target_id,body,created_at) VALUES(?,?,?,?,?)",
                     ("gmail:legacy", "private", 900, "old notice", NOW.timestamp()))
    with ThreadPoolExecutor(max_workers=4) as workers:
        list(workers.map(lambda _: Database(path), range(4)))
    with sqlite3.connect(path) as conn:
        conn.execute("INSERT INTO outbox(dedupe_key,target_kind,target_id,body,created_at) VALUES(?,?,?,?,?)",
                     ("ddl:old-writer", "private", 900, "old writer", NOW.timestamp()))
        assert conn.execute("SELECT message_format FROM outbox").fetchall() == [("text",), ("text",)]


class QQTransport:
    def __init__(self, failure=None):
        self.failure, self.sent, self.plain = failure, [], []

    def __call__(self, request):
        if request.url.path == "/get_login_info":
            return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"user_id": 800}})
        if request.url.path == "/get_status":
            return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"online": True}})
        if request.url.path == "/send_group_forward_msg":
            self.sent.append(json.loads(request.content))
            if self.failure == "timeout":
                raise httpx.ReadTimeout("synthetic missing acknowledgement")
            if self.failure == "rejected":
                return httpx.Response(200, json={"status": "failed", "retcode": 100})
        else:
            self.plain.append(json.loads(request.content))
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"message_id": 123}})


def delivery(tmp_path, failure=None):
    settings, db, _, _ = setup(tmp_path)
    transport = QQTransport(failure)
    client = NapCatClient(settings.model_copy(update={"napcat_http_url": "http://napcat.test"}), httpx.MockTransport(transport))
    return db, transport, Dispatcher(settings, db, client)


async def test_forward_transport_uses_bot_identity_and_literal_text_segments(tmp_path):
    db, transport, dispatcher = delivery(tmp_path)
    payload = {"title": "Steam精选", "nodes": ["游戏A [CQ:at,qq=all]", "游戏B"]}
    db.enqueue("steam:forward", "group", 100, json.dumps(payload), message_format="forward")
    await dispatcher.tick()
    assert queued(db)[0]["status"] == "sent" and transport.plain == []
    sent = transport.sent[0]
    assert sent["group_id"] == 100 and len(sent["messages"]) == 3
    assert all(node["type"] == "node" and node["data"]["uin"] == "800" for node in sent["messages"])
    assert sent["messages"][1]["data"]["content"] == [{"type": "text", "data": {"text": payload["nodes"][0]}}]
    await Dispatcher(dispatcher.settings, Database(db.path), dispatcher.client).tick()
    assert len(transport.sent) == 1


async def test_legacy_steam_group_queue_rows_also_use_forward_delivery(tmp_path):
    db, transport, dispatcher = delivery(tmp_path)
    db.enqueue("steam:legacy", "group", 100, "previously queued Steam text")
    await dispatcher.tick()
    assert len(transport.sent) == 1 and transport.plain == []
    assert transport.sent[0]["messages"][1]["data"]["content"][0]["data"]["text"] == "previously queued Steam text"


async def test_forward_acknowledgement_loss_is_retained_without_replay(tmp_path):
    db, transport, dispatcher = delivery(tmp_path, "timeout")
    db.enqueue("steam:uncertain", "group", 100, json.dumps({"title": "Steam", "nodes": ["游戏"]}), message_format="forward")
    await dispatcher.tick()
    assert queued(db)[0]["status"] == "uncertain"
    await Dispatcher(dispatcher.settings, Database(db.path), dispatcher.client).tick()
    assert len(transport.sent) == 1 and transport.plain == []


async def test_forward_rejections_have_bounded_retries(tmp_path, monkeypatch):
    db, transport, dispatcher = delivery(tmp_path, "rejected")
    clock = [NOW.timestamp()]
    monkeypatch.setattr("packages.core.notifications.time.time", lambda: clock[0])
    db.enqueue("steam:retry", "group", 100, json.dumps({"title": "Steam", "nodes": ["游戏"]}), message_format="forward")
    for _ in range(4):
        await dispatcher.tick()
        clock[0] += 1000
    assert len(transport.sent) == 3 and queued(db)[0]["status"] == "failed"


async def test_invalid_or_private_forward_payload_never_reaches_transport(tmp_path):
    db, transport, dispatcher = delivery(tmp_path)
    db.enqueue("steam:invalid", "group", 100, "not JSON", message_format="forward")
    db.enqueue("steam:wrong-scope", "group", 100, json.dumps({"title": "Steam", "nodes": ["game"]}), message_format="forward")
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET target_kind=?,target_id=? WHERE dedupe_key=?", ("private", 900, "steam:wrong-scope"))
    await dispatcher.tick()
    await dispatcher.tick()
    assert all(row["status"] == "failed" for row in queued(db))
    assert transport.sent == transport.plain == []


async def test_revoked_group_cannot_receive_an_already_queued_packet(tmp_path):
    db, transport, dispatcher = delivery(tmp_path)
    db.enqueue("steam:revoked", "group", 100, json.dumps({"title": "Steam", "nodes": ["game"]}), message_format="forward")
    db.set_state("access", "groups", [])
    await dispatcher.tick()
    assert queued(db)[0]["status"] == "cancelled" and transport.sent == []


async def test_batch_unsubscribe_cancels_only_selected_group_bulletins(tmp_path):
    from packages.core.admin_group_batch import preview
    from packages.core.admin_management import ManagementStore, process
    from packages.core.admin_workspace import workspace

    settings, db, _, service = setup(tmp_path)
    db.set_state("access", "groups", [100, 101])
    service.subscribe("group", 101)
    router = Router(settings, db)
    router.steam = service
    dispatcher = Dispatcher(settings, db, None)
    for key in ("steam:digest:today:group:100", "steam:new:low:group:100:part:1", "steam:query:q:group:100"):
        db.enqueue(key, "group", 100, "notice")
    db.enqueue("steam:digest:today:group:101", "group", 101, "other group")
    db.enqueue("steam:new:low:private:900", "private", 900, "owner")

    with pytest.raises(RuntimeError, match="rollback"):
        with db.transaction() as conn:
            service.unsubscribe("group", 100, conn=conn)
            assert conn.execute("SELECT count(*) FROM outbox WHERE status='cancelled'").fetchone()[0] == 2
            raise RuntimeError("rollback")
    assert all(row["status"] == "pending" and dispatcher.permitted(row) for row in queued(db))

    jobs = ManagementStore(settings, db)
    before = preview(workspace(router), ["100"])
    jobs.submit("batch-steam-off", "ui.group.batch", {
        "groups": ["100"], "revision": before["revision"], "changes": {"steam": False},
    }, confirmed=True)
    await process(router)
    assert jobs.job("batch-steam-off")["state"] == "done"
    assert service.subscriptions() == [{"target_kind": "group", "target_id": 101}]
    assert [(row["status"], dispatcher.permitted(row)) for row in queued(db)] == [
        ("cancelled", False), ("cancelled", False), ("pending", True), ("pending", True), ("pending", True),
    ]


@pytest.mark.parametrize("kind", ["new", "digest"])
async def test_steam_unsubscribe_during_rate_limit_wait_blocks_claimed_bulletin(tmp_path, monkeypatch, kind):
    db, transport, dispatcher = delivery(tmp_path)
    service = SteamService(dispatcher.settings, db)
    db.enqueue(f"steam:{kind}:queued:group:100", "group", 100, "bulletin")

    async def unsubscribe_before_send():
        assert queued(db)[0]["status"] == "sending"
        service.unsubscribe("group", 100)

    monkeypatch.setattr(dispatcher, "_reserve_send", unsubscribe_before_send)
    await dispatcher.tick()
    assert queued(db)[0]["status"] == "cancelled"
    assert transport.sent == transport.plain == []
