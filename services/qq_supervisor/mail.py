"""Independent, bounded SMTP alerts; credentials never enter the QQ runtime."""
from __future__ import annotations

import asyncio
import hashlib
import html
import inspect
import io
import math
import os
import re
import smtplib
import ssl
import stat
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formatdate
from pathlib import Path

from dotenv import dotenv_values

KINDS = {"offline", "reauth_required", "recovered", "test"}
SUBJECTS = {
    "offline": "QQ 连接异常", "reauth_required": "QQ 需要重新扫码登录",
    "recovered": "QQ 连接已恢复", "test": "邮件告警测试",
}
STATES = {"pending", "sending", "sent", "cancelled", "failed", "uncertain"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS qq_mail_outbox (
 id INTEGER PRIMARY KEY,
 incident_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('offline','reauth_required','recovered','test')),
 subject TEXT NOT NULL, body TEXT NOT NULL, message_id TEXT NOT NULL UNIQUE,
 status TEXT NOT NULL DEFAULT 'pending'
   CHECK(status IN ('pending','sending','sent','cancelled','failed','uncertain')),
 created_at REAL NOT NULL, updated_at REAL NOT NULL,
 attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
 qr_failures INTEGER NOT NULL DEFAULT 0,
 last_error TEXT,
 UNIQUE(incident_id,kind)
);
CREATE INDEX IF NOT EXISTS qq_mail_ready ON qq_mail_outbox(status,next_attempt,id);
"""


@dataclass(frozen=True)
class SMTPConfig:
    host: str = "smtp.qq.com"
    port: int = 465
    user: str = ""
    auth_code: str = field(default="", repr=False)
    from_address: str = ""
    to_address: str = ""


@dataclass(frozen=True)
class LoginQR:
    png: bytes = field(repr=False)
    generated_at: float

    def __post_init__(self):
        if (not isinstance(self.png, bytes) or not self.png.startswith(b"\x89PNG\r\n\x1a\n")
                or not 24 <= len(self.png) <= 512 * 1024):
            raise ValueError("Invalid QQ login PNG")
        if (not isinstance(self.generated_at, (int, float)) or isinstance(self.generated_at, bool)
                or not math.isfinite(self.generated_at) or not 0 < self.generated_at < 253402300799):
            raise ValueError("Invalid QQ login generation time")


QR_CAPTURE_TIMEOUT_SECONDS = 25
QR_REASONS = {"already_online", "qr_unavailable", "qr_generating", "qr_refresh_failed", "qr_read_failed",
              "qr_invalid", "qr_stale", "qr_timeout", "qr_wrong_account", "qr_unauthorized"}


class QrUnavailable(Exception):
    def __init__(self, reason="qr_unavailable"):
        self.reason = reason if reason in QR_REASONS else "qr_unavailable"
        super().__init__(self.reason)


class MailKnownFailure(Exception):
    """The server is known not to have accepted this message."""


class MailUncertain(Exception):
    """DATA may have been accepted; an automatic replay is unsafe."""


class _ConfigError(Exception):
    pass


def _load_config(path, bot_qq, owner_qq):
    path = Path(path).absolute()
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise _ConfigError("unsafe_config_path")
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None
    except OSError:
        raise _ConfigError("config_unreadable") from None
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077
                or info.st_uid != os.getuid() or info.st_size > 16384):
            raise _ConfigError("unsafe_config_permissions")
        with os.fdopen(descriptor, encoding="utf-8") as stream:
            descriptor = None
            values = dotenv_values(stream=io.StringIO(stream.read()), interpolate=False)
    except (UnicodeError, OSError):
        raise _ConfigError("config_unreadable") from None
    finally:
        if descriptor is not None:
            os.close(descriptor)
    code = values.get("SMTP_AUTH_CODE", "") or ""
    if not code.strip():
        return None
    if not all(type(qq) is int and qq > 0 for qq in (bot_qq, owner_qq)):
        raise _ConfigError("invalid_smtp_config")
    source = f"{bot_qq}@qq.com"
    destination = f"{owner_qq}@qq.com"
    try:
        config = SMTPConfig(
            host=values.get("SMTP_HOST") or "smtp.qq.com",
            port=int(values.get("SMTP_PORT") or 465),
            user=values.get("SMTP_USER") or source,
            auth_code=code.strip(),
            from_address=values.get("MAIL_FROM") or source,
            to_address=values.get("MAIL_TO") or destination,
        )
    except (TypeError, ValueError):
        raise _ConfigError("invalid_smtp_config") from None
    if (config.host != "smtp.qq.com" or config.port != 465 or config.user != source
            or config.from_address != source or config.to_address != destination
            or len(config.auth_code) > 256 or any(ord(c) < 33 or ord(c) > 126 for c in config.auth_code)):
        raise _ConfigError("invalid_smtp_config")
    return config


def _qr_contents(body, login_qr, account):
    stamp = datetime.fromtimestamp(login_qr.generated_at, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S UTC+8")
    # The old alert body contained internal routes/commands. Only a human-readable
    # event timestamp is reused; the primary email is a complete scanning flow.
    event_time = None
    for line in body.splitlines():
        if re.match(r"^(?:故障时间|发生时间|检测时间|开始时间)[：:]", line.strip()):
            match = re.search(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(?::\d\d)?(?: UTC\+8)?", line)
            if match:
                event_time = match.group(0)
                break
    event = f"故障时间：{event_time}\n" if event_time else ""
    text = (f"QQ 机器人 {account} 需要重新扫码登录。\n"
            f"请使用机器人账号 {account} 的手机 QQ 扫描邮件里的二维码，并在手机确认。\n"
            f"{event}二维码生成时间：{stamp}\n"
            "二维码短时有效。看不到正文图片时，请打开附件 qq-login-qr.png。\n"
            "如果二维码已过期，请回到当前助手对话里说“刷新二维码”，获取新的图片。\n")
    cid = "qq-login-qr-" + hashlib.sha256(login_qr.png).hexdigest()[:20] + "@kurisu.local"
    event_html = f"<p>故障时间：{html.escape(event_time)}</p>" if event_time else ""
    markup = ("<!doctype html><html><body>"
              f"<p><strong>QQ 机器人 {account} 需要重新扫码登录。</strong></p>"
              f"<p>请使用机器人账号 <strong>{account}</strong> 的手机 QQ 扫描下面的二维码，并在手机确认。</p>"
              f"{event_html}<p><img src=\"cid:{cid}\" alt=\"QQ 登录二维码\" width=\"260\" height=\"260\"></p>"
              f"<p>二维码生成时间：{html.escape(stamp)}</p>"
              "<p>二维码短时有效。看不到正文图片时，请打开附件 <strong>qq-login-qr.png</strong>。</p>"
              "<p>如果二维码已过期，请回到当前助手对话里说“刷新二维码”，获取新的图片。</p>"
              "</body></html>")
    return text, markup, cid


def _send_smtp(config, subject, body, message_id, *, login_qr=None):
    message = EmailMessage()
    message["From"], message["To"] = config.from_address, config.to_address
    message["Subject"], message["Message-ID"] = subject, message_id
    message["Date"] = formatdate(usegmt=True)
    if login_qr is None:
        message.set_content(body, charset="utf-8", cte="base64")
    else:
        if not isinstance(login_qr, LoginQR):
            raise MailKnownFailure("invalid_login_qr")
        text, markup, cid = _qr_contents(body, login_qr, html.escape(config.user.partition("@")[0]))
        message.set_content(text, charset="utf-8", cte="base64")
        message.add_alternative(markup, subtype="html", charset="utf-8", cte="base64")
        message.get_payload()[-1].add_related(login_qr.png, maintype="image", subtype="png",
                                             cid="<" + cid + ">", disposition="inline")
        message.add_attachment(login_qr.png, maintype="image", subtype="png", filename="qq-login-qr.png")
    raw = message.as_bytes(policy=SMTP)
    raw = re.sub(br"(?m)^\.", b"..", raw)
    if not raw.endswith(b"\r\n"):
        raw += b"\r\n"
    smtp = None
    data_started = False
    accepted = False
    try:
        smtp = smtplib.SMTP_SSL(config.host, config.port, timeout=10, context=ssl.create_default_context())
        smtp.set_debuglevel(0)
        smtp.ehlo_or_helo_if_needed()
        smtp.login(config.user, config.auth_code)
        code, _ = smtp.mail(config.from_address)
        if code != 250:
            raise MailKnownFailure("smtp_sender_rejected")
        code, _ = smtp.rcpt(config.to_address)
        if code not in {250, 251}:
            raise MailKnownFailure("smtp_recipient_rejected")
        code, _ = smtp.docmd("DATA")
        if code != 354:
            raise MailKnownFailure("smtp_data_rejected")
        # From this point a socket failure can mean a lost acknowledgement.
        data_started = True
        smtp.send(raw + b".\r\n")
        code, _ = smtp.getreply()
        if code != 250:
            raise MailKnownFailure("smtp_submission_rejected")
        accepted = True
    except MailKnownFailure:
        raise
    except (smtplib.SMTPException, OSError) as exc:
        if data_started:
            raise MailUncertain(type(exc).__name__) from None
        raise MailKnownFailure(type(exc).__name__) from None
    finally:
        if smtp is not None:
            try:
                if accepted:
                    smtp.quit()
                else:
                    smtp.close()
            except (smtplib.SMTPException, OSError):
                try:
                    smtp.close()
                except (smtplib.SMTPException, OSError):
                    pass


class MailDispatcher:
    def __init__(self, db, config_file, *, bot_qq, owner_qq, clock=time.time, sender=None, qr_provider=None):
        self.bot_qq, self.owner_qq = bot_qq, owner_qq
        self.db, self.config_file, self.clock = db, Path(config_file), clock
        self.sender = sender or _send_smtp
        self.qr_provider = qr_provider
        self._lock = asyncio.Lock()
        db.execute_script(SCHEMA)
        # The supervisor acquires its process lock before constructing us.
        with db.transaction() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(qq_mail_outbox)")}
            if "qr_failures" not in columns:
                conn.execute("ALTER TABLE qq_mail_outbox ADD COLUMN qr_failures INTEGER NOT NULL DEFAULT 0")
            conn.execute("UPDATE qq_mail_outbox SET status='uncertain',last_error='interrupted_send',updated_at=? "
                         "WHERE status='sending'", (clock(),))

    def _record(self, status, error=None):
        self.db.set_state("qq_alert_mail", "health", {
            "at": self.clock(), "status": status, "last_error": error,
        })
        return status

    def _configuration(self):
        try:
            config = _load_config(self.config_file, self.bot_qq, self.owner_qq)
            return config, "configured" if config else "unconfigured", None
        except _ConfigError as exc:
            return None, "config_error", str(exc)

    def enqueue(self, incident_id, kind, body):
        if (not isinstance(incident_id, str) or not incident_id or len(incident_id) > 128
                or any(ord(c) < 33 or ord(c) > 126 for c in incident_id)
                or not isinstance(kind, str) or kind not in KINDS
                or not isinstance(body, str) or not body.strip() or len(body) > 12000):
            raise ValueError("Invalid mail alert")
        now = self.clock()
        digest = hashlib.sha256((incident_id + ":" + kind).encode()).hexdigest()
        with self.db.transaction() as conn:
            state, error = "pending", None
            if kind == "recovered":
                conn.execute("UPDATE qq_mail_outbox SET status='cancelled',last_error='incident_recovered',updated_at=? "
                             "WHERE incident_id=? AND kind IN ('offline','reauth_required') AND status='pending'",
                             (now, incident_id))
                prior = conn.execute("SELECT 1 FROM qq_mail_outbox WHERE incident_id=? "
                                     "AND kind IN ('offline','reauth_required') "
                                     "AND status IN ('sent','uncertain','sending')", (incident_id,)).fetchone()
                if not prior:
                    state, error = "cancelled", "recovery_without_prior_alert"
            elif kind == "reauth_required":
                conn.execute("UPDATE qq_mail_outbox SET status='cancelled',last_error='superseded_by_reauth',updated_at=? "
                             "WHERE incident_id=? AND kind='offline' AND status='pending'", (now, incident_id))
            cur = conn.execute(
                "INSERT OR IGNORE INTO qq_mail_outbox(incident_id,kind,subject,body,message_id,created_at,updated_at,status,last_error) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (incident_id, kind, "Kurisu QQ Bot — " + SUBJECTS[kind], body,
                 f"<kurisu-qq-{digest}@qq.com>", now, now, state, error),
            )
            return cur.rowcount == 1

    def status(self):
        config, config_status, error = self._configuration()
        conn = self.db.connect()
        try:
            counts = Counter({row["status"]: row["n"] for row in conn.execute(
                "SELECT status,count(*) n FROM qq_mail_outbox GROUP BY status",
            )})
        finally:
            conn.close()
        health = self.db.get_state("qq_alert_mail", "health", {})
        last = health.get("status", "configured")
        if last in {"unconfigured", "config_error"}:
            last = "configured"
        return {"configured": config is not None, "config_status": config_status,
                "status": config_status if config is None else last,
                "queue_counts": {state: counts[state] for state in sorted(STATES)},
                "last_error": error or health.get("last_error")}

    async def _fresh_qr(self):
        try:
            value = self.qr_provider()
            qr = await asyncio.wait_for(value, timeout=QR_CAPTURE_TIMEOUT_SECONDS) if inspect.isawaitable(value) else value
            if not isinstance(qr, LoginQR):
                raise QrUnavailable("qr_invalid")
            age = self.clock() - qr.generated_at
            if age < -5 or age > 90:
                raise QrUnavailable("qr_stale")
            return qr
        except QrUnavailable:
            raise
        except TimeoutError:
            raise QrUnavailable("qr_timeout") from None
        except Exception:
            raise QrUnavailable("qr_unavailable") from None

    def _qr_failed(self, row, reason):
        now = self.clock()
        with self.db.transaction() as conn:
            current = conn.execute("SELECT status,qr_failures FROM qq_mail_outbox WHERE id=?", (row["id"],)).fetchone()
            if current is None or current["status"] != "pending":
                status, reason = "cancelled", "incident_recovered"
            else:
                failures = current["qr_failures"] + (reason != "already_online")
                if reason == "already_online":
                    status, next_attempt = "cancelled", 0
                else:
                    status = "failed" if failures >= 3 else "pending"
                    next_attempt = now + (15 if failures == 1 else 30)
                conn.execute("UPDATE qq_mail_outbox SET status=?,qr_failures=?,next_attempt=?,last_error=?,updated_at=? WHERE id=?",
                             (status, failures, next_attempt, reason, now, row["id"]))
        return self._record("qr_retrying" if status == "pending" else status, reason)

    async def tick(self):
        async with self._lock:
            config, status, error = self._configuration()
            if config is None:
                return self._record(status, error)
            now = self.clock()
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE qq_mail_outbox AS recovery SET status='cancelled',last_error='recovery_without_prior_alert',updated_at=? "
                    "WHERE recovery.kind='recovered' AND recovery.status='pending' AND NOT EXISTS "
                    "(SELECT 1 FROM qq_mail_outbox AS prior WHERE prior.incident_id=recovery.incident_id "
                    "AND prior.kind IN ('offline','reauth_required') AND prior.status IN ('sent','uncertain','sending'))",
                    (now,),
                )
                row = conn.execute(
                    "SELECT * FROM qq_mail_outbox AS ready WHERE ready.status='pending' AND ready.next_attempt<=? "
                    "AND (ready.kind!='recovered' OR EXISTS (SELECT 1 FROM qq_mail_outbox AS prior "
                    "WHERE prior.incident_id=ready.incident_id AND prior.kind IN ('offline','reauth_required') "
                    "AND prior.status IN ('sent','uncertain'))) ORDER BY ready.created_at,ready.id LIMIT 1", (now,),
                ).fetchone()
            if row is None:
                return self._record("idle")
            login_qr = None
            if row["kind"] == "reauth_required" and self.qr_provider is not None:
                try:
                    login_qr = await self._fresh_qr()
                except QrUnavailable as exc:
                    return self._qr_failed(row, exc.reason)
            # Recovery may have arrived while fetching a QR; never send a stale
            # login prompt after the pending notification has been cancelled.
            with self.db.transaction() as conn:
                changed = conn.execute("UPDATE qq_mail_outbox SET status='sending',attempts=attempts+1,updated_at=? "
                                       "WHERE id=? AND status='pending'", (now, row["id"])).rowcount
            if not changed:
                return self._record("cancelled", "incident_recovered")
            status, error, next_attempt = "sent", None, 0
            try:
                options = {"login_qr": login_qr} if login_qr is not None else {}
                result = await asyncio.to_thread(self.sender, config, row["subject"], row["body"], row["message_id"], **options)
                if inspect.isawaitable(result):
                    await result
            except MailKnownFailure as exc:
                attempts = row["attempts"] + 1
                status = "failed" if attempts >= 3 else "pending"
                next_attempt = now + (60 if attempts == 1 else 300)
                error = str(exc) if str(exc) in {
                    "smtp_sender_rejected", "smtp_recipient_rejected", "smtp_data_rejected", "smtp_submission_rejected",
                } else type(exc).__name__
            except Exception as exc:
                status, error = "uncertain", type(exc).__name__
            with self.db.transaction() as conn:
                if status == "pending" and row["kind"] in {"offline", "reauth_required"}:
                    recovered = conn.execute("SELECT 1 FROM qq_mail_outbox WHERE incident_id=? AND kind='recovered'",
                                             (row["incident_id"],)).fetchone()
                    if recovered:
                        status, error = "cancelled", "incident_recovered"
                conn.execute("UPDATE qq_mail_outbox SET status=?,last_error=?,next_attempt=?,updated_at=? WHERE id=?",
                             (status, error, next_attempt, self.clock(), row["id"]))
            return self._record("retrying" if status == "pending" else status, error)
