import asyncio
import hashlib
import time
from contextlib import asynccontextmanager

import httpx
import pytest

from packages.core.config import Settings
from packages.core.db import Database
from services.chatgpt_web.server import create_app

URL = "https://chatgpt.com/c/12345678-abcd-1234-abcd-123456789012"
OWNER = {"owner_id": 123, "scope": "private"}
AUTH = {"Authorization": "Bearer test-bridge-secret"}


class FakeBridge:
    def __init__(self):
        self.started = self.closed = False
        self.calls = []
        self.wait = None
        self.entered = asyncio.Event()
        self.fail = None

    async def start(self):
        if self.fail == "start":
            raise RuntimeError("private-login-token")
        self.started = True

    async def close(self):
        self.closed = True

    async def status(self):
        if self.fail == "status":
            raise RuntimeError("private-login-token")
        self.calls.append(("status",))
        return {"status": "login_required", "conversation_url": URL, "cookies": "private-cookie"}

    async def bind(self, url):
        self.calls.append(("bind", url))
        return {"status": "bound", "conversation_url": url}

    async def new(self):
        self.calls.append(("new",))
        return {"status": "new", "conversation_url": None}

    async def send(self, text, request_id):
        self.calls.append(("send", text, request_id))
        self.entered.set()
        if self.wait is not None:
            await self.wait.wait()
        return {"status": "completed", "reply": "网页回复", "request_id": request_id, "conversation_url": URL}

    async def result(self, request_id):
        self.calls.append(("result", request_id))
        return {"status": "uncertain", "request_id": request_id, "reply": "must-not-return-partial"}


@asynccontextmanager
async def client_for(tmp_path, bridge=None, token="test-bridge-secret", owner=123):
    settings = Settings(_env_file=None, owner_qq=owner, data_dir=tmp_path, chatgpt_web_token=token)
    bridge = bridge or FakeBridge()
    app = create_app(settings, Database(settings.database_path), bridge)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://bridge") as client:
            yield client, bridge


@pytest.mark.parametrize("path,payload", [
    ("/status", OWNER), ("/new", OWNER), ("/bind", {**OWNER, "url": URL}),
    ("/chat", {**OWNER, "text": "hello", "request_id": "qq-1"}),
    ("/result", {**OWNER, "request_id": "qq-1"}),
])
async def test_all_browser_endpoints_require_bearer_token(tmp_path, path, payload):
    async with client_for(tmp_path) as (client, bridge):
        response = await client.post(path, json=payload)
        assert response.status_code == 401
        assert response.json() == {"status": "error", "error_code": "unauthorized"}
        assert bridge.calls == []


async def test_empty_configured_token_fails_closed(tmp_path):
    async with client_for(tmp_path, token="") as (client, bridge):
        for token in ("", "test-bridge-secret"):
            response = await client.post("/status", json=OWNER, headers={"Authorization": "Bearer " + token})
            assert response.status_code == 401
        assert bridge.calls == []


@pytest.mark.parametrize("payload", [{"owner_id": 999, "scope": "private"}, {"owner_id": 123, "scope": "group"}])
async def test_foreign_owner_and_group_cannot_access_browser(tmp_path, payload):
    async with client_for(tmp_path) as (client, bridge):
        response = await client.post("/status", json=payload, headers=AUTH)
        assert response.status_code == 403
        assert bridge.calls == []


async def test_unconfigured_owner_is_never_authorized(tmp_path):
    async with client_for(tmp_path, owner=0) as (client, bridge):
        response = await client.post("/status", json={"owner_id": 0, "scope": "private"}, headers=AUTH)
        assert response.status_code == 403
        assert bridge.calls == []


