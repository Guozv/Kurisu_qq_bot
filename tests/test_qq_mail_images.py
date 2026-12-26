"""Login emails carry fresh QR pixels rather than host-only access instructions."""
import asyncio
import base64
import json
from email.parser import BytesParser
from email.policy import SMTP

import pytest

from packages.core.db import Database
from services.qq_supervisor.mail import (
    LoginQR,
    MailDispatcher,
    MailKnownFailure,
    MailUncertain,
    QrUnavailable,
    SMTPConfig,
    _send_smtp,
)

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jH1sAAAAASUVORK5CYII="
)


class CaptureSMTP:
    def set_debuglevel(self, level):
        assert level == 0

    def ehlo_or_helo_if_needed(self):
        pass

    def login(self, user, code):
        pass

    def mail(self, address):
        return 250, b"ok"

    def rcpt(self, address):
        return 250, b"ok"

    def docmd(self, command):
        return 354, b"ready"

    def send(self, data):
        self.data = data

    def getreply(self):
        return 250, b"accepted"

    def quit(self):
        pass


class Sender:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.error:
            raise self.error


def make_dispatcher(tmp_path, provider, *, sender=None, configured=True):
    db = Database(tmp_path / "bot.sqlite3")
    path = tmp_path / "mail.env"
    if configured:
        path.write_text("SMTP_AUTH_CODE=synthetic-code\n")
        path.chmod(0o600)
    clock = [1000.0]
    sender = sender or Sender()
    mail = MailDispatcher(db, path, bot_qq=100001, owner_qq=100002, clock=lambda: clock[0], sender=sender, qr_provider=provider)
    return db, clock, sender, mail


def rows(db):
    c = db.connect()
    try:
        return [dict(row) for row in c.execute("SELECT * FROM qq_mail_outbox ORDER BY id")]
    finally:
        c.close()


def test_qr_email_has_inline_image_downloadable_attachment_and_clean_chinese_copy(monkeypatch):
    smtp = CaptureSMTP()
    monkeypatch.setattr("services.qq_supervisor.mail.smtplib.SMTP_SSL", lambda *args, **kwargs: smtp)
    qr = LoginQR(PNG, 1793630583)
    body = ("Kurisu QQ Bot: reauth_required\n原因分类：session_invalidated\n"
            "故障时间：2026-11-02 22:45:00 UTC+8\n"
            "ssh -N -L 16099:127.0.0.1:16099 user@server.example\n"
            "浏览器地址：http://127.0.0.1:16099/webui\n")
    _send_smtp(SMTPConfig(user="100001@qq.com", from_address="100001@qq.com", to_address="100002@qq.com", auth_code="synthetic-code"), "QQ 需要扫码", body, "<image-test@localhost>", login_qr=qr)
    message = BytesParser(policy=SMTP).parsebytes(smtp.data.removesuffix(b".\r\n"))
    assert message.defects == [] and message.get_content_type() == "multipart/mixed"
    plain = message.get_body(preferencelist=("plain",)).get_content()
    markup = message.get_body(preferencelist=("html",)).get_content()
    assert "100001" in plain and "手机 QQ" in plain
    assert "2026-11-02 22:45:00 UTC+8" in plain and "二维码生成时间" in markup
    assert "刷新二维码" in plain and "当前助手对话" in plain
    for content in (plain, markup):
        assert "ssh -N" not in content and "127.0.0.1" not in content
        assert "reauth_required" not in content and "session_invalidated" not in content
    pictures = [part for part in message.walk() if part.get_content_type() == "image/png"]
    assert len(pictures) == 2
    inline = next(part for part in pictures if part.get_content_disposition() == "inline")
    attachment = next(part for part in pictures if part.get_content_disposition() == "attachment")
    assert inline["Content-ID"].strip("<>") in markup
    assert attachment.get_filename() == "qq-login-qr.png"
    assert inline.get_payload(decode=True) == attachment.get_payload(decode=True) == PNG
    assert "synthetic-code" not in smtp.data.decode("ascii")


@pytest.mark.parametrize("png", [b"not-an-image", b"\x89PNG\r\n\x1a\n", PNG + bytes(512 * 1024)])
def test_invalid_or_oversized_qr_png_is_rejected(png):
    with pytest.raises(ValueError):
        LoginQR(png, 1000)


@pytest.mark.parametrize("stamp", [None, True, float("nan"), float("inf"), -1])
def test_invalid_qr_generation_time_is_rejected(stamp):
    with pytest.raises(ValueError):
        LoginQR(PNG, stamp)


def test_qr_pixels_do_not_appear_in_repr():
    assert repr(PNG) not in repr(LoginQR(PNG, 1000))


async def test_login_png_is_fetched_only_at_send_time_and_not_saved_in_queue(tmp_path):
    called = []

    async def provider():
        called.append(True)
        return LoginQR(PNG, 1000)

    db, _, sender, mail = make_dispatcher(tmp_path, provider)
    mail.enqueue("image-incident", "reauth_required", "需要扫码")
    assert called == []
    assert await mail.tick() == "sent"
    assert called == [True]
    assert sender.calls[0][1]["login_qr"].png == PNG
    record = rows(db)[0]
    assert record["attempts"] == 1 and record["qr_failures"] == 0
    assert base64.b64encode(PNG).decode() not in json.dumps(record)


