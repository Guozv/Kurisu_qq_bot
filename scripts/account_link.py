"""Fixed SSH entry point. Open only the requested service and a short-lived loopback callback."""

from __future__ import annotations

import asyncio
import base64
from contextlib import contextmanager
import fcntl
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import os
from pathlib import Path
import secrets
import select
import subprocess
import sys
import tempfile
from urllib.parse import parse_qs, urlsplit

if __name__ == "__main__" and not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from packages.core.account_links import Grants, Invalid, PORTS

LIMIT = 256 * 1024
CONTAINER = [
    "docker",
    "exec",
    "-i",
    "myllm-qqbot-qqbot-1",
    "python",
    "-B",
    "-m",
    "scripts.account_link",
    "inside",
]


def inside(action):
    """Keep login and refresh in the same network namespace as dedicated GPT traffic."""
    from packages.core import ai_egress
    from packages.core.chatgpt_login import ChatGPTLogin, DEFAULT_DIR
    from packages.core.config import Settings
    from packages.core.db import Database

    ai_egress.configure(Database(Settings().database_path), DEFAULT_DIR)
    login = ChatGPTLogin(DEFAULT_DIR)
    if action == "disconnect":
        print("disconnected" if login.logout() else "local_only", flush=True)
        return

    def verified(account):
        access = account.access()
        status = account.status()
        if not (
            status["connected"]
            and status["plan"]
            and status["model"] == access.model
            and access.model in status["models"]
        ):
            raise Invalid

    if action == "login":
        import signal
        import threading
        import time

        def binding():
            existing = login._read()
            # Keep the dynamic registration and identity pin. Never copy live
            # tokens to the staging directory or hold the lock across a login.
            fields = ("host", "client_id", "subject", "revision")
            return {k: existing[k] for k in fields if k in existing}, existing.get("model")

        with login._guard():
            initial, previous = binding()
            old_status = login.status()
            needs_consent = old_status["connected"] and not old_status["plan"]

        def interrupted(signum, frame):
            raise SystemExit(128 + signum)

        handlers = {}
        try:
            if threading.current_thread() is threading.main_thread():
                for signum in (signal.SIGHUP, signal.SIGTERM):
                    handlers[signum] = signal.signal(signum, interrupted)
            # A failed grant or unavailable catalog must leave the working
            # account untouched. TemporaryDirectory also cleans up on EOF.
            with tempfile.TemporaryDirectory(prefix="kurisu-account-", dir="/tmp") as folder:
                candidate = ChatGPTLogin(Path(folder))
                with candidate._guard():
                    candidate._save(initial)
                attempt, url = candidate.begin(PORTS["chatgpt"])
                if needs_consent and initial.get("client_id"):
                    url += "&prompt=consent"
                print(url, flush=True)
                params = json.loads(sys.stdin.readline(16384))
                candidate.finish(attempt, params)
                status = candidate.status()
                if previous and previous in status["models"] and previous != status["model"]:
                    candidate.select(previous)
                verified(candidate)
                with login._guard():
                    if time.monotonic() > attempt.until or binding() != (initial, previous):
                        raise Invalid
                    login._save(candidate._read())
        finally:
            for signum, handler in handlers.items():
                signal.signal(signum, handler)
    elif action == "check":
        verified(login)
    else:
        raise Invalid
    print("success", flush=True)


def _line(proc, seconds):
    if not select.select([proc.stdout], [], [], seconds)[0]:
        raise Invalid
    return proc.stdout.readline(16384).decode("ascii").strip()


