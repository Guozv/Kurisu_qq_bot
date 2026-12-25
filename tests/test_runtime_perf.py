"""Regression tests for Batch 1 runtime performance optimizations."""
from __future__ import annotations

import asyncio
import json
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from nonebot.adapters.onebot.v11 import HeartbeatMetaEvent, PrivateMessageEvent

from apps.qqbot.background import run_plugin_task
from apps.qqbot.registry import BackgroundTaskSpec, PluginSpec
from packages.core import qq_probe
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import NapCatClient
from packages.core.notifications import Dispatcher
from packages.core.qq_diagnostics import flush_diagnostics, observe_event
from packages.core.sticker_notes import DescriptionWorker, StickerNotes


def _settings(tmp_path):
    return Settings(
        _env_file=None,
        data_dir=tmp_path,
        bot_qq=800,
        owner_qq=900,
        allowed_groups="101",
        onebot_access_token="synthetic",
        napcat_http_url="http://onebot.test:3000",
        ddl_enabled=True,
        sticker_enabled=True,
        multimodal_enabled=True,
    )


def test_db_connect_sets_wal_performance_pragmas(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    with closing(db.connect()) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL durability preserved
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2  # MEMORY


async def test_napcat_client_reuses_persistent_http_client_and_closes(tmp_path):
    settings = _settings(tmp_path)
    calls = []

    def handler(request: httpx.Request):
        calls.append(request.url.path)
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"user_id": 800, "online": True}})

    client = NapCatClient(settings, transport=httpx.MockTransport(handler))
    assert await client.ready() is True
    first_http = client._http_client
    assert first_http is not None and not first_http.is_closed
    assert await client.ready() is True
    assert client._http_client is first_http
    assert calls == ["/get_login_info", "/get_status", "/get_login_info", "/get_status"]

    await client.close()
    assert client._http_client is None
    assert first_http.is_closed


async def test_dispatcher_empty_and_future_outbox_skip_ready_and_writes(tmp_path):
    settings = _settings(tmp_path)
    db = Database(settings.database_path)
    ready_calls = 0
    sent = []

    class SpyClient:
        async def ready(self):
            nonlocal ready_calls
            ready_calls += 1
            return True

        async def send(self, kind, target_id, body):
            sent.append((kind, target_id, body))

    tx_count = 0
    orig_tx = db.transaction

    @contextmanager
    def count_tx():
        nonlocal tx_count
        tx_count += 1
        with orig_tx() as conn:
            yield conn

    db.transaction = count_tx
    dispatcher = Dispatcher(settings, db, SpyClient())
    tx_count = 0

    # Empty outbox: zero write transactions, zero ready() probes
    assert await dispatcher.tick() == "ok"
    assert tx_count == 0
    assert ready_calls == 0

    # Future backoff row: zero write transactions, zero ready() probes
    db.enqueue("ddl:1:1:1", "private", 900, "future")
    with orig_tx() as conn:
        conn.execute("UPDATE outbox SET next_attempt=?", (time.time() + 600,))
    tx_count = 0
    assert await dispatcher.tick() == "ok"
    assert tx_count == 0
    assert ready_calls == 0

    # Expired row: expires cleanly without calling ready()
    db.enqueue("ddl:2:1:1", "private", 900, "expired", expires_at=time.time() - 5)
    assert await dispatcher.tick() == "ok"
    assert ready_calls == 0
    with closing(db.connect()) as conn:
        status = conn.execute("SELECT status FROM outbox WHERE dedupe_key='ddl:2:1:1'").fetchone()[0]
    assert status == "expired"

    # Due row: calls ready() and sends normally
    db.enqueue("ddl:3:1:1", "private", 900, "hello")
    assert await dispatcher.tick() == "ok"
    assert ready_calls == 1
    assert sent == [("private", 900, "hello")]


def test_observe_event_throttles_meta_heartbeats_and_preserves_counts(tmp_path):
    settings = _settings(tmp_path)
    db = Database(settings.database_path)
    tx_count = 0
    orig_tx = db.transaction

    @contextmanager
    def count_tx():
        nonlocal tx_count
        tx_count += 1
        with orig_tx() as conn:
            yield conn

    db.transaction = count_tx
    hb = HeartbeatMetaEvent(
        time=int(time.time()),
        self_id=800,
        post_type="meta_event",
        meta_event_type="heartbeat",
        status={"online": True, "good": True},
        interval=30000,
    )
    # First heartbeat flushes in exactly 1 transaction
    observe_event(db, settings, hb)
    assert tx_count == 1
    assert db.get_state("diagnostics", "transport_counts") == {"total": 1, "meta_event": 1}

    # Next 5 heartbeats within 15s incur zero SQLite writes
    for _ in range(5):
        observe_event(db, settings, hb)
    assert tx_count == 1

    # Incoming real message flushes all 5 buffered heartbeats + the message in 1 transaction
    msg = PrivateMessageEvent(
        time=int(time.time()),
        self_id=800,
        post_type="message",
        message_type="private",
        sub_type="friend",
        user_id=777,
        message_id=1,
        font=0,
        message=[{"type": "text", "data": {"text": "hi"}}],
        raw_message="hi",
        sender={"user_id": 777, "nickname": "test"},
    )
    observe_event(db, settings, msg)
    assert tx_count == 2
    assert db.get_state("diagnostics", "transport_counts") == {"total": 7, "meta_event": 6, "message": 1}
    assert db.get_state("diagnostics", "last_message_event")["post_type"] == "message"


