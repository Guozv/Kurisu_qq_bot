import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr

from apps.qqbot.router import Request, Router
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.webchat import WebChatClient, conversation_url, web_request_id


URL = "https://chatgpt.com/c/12345678-1234-1234-1234-123456789abc"


class FakeLLM:
    def __init__(self):
        self.calls = []

    async def complete(self, messages, **kwargs):
        self.calls.append(messages)
        return "API 答复"


class MockBridge:
    def __init__(self):
        self.calls = []
        self.status = "ready"

    def __call__(self, request):
        body = json.loads(request.content)
        self.calls.append((request.url.path, body))
        assert body["owner_id"] == 900
        assert body["scope"] == "private"
        assert request.headers["authorization"] == "Bearer private-bridge-test"
        action = request.url.path.removeprefix("/")
        if action in {"chat", "result"}:
            return httpx.Response(200, json={"status": "completed", "reply": "网页答复", "conversation_url": URL})
        return httpx.Response(200, json={"status": {"status": self.status, "bind": "bound", "new": "new"}[action],
                                        "conversation_url": URL})


@pytest.fixture
def app(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, owner_qq=900, bot_qq=800,
                        allowed_groups="100,200", chatgpt_web_token="private-bridge-test",
                        chatgpt_web_url="http://bridge.test", chatgpt_web_enabled=True)
    db = Database(settings.database_path)
    bridge = MockBridge()
    client = WebChatClient(settings, db, httpx.MockTransport(bridge))
    router = Router(settings, db, FakeLLM(), web=client)
    return router, bridge


def req(text, **kwargs):
    values = {"bot_id": 800, "user_id": 900, "kind": "private", "target_id": 900,
              "text": text, "addressed": True, "message_id": 123}
    values.update(kwargs)
    return Request(**values)


async def test_private_web_reply_never_writes_api_context_or_calls_api(app):
    router, bridge = app
    assert await router.handle(req("private-secret")) == "网页答复"
    assert bridge.calls[0][0] == "/chat"
    assert bridge.calls[0][1]["text"] == "private-secret"
    assert router.llm.calls == []
    with router.db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0


@pytest.mark.parametrize("event", [
    req("secret", user_id=901),
    req("secret", bot_id=801),
    req("secret", kind="group", target_id=999),
    req("secret", kind="group", target_id=100, addressed=False),
])
async def test_acl_rejection_never_contacts_browser(app, event):
    router, bridge = app
    assert await router.handle(event) is None
    assert bridge.calls == []
    assert router.llm.calls == []


async def test_allowed_groups_still_use_their_own_api_history(app):
    router, bridge = app
    await router.handle(req("private-secret"))
    for group in (100, 200):
        answer = await router.handle(req(f"group-{group}", kind="group", target_id=group, user_id=901))
        assert answer == "API 答复"
    assert len(bridge.calls) == 1
    assert len(router.llm.calls) == 2
    for call in router.llm.calls:
        assert "private-secret" not in json.dumps(call)
    assert "group-100" not in json.dumps(router.llm.calls[1])


@pytest.mark.parametrize("command", ["#web status", "#web on", "#web off", "#web new", f"#web bind {URL}"])
@pytest.mark.parametrize("user_id", [900, 901])
async def test_web_commands_never_available_in_group(app, command, user_id):
    router, bridge = app
    answer = await router.handle(req(command, kind="group", target_id=100, user_id=user_id))
    assert "主人" in answer and "私聊" in answer
    assert bridge.calls == []


async def test_web_management_and_help_stay_private(app):
    router, bridge = app
    assert "#web" in await router.handle(req("#help"))
    group_help = await router.handle(req("#help", kind="group", target_id=100))
    assert not any(line.startswith("#web ") for line in group_help.splitlines())
    assert "网页" in await router.handle(req("#status"))
    assert "已就绪" in await router.handle(req("#web status"))
    assert "已绑定" in await router.handle(req(f"#web bind {URL}"))
    assert "新的" in await router.handle(req("#web new"))
    assert "网页答复" == await router.handle(req("#web result qq-test"))
    assert [action for action, _ in bridge.calls] == ["/status", "/bind", "/new", "/result"]