async def test_expected_wire_protocol_and_response_data_minimization(tmp_path):
    async with client_for(tmp_path) as (client, bridge):
        health = await client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {"status": "running", "browser_started": True}
        response = await client.post("/status", json=OWNER, headers=AUTH)
        assert response.json() == {"status": "login_required", "conversation_url": URL}
        response = await client.post("/bind", json={**OWNER, "url": URL + "/"}, headers=AUTH)
        assert response.json()["conversation_url"] == URL
        assert bridge.calls[-1] == ("bind", URL)
        assert (await client.post("/new", json=OWNER, headers=AUTH)).json()["status"] == "new"
        response = await client.post("/chat", json={**OWNER, "text": "hello", "request_id": "qq-1"}, headers=AUTH)
        assert response.json() == {"status": "completed", "reply": "网页回复", "request_id": "qq-1", "conversation_url": URL}
        response = await client.post("/result", json={**OWNER, "request_id": "qq-1"}, headers=AUTH)
        assert response.json() == {"status": "uncertain", "request_id": "qq-1"}
    assert bridge.started and bridge.closed


@pytest.mark.parametrize("url", [
    "https://evil.test/c/12345678", "http://chatgpt.com/c/12345678", "https://chatgpt.com:443/c/12345678",
    "https://user:password@chatgpt.com/c/12345678", "https://chatgpt.com/c/12345678?token=private",
    "https://chatgpt.com/c/12345678#private", "https://chatgpt.com/share/12345678", "https://chatgpt.com/c/../secrets",
])
async def test_binding_rejects_nonconversation_or_credential_urls(tmp_path, url):
    async with client_for(tmp_path) as (client, bridge):
        response = await client.post("/bind", json={**OWNER, "url": url}, headers=AUTH)
        assert response.status_code == 422
        assert url not in response.text
        assert bridge.calls == []


@pytest.mark.parametrize("payload", [
    {**OWNER, "text": "private-text", "request_id": "unsafe/id"},
    {**OWNER, "text": "private-text", "request_id": "x", "javascript": "private-javascript"},
    {**OWNER, "text": "private-text", "request_id": ["private-id"]},
    {**OWNER, "text": " " * 10, "request_id": "x"},
    {**OWNER, "text": "p" * 6001, "request_id": "x"},
    {"owner_id": True, "scope": "private", "text": "private-text", "request_id": "x"},
])
async def test_validation_does_not_echo_untrusted_inputs(tmp_path, payload):
    async with client_for(tmp_path) as (client, bridge):
        response = await client.post("/chat", json=payload, headers=AUTH)
        assert response.status_code == 422
        assert "private-" not in response.text
        assert bridge.calls == []


async def test_parallel_mutations_rejected_but_status_remains_available(tmp_path):
    bridge = FakeBridge()
    bridge.wait = asyncio.Event()
    async with client_for(tmp_path, bridge=bridge) as (client, _):
        first = asyncio.create_task(client.post("/chat", json={**OWNER, "text": "hello", "request_id": "a"}, headers=AUTH))
        await asyncio.wait_for(bridge.entered.wait(), timeout=1)
        for path, payload in (("/new", OWNER), ("/bind", {**OWNER, "url": URL}),
                              ("/chat", {**OWNER, "text": "second", "request_id": "b"})):
            response = await client.post(path, json=payload, headers=AUTH)
            assert response.status_code == 409
            assert response.json()["status"] == "busy"
        assert (await client.post("/status", json=OWNER, headers=AUTH)).status_code == 200
        assert (await client.post("/result", json={**OWNER, "request_id": "a"}, headers=AUTH)).status_code == 200
        bridge.wait.set()
        assert (await first).json()["status"] == "completed"
        assert not any(call[0] in ("bind", "new") for call in bridge.calls)


async def test_startup_failure_exposes_only_safe_unavailable_status(tmp_path, caplog):
    bridge = FakeBridge()
    bridge.fail = "start"
    async with client_for(tmp_path, bridge=bridge) as (client, _):
        response = await client.get("/healthz")
        assert response.status_code == 503
        assert response.json() == {"status": "unavailable", "browser_started": False}
        response = await client.post("/status", json=OWNER, headers=AUTH)
        assert response.status_code == 503
        assert "private-login-token" not in response.text
    assert "private-login-token" not in caplog.text
    assert bridge.closed


