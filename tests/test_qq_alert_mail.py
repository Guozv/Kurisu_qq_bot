"""SMTP delivery is independent of QQ and never blindly repeats uncertain DATA."""
import asyncio
import json
import os
import smtplib

import pytest

from packages.core.db import Database
from services.qq_supervisor.mail import (
    MailDispatcher,
    MailKnownFailure,
    MailUncertain,
    SMTPConfig,
    _send_smtp,
)

SECRET = "synthetic-smtp-code"


def write_config(path, extra="", code=SECRET):
    path.write_text(f"SMTP_AUTH_CODE={code}\n" + extra, encoding="utf-8")
    path.chmod(0o600)


class Sender:
    def __init__(self, error=None):
        self.calls, self.error = [], error

    def __call__(self, config, subject, body, message_id):
        self.calls.append((config, subject, body, message_id))
        if self.error:
            raise self.error


@pytest.fixture
def setup(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    config = tmp_path / "mail.env"
    clock = [1000.0]
    sender = Sender()
    dispatcher = MailDispatcher(db, config, bot_qq=100001, owner_qq=100002, clock=lambda: clock[0], sender=sender)
    return db, config, clock, sender, dispatcher


def rows(db):
    conn = db.connect()
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM qq_mail_outbox ORDER BY id")]
    finally:
        conn.close()


async def test_missing_credentials_keeps_queue_and_live_reload_delivers_once(setup):
    db, config, _, sender, dispatcher = setup
    assert dispatcher.enqueue("incident-1", "offline", "QQ temporarily offline")
    assert not dispatcher.enqueue("incident-1", "offline", "duplicate")
    assert await dispatcher.tick() == "unconfigured"
    assert rows(db)[0]["attempts"] == 0
    assert dispatcher.status()["config_status"] == "unconfigured"
    assert sender.calls == []
    write_config(config)
    assert await dispatcher.tick() == "sent"
    assert await dispatcher.tick() == "idle"
    assert len(sender.calls) == 1
    assert rows(db)[0]["status"] == "sent"
    assert rows(db)[0]["attempts"] == 1
    assert SECRET not in json.dumps(dispatcher.status())
    assert SECRET not in repr(sender.calls[0][0])
    sent_config = sender.calls[0][0]
    assert sent_config.user == sent_config.from_address == "100001@qq.com"
    assert sent_config.to_address == "100002@qq.com"
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0


@pytest.mark.parametrize("unsafe", ["world_readable", "file_symlink", "parent_symlink", "wrong_owner"])
async def test_unsafe_secret_files_cannot_send(setup, tmp_path, monkeypatch, unsafe):
    _, config, _, sender, dispatcher = setup
    write_config(config)
    if unsafe == "world_readable":
        config.chmod(0o644)
    elif unsafe == "file_symlink":
        other = tmp_path / "actual-secret"
        config.rename(other)
        config.symlink_to(other)
    elif unsafe == "parent_symlink":
        real = tmp_path / "real"
        real.mkdir()
        config.rename(real / "mail.env")
        link = tmp_path / "alias"
        link.symlink_to(real, target_is_directory=True)
        dispatcher.config_file = link / "mail.env"
    else:
        uid = os.getuid()
        monkeypatch.setattr("services.qq_supervisor.mail.os.getuid", lambda: uid + 1)
    dispatcher.enqueue("unsafe-incident", "reauth_required", "需要扫码")
    assert await dispatcher.tick() == "config_error"
    assert dispatcher.status()["configured"] is False
    assert sender.calls == []


@pytest.mark.parametrize("extra", [
    "SMTP_HOST=other.invalid\n", "SMTP_PORT=25\n", "SMTP_PORT=invalid\n",
    "MAIL_TO=100003@qq.com\n", "MAIL_FROM=100003@qq.com\n",
    "SMTP_USER=someone@qq.com\n", "MAIL_TO=other@qq.com\n", "MAIL_FROM=other@qq.com\n",
])
async def test_configuration_is_limited_to_the_authorized_sender_and_recipient(setup, extra):
    _, config, _, sender, dispatcher = setup
    write_config(config, extra)
    dispatcher.enqueue("wrong-destination", "test", "Explicit test")
    assert await dispatcher.tick() == "config_error"
    assert sender.calls == []


async def test_known_failure_backoff_and_three_attempt_budget_survive_restart(setup):
    db, config, clock, sender, dispatcher = setup
    write_config(config)
    sender.error = MailKnownFailure("contains-sensitive-response-" + SECRET)
    dispatcher.enqueue("retry-incident", "offline", "QQ offline")
    assert await dispatcher.tick() == "retrying"
    assert rows(db)[0]["next_attempt"] == 1060
    clock[0] = 1059
    assert await dispatcher.tick() == "idle"
    assert len(sender.calls) == 1
    restarted = MailDispatcher(db, config, bot_qq=100001, owner_qq=100002, clock=lambda: clock[0], sender=sender)
    clock[0] = 1060
    assert await restarted.tick() == "retrying"
    assert rows(db)[0]["next_attempt"] == 1360
    clock[0] = 1360
    assert await restarted.tick() == "failed"
    clock[0] += 10000
    assert await restarted.tick() == "idle"
    assert len(sender.calls) == 3
    assert rows(db)[0]["attempts"] == 3
    assert SECRET not in json.dumps(rows(db))
    assert SECRET not in json.dumps(restarted.status())


@pytest.mark.parametrize("error", [MailUncertain("lost final acknowledgement"), RuntimeError(SECRET)])
async def test_uncertain_submission_is_not_automatically_replayed(setup, error):
    db, config, clock, sender, dispatcher = setup
    write_config(config)
    sender.error = error
    dispatcher.enqueue("uncertain-incident", "reauth_required", "Need QR")
    assert await dispatcher.tick() == "uncertain"
    sender.error = None
    clock[0] += 10000
    restarted = MailDispatcher(db, config, bot_qq=100001, owner_qq=100002, clock=lambda: clock[0], sender=sender)
    assert await restarted.tick() == "idle"
    assert len(sender.calls) == 1
    assert rows(db)[0]["status"] == "uncertain"
    assert SECRET not in json.dumps(rows(db))


async def test_crash_after_claim_is_retained_as_uncertain_on_restart(setup):
    db, config, clock, sender, dispatcher = setup
    write_config(config)
    dispatcher.enqueue("crashed-incident", "offline", "QQ offline")
    with db.transaction() as conn:
        conn.execute("UPDATE qq_mail_outbox SET status='sending',attempts=1")
    restarted = MailDispatcher(db, config, bot_qq=100001, owner_qq=100002, clock=lambda: clock[0], sender=sender)
    assert await restarted.tick() == "idle"
    assert rows(db)[0]["status"] == "uncertain"
    assert rows(db)[0]["last_error"] == "interrupted_send"
    assert sender.calls == []


async def test_recovery_without_a_sent_alert_only_cancels_stale_notifications(setup):
    db, config, _, sender, dispatcher = setup
    dispatcher.enqueue("short-outage", "offline", "Offline")
    assert await dispatcher.tick() == "unconfigured"
    dispatcher.enqueue("short-outage", "recovered", "Online again")
    write_config(config)
    assert await dispatcher.tick() == "idle"
    assert [row["status"] for row in rows(db)] == ["cancelled", "cancelled"]
    assert sender.calls == []


@pytest.mark.parametrize("first_error", [None, MailUncertain("unconfirmed")])
async def test_published_or_uncertain_alert_gets_one_recovery_notice(setup, first_error):
    db, config, _, sender, dispatcher = setup
    write_config(config)
    sender.error = first_error
    dispatcher.enqueue("published-outage", "reauth_required", "Need QR")
    assert await dispatcher.tick() in {"sent", "uncertain"}
    sender.error = None
    assert dispatcher.enqueue("published-outage", "recovered", "Online again")
    assert not dispatcher.enqueue("published-outage", "recovered", "Duplicate")
    assert await dispatcher.tick() == "sent"
    assert await dispatcher.tick() == "idle"
    assert len(sender.calls) == 2
    assert rows(db)[1]["status"] == "sent"


async def test_reauth_notice_supersedes_unsent_generic_offline_notice(setup):
    db, config, _, sender, dispatcher = setup
    write_config(config)
    dispatcher.enqueue("escalated", "offline", "Offline")
    dispatcher.enqueue("escalated", "reauth_required", "Need QR")
    assert await dispatcher.tick() == "sent"
    assert [row["status"] for row in rows(db)] == ["cancelled", "sent"]
    assert len(sender.calls) == 1
    assert "扫码" in sender.calls[0][1]


async def test_recovery_during_known_failed_send_does_not_emit_stale_mail(setup):
    db, config, clock, _, _ = setup
    write_config(config)
    started, finish = asyncio.Event(), asyncio.Event()

    async def delayed_sender(*args):
        started.set()
        await finish.wait()
        raise MailKnownFailure("pre_data_connection_failure")

    dispatcher = MailDispatcher(db, config, bot_qq=100001, owner_qq=100002, clock=lambda: clock[0], sender=delayed_sender)
    dispatcher.enqueue("racing-outage", "offline", "Offline")
    task = asyncio.create_task(dispatcher.tick())
    await started.wait()
    dispatcher.enqueue("racing-outage", "recovered", "Online again")
    finish.set()
    assert await task == "cancelled"
    assert await dispatcher.tick() == "idle"
    assert [row["status"] for row in rows(db)] == ["cancelled", "cancelled"]


async def test_concurrent_ticks_claim_one_message_once(setup):
    _, config, _, sender, dispatcher = setup
    write_config(config)
    dispatcher.enqueue("one-test", "test", "Explicit test")
    assert sorted(await asyncio.gather(dispatcher.tick(), dispatcher.tick())) == ["idle", "sent"]
    assert len(sender.calls) == 1


class FakeSMTP:
    def __init__(self, fault=None):
        self.fault, self.data, self.closed = fault, None, False

    def set_debuglevel(self, level):
        assert level == 0

    def ehlo_or_helo_if_needed(self):
        pass

    def login(self, user, code):
        if self.fault == "auth":
            raise smtplib.SMTPAuthenticationError(535, SECRET.encode())

    def mail(self, address):
        return 250, b"ok"

    def rcpt(self, address):
        return 250, b"ok"

    def docmd(self, command):
        assert command == "DATA"
        return (554, SECRET.encode()) if self.fault == "data_rejected" else (354, b"go ahead")

    def send(self, data):
        self.data = data
        if self.fault == "partial_data":
            raise OSError(SECRET)

    def getreply(self):
        if self.fault == "lost_ack":
            raise smtplib.SMTPServerDisconnected(SECRET)
        return (451, SECRET.encode()) if self.fault == "submission_rejected" else (250, b"accepted")

    def quit(self):
        if self.fault == "quit":
            raise OSError(SECRET)

    def close(self):
        self.closed = True


@pytest.mark.parametrize("fault,expected", [
    ("auth", MailKnownFailure), ("data_rejected", MailKnownFailure),
    ("partial_data", MailUncertain), ("lost_ack", MailUncertain),
    ("submission_rejected", MailKnownFailure),
])
def test_smtp_classifies_submission_boundary_without_leaking_server_text(monkeypatch, fault, expected):
    smtp = FakeSMTP(fault)
    monkeypatch.setattr("services.qq_supervisor.mail.smtplib.SMTP_SSL", lambda *a, **k: smtp)
    with pytest.raises(expected) as error:
        _send_smtp(SMTPConfig(user="100001@qq.com", from_address="100001@qq.com", to_address="100002@qq.com", auth_code=SECRET), "Test", "Alert", "<test@localhost>")
    assert SECRET not in str(error.value)
    assert smtp.closed
    if fault in {"auth", "data_rejected"}:
        assert smtp.data is None


def test_accepted_smtp_message_remains_sent_if_quit_fails(monkeypatch):
    smtp = FakeSMTP("quit")
    monkeypatch.setattr("services.qq_supervisor.mail.smtplib.SMTP_SSL", lambda *a, **k: smtp)
    _send_smtp(SMTPConfig(user="100001@qq.com", from_address="100001@qq.com", to_address="100002@qq.com", auth_code=SECRET), "Test", "Alert", "<test@localhost>")
    assert smtp.data.endswith(b"\r\n.\r\n")
    assert b"Message-ID: <test@localhost>" in smtp.data
    assert SECRET.encode() not in smtp.data


@pytest.mark.parametrize("incident,kind,body", [("", "offline", "x"), ("bad\nheader", "offline", "x"),
                                               ("ok", "other", "x"), ("ok", [], "x"), ("ok", "test", "")])
def test_invalid_alerts_are_rejected_without_inserting_rows(setup, incident, kind, body):
    db, _, _, _, dispatcher = setup
    with pytest.raises(ValueError):
        dispatcher.enqueue(incident, kind, body)
    assert rows(db) == []


@pytest.mark.parametrize("bot,owner", [(0, 100002), (100001, 0)])
async def test_mail_requires_configured_qq_identities(tmp_path, bot, owner):
    config = tmp_path / "mail.env"
    write_config(config)
    sender = Sender()
    dispatcher = MailDispatcher(Database(tmp_path / "mail.db"), config,
                                bot_qq=bot, owner_qq=owner, sender=sender)
    dispatcher.enqueue("invalid-identity", "test", "Explicit test")
    assert await dispatcher.tick() == "config_error"
    assert not sender.calls