async def test_explicit_mode_changes_and_feature_flags(app):
    router, bridge = app
    assert "切回模型 API" in await router.handle(req("#web off"))
    assert await router.handle(req("first api")) == "API 答复"
    assert "切换到 ChatGPT 网页" in await router.handle(req("#web on"))
    assert await router.handle(req("first web")) == "网页答复"
    assert len(bridge.calls) == 1
    await router.handle(req("#feature web off"))
    assert await router.handle(req("second api")) == "API 答复"
    assert len(bridge.calls) == 1
    await router.handle(req("#feature web on"))
    await router.handle(req("#feature chat off"))
    assert "聊天功能已关闭" in await router.handle(req("do not send"))
    assert len(bridge.calls) == 1
    assert "已就绪" in await router.handle(req("#web status"))


async def test_default_disabled_still_allows_enabling_through_command(app):
    router, bridge = app
    router.settings.chatgpt_web_enabled = False
    assert not router.web.enabled
    assert "切换到" in await router.handle(req("#web on"))
    assert router.web.enabled
    assert await router.handle(req("hello")) == "网页答复"


async def test_reset_does_not_claim_to_delete_web_history(app):
    router, bridge = app
    answer = await router.handle(req("#reset"))
    assert "#web new" in answer and "原网页对话会保留" in answer
    assert "已清空" not in answer
    assert bridge.calls == []


async def test_natural_ddl_does_not_intercept_web_chat_but_explicit_ddl_works(app):
    router, bridge = app
    assert await router.handle(req("明天交报告，提醒我")) == "网页答复"
    assert "/chat" == bridge.calls[0][0]
    assert "DDL" in await router.handle(req("#ddl list"))
    assert len(bridge.calls) == 1
    assert router.llm.calls == []


@pytest.mark.parametrize("status", ["login_required", "verification_required", "unavailable", "uncertain", "error"])
async def test_web_failure_has_no_api_fallback_and_no_context_writes(app, status):
    router, bridge = app
    def handler(request):
        bridge.calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"status": status, "error_code": "safe_error"})
    router.web.transport = httpx.MockTransport(handler)
    result = await router.handle(req("must-not-go-to-api"))
    assert "网页" in result or "ChatGPT" in result
    assert router.llm.calls == []
    with router.db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0


async def test_chat_timeout_never_retries_and_gives_recovery_id(app):
    router, bridge = app
    def handler(request):
        bridge.calls.append((request.url.path, json.loads(request.content)))
        raise httpx.ReadTimeout("private-token private-input should not appear")
    router.web.transport = httpx.MockTransport(handler)
    answer = await router.handle(req("not-replayed", message_id=777))
    expected = web_request_id(800, 900, 777)
    assert "请勿直接重发" in answer and f"#web result {expected}" in answer
    assert "private-token" not in answer
    assert len(bridge.calls) == 1 and router.llm.calls == []


@pytest.mark.parametrize("error_code,instruction", [
    ("manual_verification", "在服务器浏览器中完成验证"),
    ("manual_sign_in", "在服务器浏览器中重新登录"),
])
async def test_uncertain_manual_intervention_retains_no_resubmit_and_query_id(app, error_code, instruction):
    router, bridge = app
    def handler(request):
        bridge.calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"status": "uncertain", "error_code": error_code})
    router.web.transport = httpx.MockTransport(handler)
    answer = await router.handle(req("submitted once", message_id=778))
    assert instruction in answer
    assert "请勿直接重发" in answer
    assert f"#web result {web_request_id(800, 900, 778)}" in answer
    assert len(bridge.calls) == 1 and router.llm.calls == []


