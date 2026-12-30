"""A single rendered ChatGPT tab, with manual sign-in and durable send receipts.

This module never reads cookies or calls ChatGPT's private network endpoints.
The browser profile is deliberately isolated from any other browser installation.
"""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

SCHEMA = """
CREATE TABLE IF NOT EXISTS webchat_requests (
    request_id TEXT PRIMARY KEY,
    owner_id INTEGER NOT NULL,
    text_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    reply TEXT,
    error_code TEXT,
    conversation_url TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
"""

COMPOSERS = ("#prompt-textarea", 'textarea[data-testid="prompt-textarea"]')
SEND_BUTTONS = ('[data-testid="send-button"]', '[data-testid="composer-submit-button"]',
                'button[aria-label="Send prompt"]', 'button[aria-label="发送提示"]',
                'button[aria-label="Send message"]', 'button[aria-label="发送消息"]')
STOP_BUTTONS = ('[data-testid="stop-button"]', '[data-testid="stop-generation-button"]',
                'button[aria-label="Stop streaming"]', 'button[aria-label="停止生成"]',
                'button[aria-label="Stop generating"]')
PROFILE_BUTTONS = ('[data-testid="accounts-profile-button"]', '[data-testid="user-menu-button"]',
                   'button[aria-label="Open profile menu"]', 'button[aria-label="打开个人资料菜单"]')
LOGIN_BUTTONS = ('[data-testid="login-button"]', '[data-testid="login-button-desktop"]',
                 'button:has-text("Log in")', 'button:has-text("登录")')


def validate_conversation_url(url: str) -> str:
    if not isinstance(url, str) or len(url) > 250:
        raise ValueError("invalid_conversation_url")
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc.lower() != "chatgpt.com"
            or parsed.query or parsed.fragment
            or not re.fullmatch(r"/c/[A-Za-z0-9_-]{8,128}/?", parsed.path)):
        raise ValueError("invalid_conversation_url")
    return "https://chatgpt.com" + parsed.path.rstrip("/")


