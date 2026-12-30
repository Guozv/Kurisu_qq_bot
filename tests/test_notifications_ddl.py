"""Deadline scheduling/notification delivery integration regressions."""

from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from packages.core.db import Database
from packages.core.napcat import SendRejected, SendUncertain
from packages.core.notifications import Dispatcher
from services.ddl_reminder import ReminderService

NOW = 2_000_000_000.0
OWNER = 12345678


class FakeClient:
    def __init__(self, exception=None):
        self.sent = []
        self.exception = exception

    async def ready(self):
        return True

    async def send(self, kind, target_id, body):
        self.sent.append((kind, target_id, body))
        if self.exception is not None:
            raise self.exception
        return {"message_id": len(self.sent)}


@pytest.fixture
def setup(tmp_path):
    settings = SimpleNamespace(owner_qq=OWNER, timezone="Asia/Hong_Kong", ddl_enabled=True, group_ids=[])
    db = Database(tmp_path / "bot.sqlite3")
    return settings, db, ReminderService(settings, db)


def statuses(db):
    with db.transaction() as conn:
        return [row[0] for row in conn.execute("SELECT status FROM outbox ORDER BY id")]


@pytest.mark.asyncio
async def test_completed_deadline_never_reaches_transport(setup):
    settings, db, reminders = setup
    reminder_id = reminders.create(OWNER, "报告", NOW + 60, now=NOW)
    await reminders.tick(now=NOW + 61)
    reminders.complete(OWNER, reminder_id)
    client = FakeClient()
    await Dispatcher(settings, db, client).tick()
    assert client.sent == []
    assert statuses(db) == ["cancelled"]


@pytest.mark.asyncio
async def test_task_and_dispatcher_restart_do_not_resend_acknowledged_notice(setup):
    settings, db, reminders = setup
    reminders.create(OWNER, "报告", NOW + 60, now=NOW)
    await reminders.tick(now=NOW + 61)
    client = FakeClient()
    await Dispatcher(settings, db, client).tick()
    await ReminderService(settings, Database(db.path)).tick(now=NOW + 120)
    await Dispatcher(settings, Database(db.path), client).tick()
    assert len(client.sent) == 1
    assert statuses(db) == ["sent"]


@pytest.mark.asyncio
async def test_missing_ack_and_interrupted_send_are_retained_without_automatic_replay(setup):
    settings, db, reminders = setup
    reminders.create(OWNER, "报告", NOW + 60, now=NOW)
    await reminders.tick(now=NOW + 61)
    client = FakeClient(SendUncertain("missing acknowledgement"))
    await Dispatcher(settings, db, client).tick()
    assert statuses(db) == ["uncertain"]
    client.exception = None
    restarted = Dispatcher(settings, db, client)
    await restarted.tick()
    assert len(client.sent) == 1
    db.enqueue("ddl:2:1:1", "private", OWNER, "第二个提醒")
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='sending' WHERE dedupe_key='ddl:2:1:1'")
    await Dispatcher(settings, db, client).tick()
    assert statuses(db) == ["uncertain", "uncertain"]
    assert len(client.sent) == 1


@pytest.mark.asyncio
async def test_known_rejection_retries_at_most_three_times(setup, monkeypatch):
    settings, db, reminders = setup
    clock = [NOW]
    monkeypatch.setattr("packages.core.notifications.time.time", lambda: clock[0])
    reminders.create(OWNER, "报告", NOW + 60, now=NOW)
    await reminders.tick(now=NOW + 61)
    client = FakeClient(SendRejected("explicit OneBot failure"))
    dispatcher = Dispatcher(settings, db, client)
    for _ in range(4):
        await dispatcher.tick()
        clock[0] += 1000
    assert len(client.sent) == 3
    assert statuses(db) == ["failed"]


@pytest.mark.asyncio
async def test_cancellation_after_claim_before_transport_is_rechecked(setup, monkeypatch):
    settings, db, reminders = setup
    reminder_id = reminders.create(OWNER, "报告", NOW + 60, now=NOW)
    await reminders.tick(now=NOW + 61)
    client = FakeClient()
    dispatcher = Dispatcher(settings, db, client)
    original_transaction = db.transaction
    cancelled = False

    @contextmanager
    def cancel_after_claim():
        nonlocal cancelled
        with original_transaction() as conn:
            yield conn
        if not cancelled:
            with original_transaction() as conn:
                claimed = conn.execute("SELECT 1 FROM outbox WHERE status='sending'").fetchone()
            if claimed:
                # Simulates the separate reminder/bot process committing done
                # after the dispatcher claims but before it calls transport.
                cancelled = True
                reminders.complete(OWNER, reminder_id)

    monkeypatch.setattr(db, "transaction", cancel_after_claim)
    await dispatcher.tick()
    assert cancelled
    assert client.sent == []
    assert statuses(db) == ["cancelled"]


@pytest.mark.asyncio
async def test_env_disabled_deadline_feature_suppresses_existing_queue(setup):
    settings, db, reminders = setup
    reminders.create(OWNER, "报告", NOW + 60, now=NOW)
    await reminders.tick(now=NOW + 61)
    settings.ddl_enabled = False
    client = FakeClient()
    await Dispatcher(settings, db, client).tick()
    assert client.sent == []
    assert statuses(db) == ["cancelled"]


@pytest.mark.asyncio
async def test_expiration_is_rechecked_after_readiness_network_request(setup, monkeypatch):
    settings, db, _ = setup
    clock = [NOW]
    monkeypatch.setattr("packages.core.notifications.time.time", lambda: clock[0])
    db.enqueue("ddl:1:1:1", "private", OWNER, "有有效期的提醒", expires_at=NOW + 1)

    class SlowReadyClient(FakeClient):
        async def ready(self):
            clock[0] += 20
            return True

    client = SlowReadyClient()
    await Dispatcher(settings, db, client).tick()
    assert client.sent == []
    assert statuses(db) == ["expired"]
