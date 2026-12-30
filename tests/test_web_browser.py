"""Durable receipt tests plus opt-in real Chromium against a local mock UI."""
import hashlib
import asyncio
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from packages.core.db import Database
from services.chatgpt_web.browser import BrowserBridge, validate_conversation_url


@pytest.fixture
def bridge(tmp_path):
    settings = SimpleNamespace(owner_qq=42, chatgpt_web_profile_dir=tmp_path / "profile",
                               chatgpt_web_timeout_seconds=5, chatgpt_web_headless=True,
                               chatgpt_web_base_url="https://chatgpt.com")
    return BrowserBridge(settings, Database(tmp_path / "test.db"))


@pytest.mark.parametrize("url", [
    "https://chatgpt.com/c/abcdef12-3456-7890-abcd-123456789abc",
    "https://CHATGPT.com/c/abcdefgh_123/",
])
def test_only_canonical_chatgpt_conversation_urls_are_accepted(url):
    assert validate_conversation_url(url).startswith("https://chatgpt.com/c/")
    assert not validate_conversation_url(url).endswith("/")


@pytest.mark.parametrize("url", [
    "http://chatgpt.com/c/abcdefgh", "https://evil.test/c/abcdefgh",
    "https://chatgpt.com.evil.test/c/abcdefgh", "https://user@chatgpt.com/c/abcdefgh",
    "https://chatgpt.com:443/c/abcdefgh", "https://chatgpt.com/c/abcdefgh?x=1",
    "https://chatgpt.com/c/abcdefgh#x", "https://chatgpt.com/share/abcdefgh",
    "https://chatgpt.com/c/short", "https://chatgpt.com/c/abcdefgh/../../login",
    "https://chatgpt.com/c/abcdefgh%2Fother", "https://chatgpt.com//c/abcdefgh",
])
def test_rejects_foreign_or_ambiguous_conversation_urls(url):
    with pytest.raises(ValueError):
        validate_conversation_url(url)


async def test_bind_before_login_persists_choice_without_operating_login_page(bridge, monkeypatch):
    async def login():
        return {"status": "login_required"}
    monkeypatch.setattr(bridge, "_page_state", login)
    answer = await bridge.bind("https://chatgpt.com/c/existing123")
    assert answer["status"] == "bound"
    assert answer["browser_status"] == "login_required"
    assert bridge._binding() == "https://chatgpt.com/c/existing123"
    assert bridge._needs_navigation
    answer = await bridge.new()
    assert answer["status"] == "new"
    assert bridge._binding() == ""
    assert bridge._needs_navigation


async def test_status_during_submission_does_not_touch_browser(bridge):
    await bridge._lock.acquire()
    try:
        assert (await bridge.status())["status"] == "busy"
    finally:
        bridge._lock.release()


def insert_receipt(bridge, identifier, text, status, reply=None):
    with bridge.db.transaction() as conn:
        conn.execute("INSERT INTO webchat_requests VALUES(?,?,?,?,?,?,?,?,?)",
                     (identifier, bridge.settings.owner_qq, hashlib.sha256(text.encode()).hexdigest(),
                      status, reply, None, None, time.time(), time.time()))


async def test_completed_request_returns_cached_reply_even_if_browser_is_offline(bridge):
    insert_receipt(bridge, "same-message", "hello", "completed", "cached reply")
    assert (await bridge.send("hello", "same-message"))["reply"] == "cached reply"
    conflict = await bridge.send("different text", "same-message")
    assert conflict["status"] == "error"
    assert conflict["error_code"] == "request_id_conflict"


async def test_completed_results_are_scoped_to_owner(bridge):
    insert_receipt(bridge, "owner-message", "hello", "completed", "private answer")
    bridge.settings.owner_qq = 99
    result = await bridge.result("owner-message")
    assert result["error_code"] == "request_not_found"
    assert "reply" not in result