async def test_run_plugin_task_throttles_health_writes_and_wakes_on_event(tmp_path):
    settings = _settings(tmp_path)
    db = Database(settings.database_path)
    writes = 0
    orig_set_state = db.set_state

    def count_set_state(ns, key, val):
        nonlocal writes
        if ns == "health":
            writes += 1
        return orig_set_state(ns, key, val)

    db.set_state = count_set_state
    ev = asyncio.Event()
    calls = 0
    second_done = asyncio.Event()

    async def cb(app):
        nonlocal calls
        calls += 1
        if calls == 2:
            second_done.set()

    plugin = PluginSpec("demo", "demo", {}, AsyncMock())
    task = BackgroundTaskSpec("loop", 15.0, cb, wait_event=lambda app: ev)
    app = SimpleNamespace(db=db)
    runner = asyncio.create_task(run_plugin_task(app, plugin, task))
    try:
        # Give loop a moment to run first iteration and enter wait
        await asyncio.sleep(0.05)
        assert calls == 1
        assert writes == 1
        start = time.monotonic()
        ev.set()
        await asyncio.wait_for(second_done.wait(), timeout=0.5)
        elapsed = time.monotonic() - start
        assert elapsed < 0.25
        await asyncio.sleep(0.02)
        # Identical "ok" status within 15s must not write health again
        assert writes == 1
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)


async def test_description_worker_skips_idle_writes_and_throttles_cleanup(tmp_path):
    settings = _settings(tmp_path)
    db = Database(settings.database_path)
    now = [2_000_000_000.0]
    db.execute_script(
        "CREATE TABLE IF NOT EXISTS sticker_assets ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, digest TEXT NOT NULL, "
        "name TEXT NOT NULL, mood TEXT NOT NULL DEFAULT '', face_id TEXT, image BLOB, "
        "size INTEGER NOT NULL, manual INTEGER NOT NULL, seen_at REAL NOT NULL, picked_at REAL NOT NULL DEFAULT 0)"
    )
    notes = StickerNotes(settings, db, clock=lambda: now[0])
    vision = SimpleNamespace(configured=True, describe=AsyncMock(return_value={}))
    worker = DescriptionWorker(notes, vision)
    notes._on_enqueue = worker.signal

    tx_count = 0
    orig_tx = db.transaction

    @contextmanager
    def count_tx():
        nonlocal tx_count
        tx_count += 1
        with orig_tx() as conn:
            yield conn

    db.transaction = count_tx
    # First idle tick runs cleanup once (1 write tx)
    await worker.tick()
    assert tx_count == 1

    # Second idle tick within 300s executes ZERO write transactions
    now[0] += 20
    await worker.tick()
    assert tx_count == 1

    # Enqueue signals wake_event immediately
    ev = worker.wake_event()
    assert not ev.is_set()
    with orig_tx() as conn:
        aid = conn.execute(
            "INSERT INTO sticker_assets(scope,digest,name,mood,face_id,image,size,manual,seen_at) "
            "VALUES(?,?,?,?,NULL,?,?,1,?)",
            ("800:global", "d" * 64, "test", "开心", b"img", 3, now[0]),
        ).lastrowid
    notes.enqueue([aid])
    assert ev.is_set()