async def test_operation_failure_does_not_expose_browser_exception(tmp_path, caplog):
    bridge = FakeBridge()
    bridge.fail = "status"
    async with client_for(tmp_path, bridge=bridge) as (client, _):
        response = await client.post("/status", json=OWNER, headers=AUTH)
        assert response.status_code == 500
        assert response.json() == {"status": "error", "error_code": "bridge_error"}
    assert "private-login-token" not in caplog.text


@pytest.mark.parametrize("startup_failed", [False, True])
async def test_saved_result_remains_owner_private_readable_when_browser_is_down(tmp_path, startup_failed):
    class OfflineReceiptBridge(FakeBridge):
        async def result(self, request_id):
            self.calls.append(("result", request_id))
            return {"status": "completed", "request_id": request_id, "reply": "saved browser reply"}

    bridge = OfflineReceiptBridge()
    if startup_failed:
        bridge.fail = "start"
    async with client_for(tmp_path, bridge=bridge) as (client, _):
        bridge.started = False
        assert (await client.get("/healthz")).status_code == 503
        assert (await client.post("/status", json=OWNER, headers=AUTH)).status_code == 503
        query = {**OWNER, "request_id": "saved-1"}
        response = await client.post("/result", json=query, headers=AUTH)
        assert response.status_code == 200
        assert response.json() == {"status": "completed", "request_id": "saved-1", "reply": "saved browser reply"}
        assert (await client.post("/result", json=query)).status_code == 401
        assert (await client.post("/result", json={**query, "owner_id": 999}, headers=AUTH)).status_code == 403
        assert (await client.post("/result", json={**query, "scope": "group"}, headers=AUTH)).status_code == 403
        assert bridge.calls == [("result", "saved-1")]


async def test_new_thread_navigation_cannot_return_another_threads_old_answer(tmp_path, monkeypatch):
    """An unrelated /c/ URL is not proof that a new conversation was created."""
    from services.chatgpt_web.browser import BrowserBridge

    settings = Settings(_env_file=None, owner_qq=123, data_dir=tmp_path,
                        chatgpt_web_profile_dir=tmp_path / "profile", chatgpt_web_token="test-bridge-secret")
    db = Database(settings.database_path)
    browser = BrowserBridge(settings, db)
    browser._managed_url = "https://chatgpt.com/"

    class DifferentDocument:
        url = "https://chatgpt.com/c/otherexisting123"

        async def evaluate(self, *_args, **_kwargs):
            # A marker attached to the originally submitted document is absent
            # after a full navigation to a different existing conversation.
            return None

    browser.page = DifferentDocument()

    async def state():
        return {"status": "ready"}

    async def signature(role):
        return 2, "old-other-thread-" + role, "same prompt" if role == "user" else "unrelated old answer"

    async def reply_text():
        return "unrelated old answer"

    async def visible(_selectors):
        return None

    monkeypatch.setattr(browser, "_page_state", state)
    monkeypatch.setattr(browser, "_message_signature", signature)
    monkeypatch.setattr(browser, "_reply_text", reply_text)
    monkeypatch.setattr(browser, "_visible", visible)

    class ReceiptBridge(FakeBridge):
        async def send(self, text, request_id):
            with db.transaction() as conn:
                conn.execute("INSERT INTO webchat_requests VALUES(?,?,?,?,?,?,?,?,?)",
                             (request_id, settings.owner_qq, hashlib.sha256(text.encode()).hexdigest(),
                              "submitted", None, None, None, time.time(), time.time()))
            return await browser._wait_for_reply(request_id, text, (0, None, ""), (0, None, ""))

    async with client_for(tmp_path, bridge=ReceiptBridge()) as (client, _):
        response = await client.post("/chat", json={**OWNER, "text": "same prompt", "request_id": "new-nav"}, headers=AUTH)
        assert response.status_code == 200
        assert response.json()["status"] == "uncertain"
        assert "reply" not in response.json()
        assert browser._binding() == ""