async def test_click_error_is_uncertain_and_same_id_is_never_clicked_again(bridge, monkeypatch):
    clicks = []

    class Composer:
        async def element_handle(self):
            return self

        async def fill(self, text):
            pass

    class Button:
        async def element_handle(self):
            return self

        async def click(self, **kwargs):
            clicks.append(1)
            raise RuntimeError("possible private browser URL and sensitive content")

    async def prepared():
        return {"status": "ready"}

    async def visible(selectors):
        return Composer() if selectors[0] == "#prompt-textarea" else Button()

    async def signature(role):
        return 0, None, ""

    async def mark():
        return "test-document"

    async def same(marker):
        return marker == "test-document"

    monkeypatch.setattr(bridge, "_prepare_selected_page", prepared)
    monkeypatch.setattr(bridge, "_visible", visible)
    monkeypatch.setattr(bridge, "_message_signature", signature)
    monkeypatch.setattr(bridge, "_mark_document", mark)
    monkeypatch.setattr(bridge, "_same_document", same)
    monkeypatch.setattr(bridge, "_canonical_current", lambda: "https://chatgpt.com/")
    bridge._managed_url = "https://chatgpt.com/"
    result = await bridge.send("first prompt", "send-once")
    assert result["status"] == "uncertain"
    assert result["error_code"] == "browser_interrupted"
    assert "sensitive" not in str(result)
    assert (await bridge.send("first prompt", "send-once"))["status"] == "uncertain"
    assert len(clicks) == 1


async def test_start_marks_interrupted_submissions_uncertain(bridge, monkeypatch):
    async_api = pytest.importorskip("playwright.async_api")
    insert_receipt(bridge, "interrupted", "hello", "submitted")

    def unavailable():
        raise RuntimeError("browser cannot start")

    monkeypatch.setattr(async_api, "async_playwright", unavailable)
    await bridge.start()
    result = await bridge.result("interrupted")
    assert result["status"] == "uncertain"
    assert result["error_code"] == "interrupted"
    assert not bridge.started


async def test_invalid_bind_does_not_replace_existing_binding(bridge):
    bridge.db.set_state("chatgpt_web", "conversation_url", "https://chatgpt.com/c/existing123")
    result = await bridge.bind("http://127.0.0.1/admin")
    assert result["error_code"] == "invalid_conversation_url"
    assert bridge._binding() == "https://chatgpt.com/c/existing123"


@pytest.mark.parametrize("status,error_code", [
    ("verification_required", "manual_verification"), ("login_required", "manual_sign_in"),
])
async def test_after_submit_manual_gate_is_uncertain_and_cannot_resend(bridge, monkeypatch, status, error_code):
    insert_receipt(bridge, "already-submitted", "hello", "submitted")

    async def gate():
        return {"status": status, "error_code": error_code}

    monkeypatch.setattr(bridge, "_page_state", gate)
    async def same(marker):
        return True
    monkeypatch.setattr(bridge, "_same_document", same)
    answer = await bridge._wait_for_reply("already-submitted", "hello", (0, None, ""), (0, None, ""))
    assert answer["status"] == "uncertain"
    assert answer["error_code"] == error_code
    assert "reply" not in answer
    assert (await bridge.send("hello", "already-submitted"))["status"] == "uncertain"


def test_temporary_chat_home_is_not_a_persistent_destination(bridge):
    bridge.page = SimpleNamespace(url="https://chatgpt.com/?temporary-chat=true")
    assert bridge._canonical_current() is None


async def test_profile_lock_is_exclusive_and_only_stale_singleton_symlinks_are_removed(bridge):
    profile = bridge.settings.chatgpt_web_profile_dir
    profile.mkdir()
    (profile / "SingletonLock").symlink_to("old-container-123")
    (profile / "SingletonSocket").symlink_to("/tmp/old-socket")
    (profile / "ordinary-file").write_text("keep")
    bridge._claim_profile(profile)
    assert not (profile / "SingletonLock").is_symlink()
    assert (profile / "ordinary-file").read_text() == "keep"
    other = BrowserBridge(bridge.settings, bridge.db)
    with pytest.raises(BlockingIOError):
        other._claim_profile(profile)
    await bridge.close()
    other._claim_profile(profile)
    await other.close()


async def test_rejected_second_bridge_does_not_interrupt_first_receipt(bridge):
    bridge._claim_profile(bridge.settings.chatgpt_web_profile_dir)
    insert_receipt(bridge, "live-first-instance", "hello", "streaming")
    other = BrowserBridge(bridge.settings, bridge.db)
    try:
        await other.start()
        assert (await other.status())["error_code"] == "profile_in_use"
        assert bridge._receipt("live-first-instance")["status"] == "streaming"
    finally:
        await bridge.close()


async def test_missing_submitted_document_marker_never_adopts_existing_thread(bridge):
    insert_receipt(bridge, "full-navigation", "hello", "submitted")
    class Page:
        url = "https://chatgpt.com/c/otherexisting123"
        async def evaluate(self, *args):
            return None
    bridge.page = Page()
    result = await bridge._wait_for_reply("full-navigation", "hello", (0, None, ""), (0, None, ""))
    assert result["status"] == "uncertain"
    assert result["error_code"] == "conversation_changed"
    assert not bridge._binding()