class BrowserBridge:
    def __init__(self, settings, db):
        self.settings, self.db = settings, db
        db.execute_script(SCHEMA)
        self._lock = asyncio.Lock()
        self._playwright = None
        self.context = None
        self.page = None
        self.started = False
        self._startup_error = None
        self._needs_navigation = True
        self._managed_url = None
        self._profile_lock = None
        self._base_url = settings.chatgpt_web_base_url.rstrip("/")
        parsed = urlsplit(self._base_url)
        self._local_test = parsed.hostname in {"127.0.0.1", "localhost", "::1"}
        if ((self._base_url != "https://chatgpt.com" and not self._local_test)
                or parsed.scheme not in {"http", "https"} or parsed.username or parsed.password
                or parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
            self._startup_error = "invalid_base_url"

    def _binding(self):
        return self.db.get_state("chatgpt_web", "conversation_url", "") or ""

    def _response(self, status, **fields):
        return {"status": status, "conversation_url": self._binding() or None, **fields}

    def _canonical_current(self):
        if not self.page:
            return None
        current = self.page.url
        if self._local_test and current.startswith(self._base_url + "/"):
            current = "https://chatgpt.com" + current[len(self._base_url):]
        parsed = urlsplit(current)
        if parsed.scheme == "https" and parsed.netloc.lower() == "chatgpt.com":
            if parsed.path in {"", "/"}:
                if parse_qs(parsed.query).get("temporary-chat", ["false"])[0].lower() == "true":
                    return None
                return "https://chatgpt.com/"
            try:
                return validate_conversation_url(current)
            except ValueError:
                pass
        return None

    async def _visit(self, url):
        navigation_url = url
        if self._local_test:
            navigation_url = self._base_url + urlsplit(url).path
        await self.page.goto(navigation_url, wait_until="domcontentloaded", timeout=45000)
        self._managed_url = self._canonical_current()

    def _claim_profile(self, profile):
        """Only the configured, dedicated profile is ever touched here."""
        if profile.is_symlink():
            raise ValueError("profile_path_unsafe")
        profile.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(profile.parent / f".{profile.name}.bridge.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            os.close(descriptor)
            raise
        self._profile_lock = descriptor
        profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        profile.chmod(0o700)
        # The lock is held for the whole browser lifetime. Chromium's own
        # singleton links can refer to an old container hostname after a crash.
        for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            entry = profile / name
            if entry.is_symlink():
                entry.unlink()

    def _release_profile(self):
        if self._profile_lock is not None:
            fcntl.flock(self._profile_lock, fcntl.LOCK_UN)
            os.close(self._profile_lock)
            self._profile_lock = None

    async def start(self):
        if self.started:
            return
        if self._startup_error:
            return
        try:
            profile = Path(self.settings.chatgpt_web_profile_dir)
            self._claim_profile(profile)
            with self.db.transaction() as conn:
                conn.execute("UPDATE webchat_requests SET status='uncertain',error_code='interrupted',updated_at=? "
                             "WHERE status IN ('submitted','streaming')", (time.time(),))
            from playwright.async_api import async_playwright
            self._playwright = await async_playwright().start()
            self.context = await self._playwright.chromium.launch_persistent_context(
                str(profile), headless=self.settings.chatgpt_web_headless,
                viewport={"width": 1366, "height": 900}, accept_downloads=False,
            )
            self.context.on("close", lambda: setattr(self, "started", False))
            pages = self.context.pages
            self.page = pages[0] if pages else await self.context.new_page()
            # Never reuse a restored arbitrary conversation when no binding exists.
            for other in pages[1:]:
                await other.close()
            self.started = True
            try:
                await self._visit("https://chatgpt.com/")
            except Exception:
                # The visible tab is retained for the owner to finish sign-in or
                # handle a normal browser/network interstitial manually.
                self._managed_url = self._canonical_current()
            self._needs_navigation = True
        except BlockingIOError:
            self._startup_error = "profile_in_use"
            await self.close()
        except Exception:
            self._startup_error = "browser_start_failed"
            await self.close()

    async def close(self):
        self.started = False
        if self.context:
            try:
                await self.context.close()
            except Exception:
                pass
        if self._playwright:
            try:
                await self._playwright.stop()
            except Exception:
                pass
        self.context = self.page = self._playwright = None
        self._release_profile()

    async def _visible(self, selectors):
        for selector in selectors:
            items = self.page.locator(selector)
            for index in range(await items.count()):
                item = items.nth(index)
                if await item.is_visible():
                    return item
        return None

    async def _page_state(self):
        if not self.started or not self.page or self.page.is_closed():
            self.started = False
            return self._response("unavailable", error_code=self._startup_error or "browser_not_running")
        title = (await self.page.title()).lower()
        challenge = await self._visible((
            '#challenge-running', '#challenge-stage',
            'iframe[src*="challenges.cloudflare.com"]', 'iframe[src*="captcha"]',
        ))
        if challenge or any(term in title for term in ("just a moment", "verify you are human", "attention required")):
            return self._response("verification_required", error_code="manual_verification")
        current = self._canonical_current()
        if current is None:
            host = urlsplit(self.page.url).hostname or ""
            if host == "accounts.google.com":
                rejected = self.page.get_by_text("This browser or app may not be secure", exact=False).first
                if await rejected.is_visible():
                    return self._response("verification_required", error_code="external_auth_blocked")
                return self._response("login_required", error_code="manual_sign_in")
            if host in {"auth.openai.com", "auth0.openai.com", "chatgpt.com"}:
                return self._response("login_required", error_code="manual_sign_in")
            return self._response("unavailable", error_code="unexpected_page")
        login = await self._visible(LOGIN_BUTTONS)
        profile = await self._visible(PROFILE_BUTTONS)
        # A home-page composer also exists for signed-out visitors: do not use it.
        if login or (not profile and current == "https://chatgpt.com/"):
            return self._response("login_required", error_code="manual_sign_in")
        if await self._visible(STOP_BUTTONS):
            return self._response("busy", error_code="generation_in_progress")
        if await self._visible(COMPOSERS):
            return self._response("ready")
        return self._response("unavailable", error_code="composer_unavailable")

    async def status(self):
        if self._lock.locked():
            return self._response("busy", error_code="request_in_progress")
        try:
            return await self._page_state()
        except Exception:
            return self._response("unavailable", error_code="browser_unavailable")

    async def bind(self, url):
        try:
            url = validate_conversation_url(url)
        except ValueError:
            return self._response("error", error_code="invalid_conversation_url")
        if self._lock.locked():
            return self._response("busy", error_code="request_in_progress")
        async with self._lock:
            self.db.set_state("chatgpt_web", "conversation_url", url)
            self._needs_navigation = True
            try:
                state = await self._page_state()
                if state["status"] == "ready":
                    await self._visit(url)
                    self._needs_navigation = self._canonical_current() != url
                return self._response("bound", browser_status=state["status"])
            except Exception:
                return self._response("bound", browser_status="unavailable")

    async def new(self):
        if self._lock.locked():
            return self._response("busy", error_code="request_in_progress")
        async with self._lock:
            self.db.set_state("chatgpt_web", "conversation_url", "")
            self._needs_navigation = True
            try:
                state = await self._page_state()
                if state["status"] == "ready":
                    await self._visit("https://chatgpt.com/")
                    self._needs_navigation = self._canonical_current() != "https://chatgpt.com/"
                return self._response("new", browser_status=state["status"])
            except Exception:
                return self._response("new", browser_status="unavailable")

    def _receipt(self, request_id):
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM webchat_requests WHERE request_id=? AND owner_id=?",
                               (request_id, self.settings.owner_qq)).fetchone()
        return dict(row) if row else None

    def _receipt_result(self, row):
        status = "uncertain" if row["status"] in {"submitted", "streaming"} else row["status"]
        result = {"status": status, "request_id": row["request_id"],
                  "conversation_url": row["conversation_url"] or self._binding() or None}
        if row["error_code"]:
            result["error_code"] = row["error_code"]
        if status == "completed":
            result["reply"] = row["reply"]
        return result

    async def result(self, request_id):
        row = self._receipt(request_id)
        if not row:
            return self._response("error", error_code="request_not_found", request_id=request_id)
        return self._receipt_result(row)

    def _update_receipt(self, request_id, status, *, reply=None, error_code=None):
        with self.db.transaction() as conn:
            conn.execute("UPDATE webchat_requests SET status=?,reply=?,error_code=?,conversation_url=?,updated_at=? "
                         "WHERE request_id=? AND owner_id=?",
                         (status, reply, error_code, self._binding() or None, time.time(),
                          request_id, self.settings.owner_qq))

    def _complete(self, request_id, answer, url):
        # Bind a new thread and its confirmed answer together. A candidate URL
        # observed during a navigation must never select the next destination.
        with self.db.transaction() as conn:
            updated = conn.execute(
                "UPDATE webchat_requests SET status='completed',reply=?,error_code=NULL,"
                "conversation_url=?,updated_at=? WHERE request_id=? AND owner_id=? AND status='streaming'",
                (answer, url, time.time(), request_id, self.settings.owner_qq),
            )
            if updated.rowcount:
                conn.execute(
                    "INSERT INTO state(namespace,key,value) VALUES('chatgpt_web','conversation_url',?) "
                    "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value", (json.dumps(url),)
                )
        if updated.rowcount:
            self._managed_url = url

    async def _message_signature(self, role):
        messages = self.page.locator(f'[data-message-author-role="{role}"]')
        count = await messages.count()
        if not count:
            return 0, None, ""
        last = messages.last
        identifier = await last.get_attribute("data-message-id")
        return count, identifier, (await last.inner_text()).strip()

    async def _reply_text(self):
        message = self.page.locator('[data-message-author-role="assistant"]').last
        markdown = message.locator(".markdown")
        if await markdown.count():
            parts = [(await markdown.nth(i).inner_text()).strip() for i in range(await markdown.count())]
            return "\n".join(parts).strip()
        return (await message.inner_text()).strip()

    async def _mark_document(self):
        marker = secrets.token_urlsafe(24)
        await self.page.evaluate("""marker => {
          window.__kurisuQQBridgeDocument = {id: marker, manualNavigation: false};
          document.addEventListener('pointerdown', event => {
            if (!event.isTrusted) return;
            const link = event.target.closest && event.target.closest('a[href]');
            if (link) {
              const url = new URL(link.href, location.href);
              if (url.origin === location.origin && (url.pathname.startsWith('/c/') || url.pathname === '/')) {
                const state = window.__kurisuQQBridgeDocument;
                if (state && state.id === marker) state.manualNavigation = true;
              }
            }
          }, {capture: true});
        }""", marker)
        return marker

    async def _same_document(self, marker):
        if not marker:
            return False
        return bool(await self.page.evaluate("""marker => {
          const state = window.__kurisuQQBridgeDocument;
          return !!state && state.id === marker && !state.manualNavigation;
        }""", marker))

    async def _prepare_selected_page(self):
        state = await self._page_state()
        if state["status"] != "ready":
            return state
        current = self._canonical_current()
        if not self._needs_navigation and current != self._managed_url:
            return self._response("error", error_code="conversation_changed")
        desired = self._binding() or "https://chatgpt.com/"
        if self._needs_navigation:
            await self._visit(desired)
            self._needs_navigation = False
            # Wait for normal page hydration without interacting with auth gates.
            for _ in range(40):
                state = await self._page_state()
                if state["status"] != "unavailable":
                    break
                await asyncio.sleep(0.25)
        if self._canonical_current() != desired:
            return self._response("error", error_code="conversation_changed")
        return state

    async def send(self, text, request_id):
        if (not isinstance(text, str) or not text.strip() or len(text) > 6000
                or not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9:_-]{1,160}", request_id)):
            return self._response("error", error_code="invalid_request")
        digest = hashlib.sha256(text.encode()).hexdigest()
        async with self._lock:
            row = self._receipt(request_id)
            if row:
                if row["text_hash"] != digest:
                    return self._response("error", error_code="request_id_conflict", request_id=request_id)
                return self._receipt_result(row)
            submitted = False
            try:
                state = await self._prepare_selected_page()
                if state["status"] != "ready":
                    return {**state, "request_id": request_id}
                composer = await self._visible(COMPOSERS)
                if not composer:
                    return self._response("unavailable", error_code="composer_unavailable", request_id=request_id)
                document_marker = await self._mark_document()
                composer = await composer.element_handle()
                if composer is None:
                    return self._response("unavailable", error_code="composer_unavailable", request_id=request_id)
                before_user = await self._message_signature("user")
                before_assistant = await self._message_signature("assistant")
                await composer.fill(text)
                if self._canonical_current() != self._managed_url or not await self._same_document(document_marker):
                    return self._response("error", error_code="conversation_changed", request_id=request_id)
                button = await self._visible(SEND_BUTTONS)
                button = await button.element_handle() if button else None
                now = time.time()
                # Reserve before interacting with Send. A crash at this point is
                # deliberately uncertain rather than a reason to resend text.
                with self.db.transaction() as conn:
                    conn.execute("INSERT INTO webchat_requests VALUES(?,?,?,?,?,?,?,?,?)",
                                 (request_id, self.settings.owner_qq, digest, "submitted", None, None,
                                  self._binding() or None, now, now))
                submitted = True
                if button:
                    await button.click(timeout=5000)
                else:
                    await composer.press("Enter", timeout=5000)
                return await self._wait_for_reply(request_id, text, before_user, before_assistant, document_marker)
            except asyncio.CancelledError:
                if submitted:
                    self._update_receipt(request_id, "uncertain", error_code="interrupted")
                raise
            except Exception:
                if submitted:
                    self._update_receipt(request_id, "uncertain", error_code="browser_interrupted")
                    return await self.result(request_id)
                return self._response("unavailable", error_code="browser_unavailable", request_id=request_id)

    async def _wait_for_reply(self, request_id, text, before_user, before_assistant, document_marker=None):
        deadline = time.monotonic() + self.settings.chatgpt_web_timeout_seconds
        acknowledged = False
        last_text = ""
        stable_since = None
        initial_url = self._managed_url
        initial_binding = self._binding()
        candidate_url = initial_binding or None
        user_node = None
        normalized = " ".join(text.split())
        while time.monotonic() < deadline:
            if not await self._same_document(document_marker):
                self._update_receipt(request_id, "uncertain", error_code="conversation_changed")
                return await self.result(request_id)
            state = await self._page_state()
            if not await self._same_document(document_marker):
                self._update_receipt(request_id, "uncertain", error_code="conversation_changed")
                return await self.result(request_id)
            if state["status"] in {"login_required", "verification_required", "unavailable"}:
                self._update_receipt(request_id, "uncertain", error_code=state.get("error_code", "manual_intervention"))
                return await self.result(request_id)
            current = self._canonical_current()
            if initial_binding:
                changed = current != initial_binding
            else:
                changed = current is None or (current != initial_url and not current.startswith("https://chatgpt.com/c/"))
                if current and current.startswith("https://chatgpt.com/c/"):
                    if candidate_url and current != candidate_url:
                        changed = True
                    candidate_url = current
            if changed:
                self._update_receipt(request_id, "uncertain", error_code="conversation_changed")
                return await self.result(request_id)
            user = await self._message_signature("user")
            user_new = user[0] > before_user[0] or bool(user[1] and user[1] != before_user[1])
            if user_new and " ".join(user[2].split()) == normalized:
                if not acknowledged:
                    user_node = await self.page.locator('[data-message-author-role="user"]').last.element_handle()
                    if user_node is None:
                        self._update_receipt(request_id, "uncertain", error_code="user_ack_missing")
                        return await self.result(request_id)
                    self._update_receipt(request_id, "streaming")
                acknowledged = True
            if acknowledged and not await user_node.evaluate("node => node.isConnected"):
                self._update_receipt(request_id, "uncertain", error_code="conversation_changed")
                return await self.result(request_id)
            assistant = await self._message_signature("assistant")
            assistant_new = assistant[0] > before_assistant[0] or bool(assistant[1] and assistant[1] != before_assistant[1])
            if acknowledged and assistant_new:
                answer = await self._reply_text()
                stopped = await self._visible(STOP_BUTTONS) is None
                if answer and stopped and answer == last_text:
                    if stable_since is not None and time.monotonic() - stable_since >= 1.5:
                        # A new conversation must acquire a durable URL before
                        # it can become the selected thread for the next turn.
                        if not candidate_url:
                            self._update_receipt(request_id, "uncertain", error_code="conversation_url_missing")
                            return await self.result(request_id)
                        if (not await self._same_document(document_marker)
                                or not await user_node.evaluate("node => node.isConnected")
                                or self._canonical_current() != candidate_url):
                            self._update_receipt(request_id, "uncertain", error_code="conversation_changed")
                            return await self.result(request_id)
                        self._complete(request_id, answer, candidate_url)
                        return await self.result(request_id)
                else:
                    stable_since = time.monotonic() if answer and stopped else None
                last_text = answer
            await asyncio.sleep(0.25)
        self._update_receipt(request_id, "uncertain", error_code="reply_timeout")
        return await self.result(request_id)
