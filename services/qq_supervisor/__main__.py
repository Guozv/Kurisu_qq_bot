"""Run outside Docker under user systemd, with narrowly scoped recovery."""
import argparse
import asyncio
import fcntl
import json
import logging
import os
import signal
import sys
import time
import uuid
from pathlib import Path

from packages.core.config import Settings
from packages.core.db import Database

from .controller import RecoveryController
from .models import SupervisorPolicy

ROOT = Path(__file__).resolve().parents[2]

MAIL_TEMPLATE = """# QQ mailbox SMTP authorization code; never use the QQ account password.
# Leave addresses blank to use BOT_QQ and OWNER_QQ from .env.
SMTP_HOST=smtp.qq.com
SMTP_PORT=465
SMTP_USER=
SMTP_AUTH_CODE=
MAIL_FROM=
MAIL_TO=
"""


def prepare_mail(root):
    directory = root / "secrets"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / "qq-alert-mail.env"
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        print("Mail configuration already exists; contents were preserved.")
        return
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(MAIL_TEMPLATE)
    print("Mail configuration template prepared. SMTP_AUTH_CODE is still required.")


def observation_report(db, *, hours=48, now=None, interval=15):
    now = time.time() if now is None else now
    start = now - hours * 3600
    conn = db.connect()
    try:
        rows = conn.execute("SELECT at,kind FROM qq_observations WHERE at >= ? AND at <= ? ORDER BY at",
                            (start, now)).fetchall()
        incidents = conn.execute(
            "SELECT status,reason,started_at,closed_at FROM qq_incidents "
            "WHERE started_at>=? OR closed_at>=? OR closed_at IS NULL ORDER BY started_at", (start, start),
        ).fetchall()
    finally:
        conn.close()
    observed = online = 0.0
    for index, row in enumerate(rows):
        end = rows[index + 1]["at"] if index + 1 < len(rows) else now
        # Unobserved gaps are unknown, never retroactively claimed as uptime.
        duration = max(0, min(end - row["at"], interval * 2))
        observed += duration
        if row["kind"] == "online":
            online += duration
    return {
        "window_hours": hours, "samples": len(rows), "observed_seconds": round(observed),
        "online_seconds": round(online), "unknown_seconds": round(max(0, hours * 3600 - observed)),
        "online_fraction_of_observed": round(online / observed, 5) if observed else None,
        "observation_window_covered": observed >= hours * 3600 * 0.99,
        "incidents": [dict(row) for row in incidents],
        "supervisor": db.get_state("qq_supervisor", "status", {}),
    }