async def test_cancellation_after_submission_retains_uncertain_receipt(bridge, monkeypatch):
    waiting = asyncio.Event()
    clicks = []

    class Element:
        async def element_handle(self):
            return self
        async def fill(self, text):
            pass
        async def click(self, **kwargs):
            clicks.append(1)

    async def prepared():
        return {"status": "ready"}
    async def visible(selectors):
        return Element()
    async def signature(role):
        return 0, None, ""
    async def mark():
        return "original-document"
    async def same(marker):
        return marker == "original-document"
    async def wait(*args):
        waiting.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(bridge, "_prepare_selected_page", prepared)
    monkeypatch.setattr(bridge, "_visible", visible)
    monkeypatch.setattr(bridge, "_message_signature", signature)
    monkeypatch.setattr(bridge, "_mark_document", mark)
    monkeypatch.setattr(bridge, "_same_document", same)
    monkeypatch.setattr(bridge, "_wait_for_reply", wait)
    monkeypatch.setattr(bridge, "_canonical_current", lambda: "https://chatgpt.com/")
    bridge._managed_url = "https://chatgpt.com/"
    task = asyncio.create_task(bridge.send("one prompt", "cancelled-request"))
    await asyncio.wait_for(waiting.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    result = await bridge.result("cancelled-request")
    assert result["status"] == "uncertain" and result["error_code"] == "interrupted"
    assert (await bridge.send("one prompt", "cancelled-request"))["status"] == "uncertain"
    assert clicks == [1]


HTML = r"""<!doctype html><html><head><title>Mock ChatGPT</title></head><body>
<button data-testid="accounts-profile-button">Account</button>
<div id="messages"></div><textarea id="prompt-textarea"></textarea>
<button data-testid="send-button" onclick="send()">Send</button>
<script>
let n=0;
function message(role,text){const d=document.createElement('div');d.dataset.messageAuthorRole=role;
d.dataset.messageId='msg-'+(++n); const content=document.createElement('div');content.className='markdown';
content.textContent=text;d.appendChild(content);document.querySelector('#messages').appendChild(d);return content;}
if(location.pathname.startsWith('/c/')){message('user','old prompt');message('assistant','stale previous answer');}
function send(){const t=document.querySelector('#prompt-textarea').value;
document.querySelector('#prompt-textarea').value='';message('user',t);
if(location.pathname==='/')history.pushState({},'', '/c/newthread1234');
const stop=document.createElement('button');stop.dataset.testid='stop-button';stop.textContent='Stop';
document.body.appendChild(stop);const reply=message('assistant','partial');
if(location.pathname.includes('navigate')){setTimeout(()=>location.href='/c/different1234',100);return;}
if(location.pathname.includes('timeout'))return;
setTimeout(()=>{reply.textContent='new answer: '+t;stop.remove();},300);}
</script></body></html>"""


@pytest.fixture
async def real_bridge(tmp_path):
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 in the browser Docker image for rendered Chromium tests")
    mode = {"value": "ready"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = HTML
            if mode["value"] == "login":
                body = '<title>ChatGPT</title><button data-testid="login-button">Log in</button><textarea id="prompt-textarea"></textarea>'
            elif mode["value"] == "challenge":
                body = '<title>Just a moment...</title><div id="challenge-running">Verify</div>'
            elif mode["value"] == "new_navigation":
                body = body.replace("if(location.pathname==='/')history.pushState({},'', '/c/newthread1234');",
                                    "if(location.pathname==='/'){setTimeout(()=>location.href='/c/existing1234',100);return;}")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    settings = SimpleNamespace(owner_qq=42, chatgpt_web_profile_dir=tmp_path / "profile",
                               chatgpt_web_timeout_seconds=5, chatgpt_web_headless=True,
                               chatgpt_web_base_url=f"http://127.0.0.1:{server.server_port}")
    bridge = BrowserBridge(settings, Database(tmp_path / "test.db"))
    await bridge.start()
    assert bridge.started, "Chromium must be installed with its native dependencies"
    try:
        yield bridge, mode
    finally:
        await bridge.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


async def test_rendered_new_and_existing_thread_reply_never_returns_stale_answer(real_bridge):
    bridge, mode = real_bridge
    assert (await bridge.status())["status"] == "ready"
    result = await bridge.bind("https://chatgpt.com/c/existing1234")
    assert result["status"] == "bound"
    answer = await bridge.send("new prompt", "request1")
    assert answer["status"] == "completed"
    assert answer["reply"] == "new answer: new prompt"
    count = await bridge.page.locator('[data-message-author-role="user"]').count()
    assert (await bridge.send("new prompt", "request1"))["reply"] == answer["reply"]
    assert await bridge.page.locator('[data-message-author-role="user"]').count() == count
    assert (await bridge.new())["status"] == "new"
    second = await bridge.send("fresh thread", "request2")
    assert second["status"] == "completed"
    assert second["conversation_url"] == "https://chatgpt.com/c/newthread1234"


@pytest.mark.parametrize("mode_name,expected", [("login", "login_required"), ("challenge", "verification_required")])
async def test_rendered_login_or_challenge_is_left_for_owner(real_bridge, mode_name, expected):
    bridge, mode = real_bridge
    mode["value"] = mode_name
    await bridge.page.reload()
    assert (await bridge.send("do not submit", "paused"))["status"] == expected
    assert bridge._receipt("paused") is None


async def test_rendered_manual_navigation_aborts_instead_of_reading_another_thread(real_bridge):
    bridge, mode = real_bridge
    await bridge.bind("https://chatgpt.com/c/navigate1234")
    result = await bridge.send("navigate while sending", "navigate")
    assert result["status"] == "uncertain"
    assert result["error_code"] == "conversation_changed"
    assert "reply" not in result


async def test_rendered_timeout_never_auto_resubmits(real_bridge):
    bridge, mode = real_bridge
    bridge.settings.chatgpt_web_timeout_seconds = 0.6
    await bridge.bind("https://chatgpt.com/c/timeout1234")
    first = await bridge.send("do not send twice", "timeout")
    assert first["status"] == "uncertain"
    assert first["error_code"] == "reply_timeout"
    count = await bridge.page.locator('[data-message-author-role="user"]').count()
    assert (await bridge.send("do not send twice", "timeout"))["status"] == "uncertain"
    assert await bridge.page.locator('[data-message-author-role="user"]').count() == count


async def test_rendered_new_thread_document_navigation_never_adopts_old_reply(real_bridge):
    bridge, mode = real_bridge
    mode["value"] = "new_navigation"
    await bridge.page.reload()
    result = await bridge.send("old prompt", "new-navigation")
    assert result["status"] == "uncertain"
    assert result["error_code"] == "conversation_changed"
    assert not bridge._binding()
    assert "reply" not in result


async def test_page_changed_during_state_read_never_persists_a_candidate(bridge, monkeypatch):
    insert_receipt(bridge, "redirect-race", "old prompt", "submitted")
    bridge._managed_url = "https://chatgpt.com/"
    bridge.page = SimpleNamespace(url=bridge._managed_url)
    same_page = True

    async def state():
        nonlocal same_page
        bridge.page.url = "https://chatgpt.com/c/existing1234"
        same_page = False
        return {"status": "ready"}

    async def same(_):
        return same_page

    monkeypatch.setattr(bridge, "_same_document", same)
    monkeypatch.setattr(bridge, "_page_state", state)
    response = await bridge._wait_for_reply("redirect-race", "old prompt", (0, None, ""), (0, None, ""), "m")
    assert response["error_code"] == "conversation_changed"
    assert response["status"] == "uncertain" and not bridge._binding()
    assert not response["conversation_url"] and "reply" not in response


async def test_unconfirmed_candidate_is_not_bound_on_timeout(bridge, monkeypatch):
    insert_receipt(bridge, "pending-url", "pending", "submitted")
    bridge._managed_url = "https://chatgpt.com/"
    bridge.settings.chatgpt_web_timeout_seconds = .08
    bridge.page = SimpleNamespace(url="https://chatgpt.com/c/newthread1234")
    from unittest.mock import AsyncMock, Mock

    node = SimpleNamespace(evaluate=AsyncMock(return_value=True))
    bridge.page.locator = Mock(return_value=SimpleNamespace(last=SimpleNamespace(element_handle=AsyncMock(return_value=node))))
    monkeypatch.setattr(bridge, "_same_document", AsyncMock(return_value=True))
    monkeypatch.setattr(bridge, "_page_state", AsyncMock(return_value={"status": "ready"}))
    monkeypatch.setattr(bridge, "_message_signature", AsyncMock(side_effect=[(1, "id", "pending"), (0, None, "")]))
    response = await bridge._wait_for_reply("pending-url", "pending", (0, None, ""), (0, None, ""), "m")
    assert response["status"] == "uncertain" and response["error_code"] == "reply_timeout"
    assert not bridge._binding() and not response["conversation_url"]