@contextmanager
def chatgpt():
    with subprocess.Popen(
        [*CONTAINER, "login"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as proc:
        try:
            url = _line(proc, 20)
            if not url.startswith("https://auth.openai.com/api/accounts/authorize?"):
                raise Invalid

            def finish(params):
                proc.stdin.write(json.dumps(params).encode() + b"\n")
                proc.stdin.flush()
                if _line(proc, 90) != "success" or proc.wait(5) != 0:
                    raise Invalid

            yield url, finish
        finally:
            if proc.poll() is None:
                proc.stdin.close()
                try:
                    proc.wait(3)
                except subprocess.TimeoutExpired:
                    proc.kill()


def _check(provider, path):
    if provider == "gmail":
        from services.gmail_notifier.client import GmailClient

        if not asyncio.run(GmailClient(path).profile()).get("emailAddress"):
            raise Invalid
    else:
        from packages.core.config import Settings
        from services.pixiv_downloader.client import PixivAPI

        cfg = Settings(_env_file=None, pixiv_cookie_file=path)
        asyncio.run(PixivAPI(cfg).ensure_login())


def _lockfile(provider):
    return ".gmail-auth.lock" if provider == "gmail" else ".kurisu-pixiv.lock"


def _replace(store, provider, payload, revision):
    """Verify the candidate independently, replace the old login only on success."""
    dest = store.file(provider)
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        candidate = Path(tmp) / "candidate"
        with candidate.open("xb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(payload)
        _check(provider, candidate)
        with (dest.parent / _lockfile(provider)).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if store.generation(provider) != revision:
                raise Invalid
            os.replace(candidate, dest)


@contextmanager
def gmail(store, revision):
    from google_auth_oauthlib.flow import InstalledAppFlow
    from services.gmail_notifier.auth import SCOPES

    p = store.file("gmail").with_name("gmail-client.json")
    config = json.loads(p.read_bytes())
    if "installed" not in config:
        raise Invalid
    flow = InstalledAppFlow.from_client_config(config, scopes=SCOPES, autogenerate_code_verifier=True)
    flow.redirect_uri = f"http://localhost:{PORTS['gmail']}/"
    url, state = flow.authorization_url(access_type="offline", prompt="consent")
    if not url.startswith("https://accounts.google.com/"):
        raise Invalid

    def finish(params):
        if not secrets.compare_digest(state, params.get("state", "")):
            raise Invalid
        flow.fetch_token(code=params["code"])
        cred = flow.credentials
        if not cred.refresh_token or set(cred.granted_scopes or cred.scopes or []) != set(SCOPES):
            raise Invalid
        _replace(store, "gmail", cred.to_json().encode(), revision)

    yield url, finish


def local_action(store, provider, action, revision):
    if action not in ("check", "disconnect") or store.generation(provider) != revision:
        raise Invalid
    if provider == "chatgpt":
        result = subprocess.run(
            [*CONTAINER, action],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=55,
            check=True,
        )
        outcome = result.stdout.decode().strip()
        if outcome not in ("success", "local_only", "disconnected"):
            raise Invalid
        return outcome
    path = store.file(provider)
    if action == "check":
        _check(provider, path)
        return "success"
    with (path.parent / _lockfile(provider)).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if store.generation(provider) != revision:
            raise Invalid
        path.unlink(missing_ok=True)
    return "local_only"


def _callback(host, start, callback, url, finish):
    expected = parse_qs(urlsplit(url).query).get("state")

    class Handler(BaseHTTPRequestHandler):
        timeout = 8
        def log_message(self, *args):
            pass

        def answer(self, status, body="", location=None):
            self.send_response(status)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Referrer-Policy", "no-referrer")
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self):
            req = urlsplit(self.path)
            if req.scheme or req.netloc or self.headers.get("Host") != host:
                return self.answer(403)
            if self.path == start and not self.server.opened:
                self.server.opened = True
                return self.answer(303, location=url)
            if not self.server.opened or req.path != callback or len(req.query) > 12000:
                return self.answer(404)
            try:
                values = parse_qs(req.query, max_num_fields=20, keep_blank_values=True)
                if not expected or values.get("state") != expected:
                    return self.answer(400, "授权请求不匹配。")
                if "error" in values:
                    self.server.result = "cancelled"
                    return self.answer(400, "已取消。可以关闭页面。")
                if (
                    not values.get("code")
                    or not values.get("state")
                    or any(len(v) != 1 for v in values.values())
                ):
                    return self.answer(400, "授权未完成，请返回 Kurisu 重新连接。")
                finish({k: v[0] for k, v in values.items()})
            except Exception:
                self.server.result = "failed"
                return self.answer(400, "授权已失效、被取消或未通过验证。请返回 Kurisu 重试。")
            self.server.result = "success"
            self.answer(200, "登录成功，授权已验证。可以关闭此页并返回 Kurisu。")

    return Handler


def authorize(store, key, provider):
    store.transition(key, provider, ["waiting"], "opening")
    revision = store.generation(provider)
    try:

        def commit():
            store.transition(key, provider, ["browser"], "checking")

        if provider == "pixiv":
            store.transition(key, provider, ["opening"], "browser")
            print("PIXIV", flush=True)
            if not select.select([sys.stdin], [], [], 590)[0]:
                raise Invalid
            raw = base64.b64decode(sys.stdin.buffer.readline(2 * LIMIT).strip(), validate=True)
            from scripts.local_login import service_file

            payload = service_file(raw)
            commit()
            _replace(store, provider, payload, revision)
        else:
            port = PORTS[provider]
            name = "localhost" if provider == "gmail" else "127.0.0.1"
            callback = "/" if provider == "gmail" else "/auth/callback"
            with gmail(store, revision) if provider == "gmail" else chatgpt() as (url, finish):

                def complete(params):
                    commit()
                    finish(params)

                handler = _callback(f"{name}:{port}", f"/start/{key}", callback, url, complete)
                with HTTPServer(("127.0.0.1", port), handler) as httpd:
                    httpd.timeout = 1
                    httpd.result = None
                    httpd.opened = False
                    print("OPEN", flush=True)
                    while not httpd.result and store.waiting(key):
                        httpd.handle_request()
                    if httpd.result == "cancelled":
                        store.transition(key,provider,["browser"],"cancelled")
                    if httpd.result != "success":
                        raise Invalid
        store.transition(key, provider, ["checking"], "success")
    except Exception:
        try:
            store.transition(key, provider, ["opening", "browser", "checking"], "failed")
        except Invalid:
            pass
        raise


def main():
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    if len(sys.argv) == 3 and sys.argv[1] == "inside":
        inside(sys.argv[2])
        return
    if len(sys.argv) != 3 or sys.argv[1] not in ("chatgpt", "gmail", "pixiv"):
        raise Invalid
    authorize(Grants(Path.cwd()), sys.argv[2], sys.argv[1])
    print("DONE", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("FAILED", flush=True)
        raise SystemExit(1) from None
