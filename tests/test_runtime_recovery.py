"""Fault injection without a real QQ transport or mailbox."""
import asyncio
from contextlib import closing, contextmanager
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.background import run_plugin_task, supervise
from apps.qqbot.registry import BackgroundTaskSpec, PluginSpec
from packages.core.db import Database
from packages.core.mail_queue import MailQueue
from packages.core.notifications import Dispatcher
from test_runtime_perf import _settings


@pytest.mark.parametrize("media", [True, False])
async def test_failed_receipt_does_not_freeze_or_replay(tmp_path, media):
    settings = _settings(tmp_path)
    db = Database(settings.database_path)
    client = AsyncMock()
    client.ready.return_value = True
    dispatcher = Dispatcher(settings, db, client)
    original = db.transaction
    faults = 0

    @contextmanager
    def flaky():
        nonlocal faults
        if faults:
            faults -= 1
            raise sqlite3.OperationalError("busy")
        with original() as c:
            yield c

    db.transaction = flaky

    async def sent(*args, **kwargs):
        nonlocal faults
        faults = 2

    if media:
        db.enqueue("quiz:1", "group", 101, "synthetic", message_format="image")
        from unittest.mock import patch
        from packages.core import quiz_cards

        async def receipt(*args, **kwargs):
            await sent()
            return {"message_id": 123}

        client._media_call.side_effect = receipt
        with patch.object(dispatcher, "permitted", return_value=True), patch.object(quiz_cards, "prepare", return_value=[]):
            assert await dispatcher.tick() == "media_uploading"
            await asyncio.wait([dispatcher.media_task])
    else:
        client.send.side_effect = sent
        db.enqueue("ddl:1", "private", 900, "first")
        with pytest.raises(sqlite3.OperationalError):
            await dispatcher.tick()
        client.send.side_effect = None
    with pytest.raises(sqlite3.OperationalError):
        await dispatcher.tick()
    assert dispatcher.media_task is None
    db.enqueue("ddl:2", "private", 900, "next")
    dispatcher.next_send = 0
    assert await dispatcher.tick() == "ok"
    assert await dispatcher.tick() == "ok"
    with closing(db.connect()) as c:
        assert [r[0] for r in c.execute("SELECT status FROM outbox ORDER BY id")] == ["uncertain", "sent"]
    assert client.send.await_count == (1 if media else 2)
    assert client._media_call.await_count == int(media)
    await dispatcher.close()


async def test_plugin_health_failure_does_not_replay_callback_or_lose_wake():
    ev, second = asyncio.Event(), asyncio.Event()
    writes = []
    calls = []

    def write(ns, name, status):
        writes.append(status)
        if len(writes) == 1:
            raise sqlite3.OperationalError("locked")

    async def callback(app):
        calls.append(True)
        if len(calls) == 2:
            second.set()

    app = SimpleNamespace(db=SimpleNamespace(get_state=lambda *_: True, set_state=write))
    runner = asyncio.create_task(run_plugin_task(
        app, PluginSpec("test", "", {}, None), BackgroundTaskSpec("job", 60, callback, wait_event=lambda _: ev)
    ))
    try:
        await asyncio.sleep(.05)
        assert len(calls) == 1 and not runner.done()
        ev.set()
        await asyncio.wait_for(second.wait(), 1)
        assert len(writes) == 2
    finally:
        runner.cancel()
        await asyncio.gather(runner, return_exceptions=True)


async def test_supervise_restarts_failed_loop_and_obeys_cancellation(tmp_path):
    db = Database(tmp_path / "test.sqlite3")
    calls = []
    restarted = asyncio.Event()

    async def worker():
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("do not log this value")
        restarted.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(supervise(db, "test", worker, minimum=.01))
    await asyncio.wait_for(restarted.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(calls) == 2
    assert db.get_state("supervision", "test")["error"] == "OperationalError"


async def test_mail_idle_skips_writes_and_rechecks_claim(tmp_path):
    settings = _settings(tmp_path)
    db = Database(settings.database_path)
    mail = MailQueue(settings, db)
    original = db.transaction
    attempts = []

    @contextmanager
    def claim_elsewhere():
        attempts.append(1)
        with original() as c:
            c.execute("UPDATE personal_mail SET status='running',lease='other',until_at=?", (time.time()+100,))
        with original() as c:
            yield c

    db.transaction = claim_elsewhere
    process = AsyncMock()
    assert await mail.tick(process) == "idle"
    assert not attempts
    with original() as c:
        c.execute("""INSERT INTO personal_mail(id,bot,owner,account,mid,gemini,rule_since,sender,subject,
            stamp,body,images,notes,status) VALUES('x',800,900,'a','m',0,0,'','',0,'','','','queued')""")
    assert await mail.tick(process) == "idle"
    assert await mail.tick(process) == "idle"
    assert len(attempts) == 1
    process.assert_not_awaited()


async def test_relay_restart_clears_stop_signal(tmp_path, monkeypatch):
    from apps.qqbot.router import Router

    settings = _settings(tmp_path)
    runtime = Router(settings, Database(settings.database_path)).relay
    v2 = runtime.v2
    stop = v2.stop_event
    v2.request_stop()
    assert stop.is_set()
    started = asyncio.Event()

    async def wait():
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(v2, "startup_sync", lambda **_: None)
    for name in ("intake_worker", "outbound_worker", "delivery_worker"):
        monkeypatch.setattr(v2, name, wait)
    monkeypatch.setattr(runtime, "_run_housekeeping", wait)
    task = asyncio.create_task(runtime.run())
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert not v2.stopping and not v2.stop_event.is_set()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert v2.stop_event.is_set()