@pytest.mark.parametrize("length", [24000, 24001])
async def test_long_web_reply_has_explicit_truncation_notice_and_bound_url(app, length):
    router, bridge = app
    original = "答" * length
    router.web.transport = httpx.MockTransport(lambda request: httpx.Response(
        200, json={"status": "completed", "reply": original, "conversation_url": URL}))
    answer = await router.handle(req("long output request"))
    if length == 24000:
        assert answer == original
    else:
        assert answer.startswith(original[:24000] + "\n\n")
        assert "超过 24,000 字符" in answer and "网页对话中查看" in answer
        assert answer.endswith(URL)


async def test_redelivery_uses_stable_request_id(app):
    router, bridge = app
    await router.handle(req("same text", message_id=777))
    await router.handle(req("same text", message_id=777))
    await router.handle(req("another message", message_id=778))
    ids = [body["request_id"] for _, body in bridge.calls]
    assert ids[0] == ids[1] and ids[1] != ids[2]
    assert web_request_id(800, 901, 777) != ids[0]
    assert web_request_id(801, 900, 777) != ids[0]


@pytest.mark.parametrize("url", [
    "http://chatgpt.com/c/12345678", "https://chatgpt.com.evil.test/c/12345678",
    "https://chatgpt.com@evil.test/c/12345678", "https://chatgpt.com:443/c/12345678",
    "https://chatgpt.com/c/12345678?key=secret", "https://chatgpt.com/c/12345678#fragment",
    "https://chatgpt.com/share/12345678", "file:///data/profile", "https://chatgpt.com/c/../../api/auth",
])
async def test_invalid_bind_does_not_make_network_request(app, url):
    router, bridge = app
    assert "对话链接" in await router.handle(req("#web bind " + url))
    assert bridge.calls == []



def test_bind_normalizes_only_valid_conversation_url():
    assert conversation_url(URL + "/") == URL


async def test_send_bind_new_are_serialized_and_status_can_observe_busy(app):
    router, bridge = app
    started = asyncio.Event()
    release = asyncio.Event()
    order = []
    async def handler(request):
        action = request.url.path
        order.append(action)
        if action == "/chat":
            started.set()
            await release.wait()
        return httpx.Response(200, json={"status": {"/chat": "completed", "/bind": "bound", "/new": "new", "/status": "busy"}[action],
                                        "reply": "response"})
    router.web.transport = httpx.MockTransport(handler)
    sending = asyncio.create_task(router.web.send("hello", "qq-test"))
    await started.wait()
    binding = asyncio.create_task(router.web.bind(URL))
    new = asyncio.create_task(router.web.new())
    await asyncio.sleep(0)
    assert order == ["/chat"]
    assert (await router.web.status())["status"] == "busy"
    release.set()
    await asyncio.gather(sending, binding, new)
    assert order == ["/chat", "/status", "/bind", "/new"]


async def test_empty_bridge_token_fails_closed_before_network(app):
    router, bridge = app
    router.settings.chatgpt_web_token = SecretStr("")
    answer = await router.handle(req("hello"))
    assert "尚未配置" in answer
    assert bridge.calls == [] and router.llm.calls == []


@pytest.mark.parametrize("source", ["policy", "paused", "marker", "remembered"])
async def test_dedicated_egress_blocks_every_browser_entry(app, source, monkeypatch, tmp_path):
    from packages.core import ai_egress

    router, bridge = app
    router.settings.chatgpt_search_dir = tmp_path
    if source == "marker":
        (tmp_path / ai_egress.MARKER).touch()
    elif source == "remembered":
        monkeypatch.setattr(ai_egress, "_required", True)
    else:
        router.db.set_state(ai_egress.NS, "policy", {"verified": True, "paused": source == "paused"})
    assert not router.web.enabled
    assert router.web.set_enabled(True) is False
    assert router.db.get_state("chatgpt_web", "enabled") is None
    for i, command in enumerate(("#web on", "#web status", "#web new", f"#web bind {URL}", "#web result abc")):
        assert "专用线路" in await router.handle(req(command, message_id=200+i))
    assert (await router.web.send("private", "synthetic"))["status"] == "unavailable"
    assert bridge.calls == []