async def test_description_worker_drains_backlog_without_waiting_for_fallback(tmp_path):
    settings = _settings(tmp_path)
    db = Database(settings.database_path)
    now = [2_000_000_000.0]
    db.execute_script(
        "CREATE TABLE IF NOT EXISTS sticker_assets ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT NOT NULL, digest TEXT NOT NULL, "
        "name TEXT NOT NULL, mood TEXT NOT NULL DEFAULT '', face_id TEXT, image BLOB, "
        "size INTEGER NOT NULL, manual INTEGER NOT NULL, seen_at REAL NOT NULL, picked_at REAL NOT NULL DEFAULT 0)"
    )
    notes = StickerNotes(settings, db, clock=lambda: now[0])
    described: list[int] = []
    all_done = asyncio.Event()

    async def fake_describe(img):
        described.append(len(described) + 1)
        if len(described) == 6:
            all_done.set()
        return {
            "usable": True,
            "mood": "开心",
            "title": "开心大笑",
            "visual": "卡通角色张嘴大笑并比出点赞手势。",
            "visible_text": "",
            "meaning": "表达真心开心或赞同对方的话。",
            "use_cases": ["听到好消息时表示开心", "附和群友的搞笑吐槽"],
            "avoid_cases": ["对方正在认真求助或抱怨难过时"],
            "style": "轻松欢快",
            "keywords": ["开心", "大笑", "点赞", "欢快"],
            "uncertainty": "",
        }

    vision = SimpleNamespace(configured=True, describe=AsyncMock(side_effect=fake_describe))
    worker = DescriptionWorker(notes, vision)
    notes._on_enqueue = worker.signal

    aids = []
    with db.transaction() as conn:
        for i in range(6):
            aids.append(
                conn.execute(
                    "INSERT INTO sticker_assets(scope,digest,name,mood,face_id,image,size,manual,seen_at) "
                    "VALUES(?,?,?,?,NULL,?,?,1,?)",
                    ("800:global", f"{i:064d}", f"s{i}", "开心", b"img", 3, now[0]),
                ).lastrowid
            )
    notes.enqueue(aids)

    plugin = PluginSpec("sticker", "sticker", {}, AsyncMock())
    task = BackgroundTaskSpec("describe", 20.0, lambda app: worker.tick(), wait_event=lambda app: worker.wake_event())
    runner = asyncio.create_task(run_plugin_task(SimpleNamespace(db=db), plugin, task))
    try:
        start = time.monotonic()
        await asyncio.wait_for(all_done.wait(), timeout=1.0)
        # Wait until the final _one() DB transaction commits before cancelling runner
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            with closing(db.connect()) as conn:
                ready_count = conn.execute(
                    "SELECT COUNT(*) FROM sticker_descriptions WHERE status='ready'"
                ).fetchone()[0]
            if ready_count == 6:
                break
            await asyncio.sleep(0.01)
        assert time.monotonic() - start < 0.8
        assert len(described) == 6
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)

    with closing(db.connect()) as conn:
        rows = conn.execute(
            "SELECT status, error, value FROM sticker_descriptions ORDER BY digest"
        ).fetchall()
    assert len(rows) == 6
    assert all(r["status"] == "ready" for r in rows)
    assert all(r["error"] == "" for r in rows)
    assert all(r["status"] not in ("queued", "running") for r in rows)
    for r in rows:
        data = json.loads(r["value"])
        assert data["usable"] is True
        assert data["title"] == "开心大笑"
        assert data["mood"] == "开心"
        assert len(data["use_cases"]) == 2

    # Once backlog is drained, idle tick executes zero write transactions
    tx_count = 0
    orig_tx = db.transaction

    @contextmanager
    def count_tx():
        nonlocal tx_count
        tx_count += 1
        with orig_tx() as conn:
            yield conn

    db.transaction = count_tx
    await worker.tick()
    assert tx_count == 0


async def test_qq_probe_closes_ephemeral_napcat_client_with_zero_residual_connections(tmp_path):
    open_conns = 0

    async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        nonlocal open_conns
        open_conns += 1
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                path = head.split(b"\r\n", 1)[0].split(b" ")[1].decode()
                content_len = 0
                for line in head.split(b"\r\n")[1:]:
                    if line.lower().startswith(b"content-length:"):
                        content_len = int(line.split(b":", 1)[1].strip())
                if content_len:
                    await reader.readexactly(content_len)
                if path == "/get_login_info":
                    body = json.dumps({"status": "ok", "retcode": 0, "data": {"user_id": 800}}).encode()
                elif path == "/get_status":
                    body = json.dumps({"status": "ok", "retcode": 0, "data": {"online": True}}).encode()
                else:
                    body = json.dumps({"status": "ok", "retcode": 0, "data": {"user_id": 900}}).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: keep-alive\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass
            open_conns -= 1

    server = await asyncio.start_server(handle_conn, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        settings = Settings(
            _env_file=None,
            data_dir=tmp_path,
            bot_qq=800,
            owner_qq=900,
            allowed_groups="101",
            onebot_access_token="synthetic",
            napcat_http_url=f"http://127.0.0.1:{port}",
        )
        db = Database(settings.database_path)
        db.set_state("diagnostics", "last_transport_event", {"at": time.time()})
        db.set_state("diagnostics", "onebot_connection", {"connected": True, "at": time.time()})
        for _ in range(8):
            res = await qq_probe.probe(settings, db)
            assert res["ready"] is True
        # Allow loop a brief tick for socket FIN delivery without invoking gc.collect()
        await asyncio.sleep(0.05)
        assert open_conns == 0
    finally:
        server.close()
        await server.wait_closed()


def test_flush_diagnostics_persists_buffered_meta_heartbeats(tmp_path):
    settings = _settings(tmp_path)
    db = Database(settings.database_path)
    hb = HeartbeatMetaEvent(
        time=int(time.time()),
        self_id=800,
        post_type="meta_event",
        meta_event_type="heartbeat",
        status={"online": True, "good": True},
        interval=30000,
    )
    for _ in range(6):
        observe_event(db, settings, hb)
    assert db.get_state("diagnostics", "transport_counts") == {"total": 1, "meta_event": 1}
    flush_diagnostics(db)
    assert db.get_state("diagnostics", "transport_counts") == {"total": 6, "meta_event": 6}
    # Second flush is a no-op
    flush_diagnostics(db)
    assert db.get_state("diagnostics", "transport_counts") == {"total": 6, "meta_event": 6}