def acquire_lock(root):
    data = root / "data"
    data.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(data / "qq-supervisor.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    stream = os.fdopen(descriptor, "w")
    try:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        stream.close()
        raise RuntimeError("QQ supervisor is already running") from None
    return stream


async def run(root, *, once=False, observe_only=False):
    # Construct the mail dispatcher only after obtaining process ownership.
    lock = acquire_lock(root)
    from .mail import MailDispatcher
    from .login_qr import LoginQRProvider
    from .probes import HostProbe

    settings = Settings()
    db = Database(settings.database_path)
    adapter = HostProbe(root, db, settings)
    native_login = settings.qq_protocol_backend == "napcat"
    mail = MailDispatcher(db, root / "secrets" / "qq-alert-mail.env",
                          bot_qq=settings.bot_qq, owner_qq=settings.owner_qq,
                          qr_provider=LoginQRProvider(root, db, settings) if native_login else None)
    if not native_login:
        with db.transaction() as conn:
            conn.execute("UPDATE qq_mail_outbox SET status='cancelled',last_error='backend_changed',updated_at=? "
                         "WHERE kind='reauth_required' AND status='pending'", (time.time(),))
            # Keep existing NapCat QR requests for rollback. NeroNet does not dispatch them.
    controller = RecoveryController(db, adapter, mail, recovery_enabled=not (observe_only or once),
                                    native_login=native_login)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_stop():
        controller.recovery_enabled = False
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, request_stop)

    async def wait_or_stop(seconds):
        try:
            await asyncio.wait_for(stop.wait(), timeout=seconds)
        except TimeoutError:
            pass

    async def mail_loop():
        while not stop.is_set():
            try:
                request = db.get_state("qq_supervisor", "mail_test_request", {})
                if request.get("id") and request["id"] != db.get_state("qq_supervisor", "last_mail_test_id"):
                    mail.enqueue(request["id"], "test", "Kurisu QQ Bot 独立邮件告警测试。此邮件不依赖 QQ 登录状态。")
                    db.set_state("qq_supervisor", "last_mail_test_id", request["id"])
                qr_request = db.get_state("qq_supervisor", "qr_mail_request", {})
                if (native_login and qr_request.get("id")
                        and qr_request["id"] != db.get_state("qq_supervisor", "last_qr_mail_request_id")):
                    mail.enqueue(qr_request["id"], "reauth_required", "请用机器人 QQ 扫描邮件中的登录二维码并在手机确认。")
                    db.set_state("qq_supervisor", "last_qr_mail_request_id", qr_request["id"])
                result = await mail.tick()
                db.set_state("qq_supervisor", "mail", {"at": time.time(), **mail.status(), "last_tick": result})
            except Exception as exc:
                logging.getLogger(__name__).warning("Mail worker error: %s", type(exc).__name__)
            await wait_or_stop(5)

    task = None if once or observe_only else asyncio.create_task(mail_loop())
    try:
        while not stop.is_set():
            begin = loop.time()
            try:
                status = await controller.tick()
                if once:
                    print(json.dumps(status, ensure_ascii=False))
            except Exception as exc:
                logging.getLogger(__name__).warning("Supervisor tick error: %s", type(exc).__name__)
                db.set_state("health", "qq_supervisor", {"at": time.time(), "status": "error",
                                                         "error": type(exc).__name__})
                if once:
                    raise
            if once:
                break
            await wait_or_stop(max(0.2, SupervisorPolicy().interval - (loop.time() - begin)))
    finally:
        controller.recovery_enabled = False
        stop.set()
        await controller.close()
        if task:
            await asyncio.gather(task, return_exceptions=True)
        lock.close()


def main():
    parser = argparse.ArgumentParser(description="QQ connection supervisor (host only)")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--prepare-mail", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--observe-only", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--mail-test", action="store_true")
    parser.add_argument("--login-qr-mail", action="store_true", help="Queue a fresh login QR email when QQ needs authorization")
    args = parser.parse_args()
    root = args.root.resolve()
    os.chdir(root)
    os.umask(0o077)
    if args.prepare_mail:
        prepare_mail(root)
        return
    if args.status or args.report or args.mail_test or args.login_qr_mail:
        db = Database(Settings().database_path)
        if args.login_qr_mail:
            if Settings().qq_protocol_backend == "neronet":
                raise SystemExit("NeroNet mode does not use NapCat QR emails. Please sign in in the QQ client.")
            db.set_state("qq_supervisor", "qr_mail_request", {"id": "qr-" + uuid.uuid4().hex, "at": time.time()})
            print("Login QR email queued; it will be cancelled if QQ is already online.")
        elif args.mail_test:
            db.set_state("qq_supervisor", "mail_test_request", {"id": "test-" + uuid.uuid4().hex, "at": time.time()})
            print("Mail test queued; inspect qq-status for the actual result.")
        elif args.report:
            # The controller creates the report tables on first startup.
            print(json.dumps(observation_report(db), ensure_ascii=False, indent=2))
        else:
            print(json.dumps(db.get_state("qq_supervisor", "status", {}), ensure_ascii=False, indent=2))
        return
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        asyncio.run(run(root, once=args.once, observe_only=args.observe_only))
    except RuntimeError as exc:
        # Runtime errors from local ownership checks contain no private input.
        print(type(exc).__name__, file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