async def test_missing_mail_credentials_does_not_refresh_qr(tmp_path):
    async def forbidden():
        raise AssertionError("Should not generate unused login challenges")

    db, _, sender, mail = make_dispatcher(tmp_path, forbidden, configured=False)
    mail.enqueue("unconfigured-image", "reauth_required", "Need QR")
    assert await mail.tick() == "unconfigured"
    assert rows(db)[0]["attempts"] == rows(db)[0]["qr_failures"] == 0
    assert sender.calls == []


async def test_ordinary_alerts_do_not_request_or_attach_qr(tmp_path):
    async def forbidden():
        raise AssertionError("Ordinary alerts do not contain login challenges")

    _, _, sender, mail = make_dispatcher(tmp_path, forbidden)
    mail.enqueue("ordinary-alert", "offline", "QQ connection issue")
    assert await mail.tick() == "sent"
    assert sender.calls[0][1] == {}


async def test_qr_failure_is_bounded_separately_from_smtp_attempts(tmp_path):
    calls = []

    async def provider():
        calls.append(True)
        raise QrUnavailable("qr_read_failed")

    db, clock, sender, mail = make_dispatcher(tmp_path, provider)
    mail.enqueue("failed-image", "reauth_required", "Need QR")
    for now, expected in ((1000, "qr_retrying"), (1015, "qr_retrying"), (1045, "failed")):
        clock[0] = now
        assert await mail.tick() == expected
    record = rows(db)[0]
    assert record["qr_failures"] == 3 and record["attempts"] == 0
    assert record["last_error"] == "qr_read_failed" and len(calls) == 3
    assert await mail.tick() == "idle" and sender.calls == []


async def test_already_online_cancels_the_login_email_without_smtp(tmp_path):
    async def provider():
        raise QrUnavailable("already_online")

    db, _, sender, mail = make_dispatcher(tmp_path, provider)
    mail.enqueue("already-online", "reauth_required", "Need QR")
    assert await mail.tick() == "cancelled"
    record = rows(db)[0]
    assert record["attempts"] == record["qr_failures"] == 0
    assert record["last_error"] == "already_online" and sender.calls == []


@pytest.mark.parametrize("stamp,reason", [(800, "qr_stale"), (1006, "qr_stale")])
async def test_stale_or_future_images_are_not_sent(tmp_path, stamp, reason):
    async def provider():
        return LoginQR(PNG, stamp)

    db, _, sender, mail = make_dispatcher(tmp_path, provider)
    mail.enqueue("stale-image", "reauth_required", "Need QR")
    assert await mail.tick() == "qr_retrying"
    assert rows(db)[0]["last_error"] == reason and sender.calls == []


async def test_recovery_while_image_is_loading_cancels_the_pending_email(tmp_path):
    started, finish = asyncio.Event(), asyncio.Event()

    async def provider():
        started.set()
        await finish.wait()
        return LoginQR(PNG, 1000)

    db, _, sender, mail = make_dispatcher(tmp_path, provider)
    mail.enqueue("image-recovery-race", "reauth_required", "Need QR")
    task = asyncio.create_task(mail.tick())
    await started.wait()
    mail.enqueue("image-recovery-race", "recovered", "Online")
    finish.set()
    assert await task == "cancelled"
    assert sender.calls == [] and rows(db)[0]["attempts"] == 0


async def test_known_smtp_failure_fetches_new_qr_for_the_next_safe_attempt(tmp_path):
    called = []

    async def provider():
        stamp = 1000 if not called else 1060
        called.append(stamp)
        return LoginQR(PNG, stamp)

    sender = Sender(MailKnownFailure("smtp_recipient_rejected"))
    db, clock, sender, mail = make_dispatcher(tmp_path, provider, sender=sender)
    mail.enqueue("smtp-image-retry", "reauth_required", "Need QR")
    assert await mail.tick() == "retrying"
    clock[0] = 1060
    sender.error = None
    assert await mail.tick() == "sent"
    assert called == [1000, 1060] and rows(db)[0]["attempts"] == 2


async def test_uncertain_smtp_submission_does_not_refresh_or_replay_qr(tmp_path):
    called = []

    async def provider():
        called.append(True)
        return LoginQR(PNG, 1000)

    sender = Sender(MailUncertain("ack missing"))
    db, clock, _, mail = make_dispatcher(tmp_path, provider, sender=sender)
    mail.enqueue("uncertain-image", "reauth_required", "Need QR")
    assert await mail.tick() == "uncertain"
    clock[0] = 2000
    assert await mail.tick() == "idle"
    assert called == [True] and len(sender.calls) == 1 and rows(db)[0]["status"] == "uncertain"


def test_existing_queue_migrates_without_losing_pending_messages(tmp_path):
    db, _, _, mail = make_dispatcher(tmp_path, None)
    mail.enqueue("existing-image-table", "reauth_required", "Preserve pending body")
    with db.transaction() as conn:
        conn.execute("ALTER TABLE qq_mail_outbox DROP COLUMN qr_failures")
    MailDispatcher(db, tmp_path / "mail.env", bot_qq=100001, owner_qq=100002)
    record = rows(db)[0]
    assert record["body"] == "Preserve pending body"
    assert record["status"] == "pending" and record["qr_failures"] == 0
