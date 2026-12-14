"""Tests for per-scope and one-shot GPT chat backend powered by ChatGPT OAuth."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from apps.qqbot.router import Request, Router
from packages.core.chat import ConversationScope
from packages.core.chatgpt_llm import ChatGPTLLMClient
from packages.core.chatgpt_login import API, Access, LoginError
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_context import GroupLine
from packages.core.llm import LLMClient, LLMUnavailable
from packages.core.media import MediaRef, PreparedMedia
from packages.core.websearch import SearchBundle, SearchClient, SearchResult

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+lmX0AAAAASUVORK5CYII="
)


def _sse_events(events):
    return "".join(
        f"event: {ev['type']}\r\ndata: {json.dumps(ev, ensure_ascii=False)}\r\n\r\n"
        for ev in events
    )


def _completed_sse(text="", *, tool_calls=(), resp_id="resp-1", split_items=False):
    items = []
    if text:
        items.append(
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": text}],
            }
        )
    for call_id, name, args in tool_calls:
        items.append(
            {
                "type": "function_call",
                "status": "completed",
                "call_id": call_id,
                "name": name,
                "arguments": json.dumps(args, ensure_ascii=False),
            }
        )
    events = [{"type": "response.created", "response": {"id": resp_id}}]
    if split_items:
        for idx, item in enumerate(items):
            events.append({"type": "response.output_item.done", "output_index": idx, "item": item})
        events.append(
            {
                "type": "response.completed",
                "response": {"id": resp_id, "status": "completed", "output": []},
            }
        )
    else:
        events.append(
            {
                "type": "response.completed",
                "response": {"id": resp_id, "status": "completed", "output": items},
            }
        )
    return httpx.Response(200, content=_sse_events(events))


def _make_gpt_client(tmp_path, handler, *, models=None, selected="gpt-6.3-astra", override=""):
    client = ChatGPTLLMClient(tmp_path / "creds", model=override, transport=httpx.MockTransport(handler))
    model_map = models or {
        "gpt-6.3-astra": "GPT-6.3 Astra",
        "gpt-6.3-mini": "GPT-6.3 Mini",
    }
    state = {"model": selected, "revision": "rev-1", "connected": True, "plan": True}

    def status():
        return {
            "connected": state["connected"],
            "plan": state["plan"],
            "model": state["model"],
            "models": dict(model_map),
            "email": "kurisu@example.com",
        }

    def select(slug):
        if slug not in model_map:
            raise LoginError("model")
        state["model"] = slug
        state["revision"] = "rev-2"

    client.login = SimpleNamespace(
        access=Mock(side_effect=lambda: Access("tok-1", state["model"], state["revision"])),
        current=Mock(side_effect=lambda rev: state["connected"] and rev == state["revision"]),
        status=Mock(side_effect=status),
        select=Mock(side_effect=select),
        catalog=Mock(return_value=dict(model_map)),
    )
    return client, state


async def test_chatgpt_llm_payload_multimodal_tools_and_streaming(tmp_path):
    captured = []
    responses = [
        _completed_sse(tool_calls=[("call_1", "web_search", {"query": "Steins;Gate"})], split_items=True),
        _completed_sse("哼，这还用问？当然是命运石之门了。", split_items=True),
    ]

    def post(req):
        assert req.headers["authorization"] == "Bearer tok-1"
        assert str(req.url) == API + "/responses"
        captured.append(json.loads(req.content))
        return responses.pop(0)

    client, _ = _make_gpt_client(tmp_path, post)
    messages = [
        {"role": "system", "content": "你是牧濑红莉栖。"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "看看这张图"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA="}},
            ],
        },
    ]
    tools = [
        {
            "type": "function",
            "function": {
                "name": "web_search",
                "description": "search",
                "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
            },
        }
    ]
    msg1 = await client.complete_message(
        messages,
        tools=tools,
        model="qwen-vl-max",  # non-GPT model must not override ChatGPT slug
        max_tokens=2048,
        temperature=0.7,
        thinking="enabled",
        reasoning_effort="low",
    )
    assert msg1["tool_calls"][0]["function"]["name"] == "web_search"
    body1 = captured[0]
    assert body1["model"] == "gpt-6.3-astra"
    assert body1["store"] is False and body1["stream"] is True
    assert not set(body1) & {"temperature", "max_tokens", "user", "conversation", "previous_response_id"}
    assert body1["instructions"] == "你是牧濑红莉栖。"
    assert body1["input"][0]["content"] == [
        {"type": "input_text", "text": "看看这张图"},
        {"type": "input_image", "image_url": "data:image/png;base64,AAA="},
    ]
    assert body1["tools"] == [
        {
            "type": "function",
            "name": "web_search",
            "description": "search",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
        }
    ]

    follow = [
        *messages,
        msg1,
        {"role": "tool", "tool_call_id": "call_1", "content": '{"fact":"ok"}'},
    ]
    reply = await client.complete(follow, temperature=0.2)
    assert "命运石之门" in reply
    assert any(item.get("type") == "function_call" for item in captured[1]["input"])
    assert any(item.get("type") == "function_call_output" for item in captured[1]["input"])


@pytest.mark.parametrize("problem", ["http_401", "http_429", "incomplete", "revoked", "disconnected"])
async def test_chatgpt_llm_error_handling_fails_closed(tmp_path, problem):
    def post(req):
        if problem == "http_401":
            return httpx.Response(401, text="secret")
        if problem == "http_429":
            return httpx.Response(429, text="rate limit")
        if problem == "incomplete":
            return httpx.Response(
                200,
                content=_sse_events(
                    [{"type": "response.incomplete", "response": {"status": "incomplete"}}]
                ),
            )
        state["connected"] = False
        return _completed_sse("should be dropped")

    client, state = _make_gpt_client(tmp_path, post)
    if problem == "disconnected":
        client.login.access.side_effect = LoginError("disconnected")
        client.login.status.return_value = {"connected": False, "plan": False, "model": ""}
    with pytest.raises(LLMUnavailable) as exc_info:
        await client.complete([{"role": "user", "content": "hi"}])
    assert "secret" not in str(exc_info.value) and "tok-1" not in str(exc_info.value)


def _setup_router(tmp_path, *, ds_replies=None, gpt_sse=None, connected=True):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        bot_qq=800,
        owner_qq=201,
        allowed_groups="101,102",
        llm_base_url="https://ws-tests.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        llm_model="deepseek-v4.1-flash-1017",
        llm_api_key="fake-ds",
        vision_model="bailian-vision",
        group_chat_persona="kurisu",
        private_chat_persona="kurisu",
        group_chat_thinking="enabled",
        private_chat_thinking="enabled",
        chatgpt_search_enabled=True,
        chatgpt_chat_enabled=True,
        chatgpt_search_dir=tmp_path / "creds",
        refine_enabled=True,
        sticker_enabled=False,
        speech_enabled=False,
    )
    ds_requests = []
    ds_queue = list(ds_replies or [])

    def ds_post(req):
        ds_requests.append(json.loads(req.content))
        assert ds_queue, "unexpected DeepSeek call"
        val = ds_queue.pop(0)
        msg = {"content": val} if isinstance(val, str) else val
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", **msg}}]})

    ds_llm = LLMClient(settings, transport=httpx.MockTransport(ds_post))
    gpt_requests = []
    gpt_queue = list(gpt_sse or [])

    def gpt_post(req):
        gpt_requests.append(json.loads(req.content))
        assert gpt_queue, "unexpected GPT call"
        return gpt_queue.pop(0)

    db = Database(settings.database_path)
    router = Router(settings, db, llm=ds_llm)
    router.chat.search = SearchClient(settings)
    router.chat.search.search = AsyncMock(return_value=SearchBundle("测试", (SearchResult("来源", "https://example.org", "正文内容"),)))
    gpt_client, gpt_state = _make_gpt_client(tmp_path, gpt_post)
    if not connected:
        gpt_state["connected"] = False
        gpt_client.login.access.side_effect = LoginError("disconnected")
        gpt_client.login.status = Mock(
            return_value={"connected": False, "plan": False, "model": "", "models": {}, "email": ""}
        )
    router.chat.gpt_llm = gpt_client
    return SimpleNamespace(
        settings=settings,
        db=db,
        router=router,
        ds_requests=ds_requests,
        gpt_requests=gpt_requests,
        gpt_state=gpt_state,
    )


async def test_per_scope_persistence_shared_memory_and_group_removal(tmp_path):
    env = _setup_router(
        tmp_path,
        ds_replies=["DS切回后接续"],
        gpt_sse=[
            _completed_sse('{"aim":"闲聊","task":"social","evidence":"open","needs":[]}'),
            _completed_sse("哼，群101由我GPT红莉栖接管了。"),
            _completed_sse('{"keep":true}'),
        ],
    )
    # Set group 101 to GPT, keep group 102 following default (DeepSeek).
    res = await env.router.handle(Request(800, 201, "private", 201, "#gpt group 101 gpt"))
    assert "群 101 已设置为 GPT" in res
    assert env.router.chat.backends.resolve(ConversationScope(800, "group", 101)) == "gpt"
    assert env.router.chat.backends.resolve(ConversationScope(800, "group", 102)) == "deepseek"

    # Rebuild Router to verify SQLite persistence across restarts.
    rebuilt = Router(env.settings, env.db, llm=env.router.llm)
    rebuilt.chat.gpt_llm = env.router.chat.gpt_llm
    rebuilt.chat.backup_search = SimpleNamespace(audit=AsyncMock(side_effect=AssertionError("no redundant audit")))

    draft101 = await rebuilt.handle(
        Request(800, 202, "group", 101, "你好呀", message_id=1),
        send=AsyncMock(return_value={"message_id": "2001"}),
    )
    assert env.gpt_requests and "牧濑红莉栖" in env.gpt_requests[1]["instructions"]
    row = env.db.connect().execute("SELECT metrics FROM chat_deliveries WHERE id=?", (draft101.id,)).fetchone()
    assert json.loads(row[0])["chat_backend"] == "gpt"

    # Switch group 101 back to DeepSeek; verify conversation history is shared.
    await rebuilt.handle(Request(800, 201, "private", 201, "#gpt group 101 default"))
    env.settings.group_chat_thinking = "disabled"
    env.settings.refine_enabled = False
    reply_ds = await rebuilt.chat.reply(ConversationScope(800, "group", 101), 202, "乙", "刚才说到哪了")
    assert "DS切回后接续" in reply_ds
    assert "群101由我GPT红莉栖接管了" in str(env.ds_requests[0])

    # Removing group clears its backend override.
    await rebuilt.handle(Request(800, 201, "private", 201, "#gpt group 101 gpt"))
    assert rebuilt.chat.backends.group_override(101) == "gpt"
    await rebuilt.handle(Request(800, 201, "private", 201, "#group remove 101"))
    assert rebuilt.chat.backends.group_override(101) is None


async def test_gpt_primary_multimodal_no_vision_override_and_no_web_search_when_forbidden(tmp_path):
    env = _setup_router(
        tmp_path,
        gpt_sse=[
            _completed_sse("这只是普通的测试图啦，别瞎折腾。"),
            _completed_sse("既然不让联网，我就不搜，直说吧。"),
        ],
    )
    env.settings.private_chat_thinking = "disabled"
    env.settings.refine_enabled = False
    await env.router.handle(Request(800, 201, "private", 201, "#gpt on"))

    # Image goes directly to GPT as input_image without bailian vision_model override.
    b64 = base64.b64encode(PNG_1X1).decode("ascii")
    env.router.chat.media.prepare = AsyncMock(
        return_value=PreparedMedia(
            images=({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},),
        )
    )
    img_reply = await env.router.handle(
        Request(800, 201, "private", 201, "看看这张图", attachments=(MediaRef("image", "f1"),))
    )
    assert "测试图" in img_reply
    assert env.gpt_requests[0]["model"] == "gpt-6.3-astra"
    assert any(
        part.get("type") == "input_image"
        for item in env.gpt_requests[0]["input"]
        for part in (item.get("content") or ())
        if isinstance(part, dict)
    )

    # Network forbidden must NOT attach web_search tool.
    no_net = await env.router.handle(Request(800, 201, "private", 201, "别联网，直接聊一聊"))
    assert "不搜" in no_net
    assert "tools" not in env.gpt_requests[1]
    assert not env.ds_requests


async def test_gpt_management_commands_and_group_oneshot(tmp_path):
    env = _setup_router(
        tmp_path,
        ds_replies=["默认DeepSeek回复"],
        gpt_sse=[
            _completed_sse("单次GPT回复，不影响群默认。"),
            _completed_sse("附图单次GPT也生效了。"),
        ],
    )
    env.settings.group_chat_thinking = "disabled"
    env.settings.private_chat_thinking = "disabled"
    env.settings.refine_enabled = False

    # Owner management commands
    models_out = await env.router.handle(Request(800, 201, "private", 201, "#gpt models"))
    assert "gpt-6.3-astra" in models_out and "gpt-6.3-mini" in models_out
    assert "gpt-6.3-mini" in await env.router.handle(Request(800, 201, "private", 201, "#gpt model gpt-6.3-mini"))
    assert env.gpt_state["model"] == "gpt-6.3-mini"

    # Web bridge enabled warning on #gpt on
    env.router.web.set_enabled(True)
    on_msg = await env.router.handle(Request(800, 201, "private", 201, "#gpt on"))
    assert "网页通道已开启" in on_msg and "#web off" in on_msg
    env.router.web.set_enabled(False)

    # #status shows backend details
    status_out = await env.router.handle(Request(800, 201, "private", 201, "#status"))
    assert "聊天默认后端：DeepSeek" in status_out
    assert "私聊通道：模型 API（GPT / gpt-6.3-mini）" in status_out
    assert "GPT 授权：已连接（gpt-6.3-mini）" in status_out

    # Group peer cannot run management subcommands
    denied = await env.router.handle(Request(800, 202, "group", 101, "#gpt on", addressed=False))
    assert "仅供主人在私聊中使用" in denied

    # Group peer CAN send one-shot #gpt <question> without @bot and without changing group default
    oneshot = await env.router.handle(Request(800, 202, "group", 101, "#gpt 帮我解释一下", addressed=False))
    assert "单次GPT回复" in oneshot
    assert env.gpt_requests[-1]["model"] == "gpt-6.3-mini"
    assert env.router.chat.backends.resolve(ConversationScope(800, "group", 101)) == "deepseek"

    # Normal @bot in group 101 still uses DeepSeek
    normal = await env.router.handle(Request(800, 202, "group", 101, "普通提问", addressed=True))
    assert "默认DeepSeek回复" in normal

    # One-shot #gpt + image works even when #web on is active for owner
    env.router.web.set_enabled(True)
    b64 = base64.b64encode(PNG_1X1).decode("ascii")
    env.router.chat.media.prepare = AsyncMock(
        return_value=PreparedMedia(
            images=({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},),
        )
    )
    img_oneshot = await env.router.handle(
        Request(800, 201, "private", 201, "#gpt", attachments=(MediaRef("image", "f2"),))
    )
    assert "附图单次GPT" in img_oneshot
    env.router.web.set_enabled(False)

    # Unapproved group & blacklisted user blocked
    assert await env.router.handle(Request(800, 202, "group", 999, "#gpt 越权群", addressed=False)) is None
    env.router.blacklist.add(202, 101)
    assert await env.router.handle(Request(800, 202, "group", 101, "#gpt 黑名单", addressed=False)) is None

    # Feature toggle #feature gpt off blocks one-shot, while #gpt status remains accessible
    assert "已关闭" in await env.router.handle(Request(800, 201, "private", 201, "#feature gpt off"))
    assert "已关闭" in await env.router.handle(Request(800, 201, "private", 201, "#gpt 测试关闭"))
    assert "GPT 聊天功能：已关闭" in await env.router.handle(Request(800, 201, "private", 201, "#gpt status"))

    # Help shows #gpt info
    assert "#gpt" in await env.router.handle(Request(800, 201, "private", 201, "-help"))
    assert "#gpt status" in await env.router.handle(Request(800, 201, "private", 201, "-help gpt"))


async def test_gpt_unconnected_returns_friendly_message(tmp_path):
    env = _setup_router(tmp_path, connected=False)
    env.settings.private_chat_thinking = "disabled"
    env.settings.refine_enabled = False
    reply = await env.router.handle(Request(800, 201, "private", 201, "#gpt 试试看"))
    assert "尚未完成授权" in reply


async def test_group_summary_compaction_prefers_deepseek_when_configured(tmp_path):
    env = _setup_router(
        tmp_path,
        ds_replies=["压缩后的摘要内容"],
        gpt_sse=[_completed_sse("最新一轮GPT回复")],
    )
    env.settings.chat_keep_turns = 1
    env.settings.group_chat_thinking = "disabled"
    env.settings.refine_enabled = False
    scope = ConversationScope(800, "group", 101)
    env.router.chat.backends.set_group(101, "gpt")
    # Seed 1 prior turn so adding 1 more triggers compaction (> 2 messages).
    with env.db.transaction() as conn:
        conn.execute(
            "INSERT INTO conversations VALUES(?,?,?,?)",
            (
                scope.key,
                "",
                json.dumps(
                    [
                        {"role": "user", "content": GroupLine(202, "乙", "旧消息").envelope()},
                        {"role": "assistant", "content": "旧回复", "reply_to_speaker_id": 202, "reply_to_speaker_name": "乙"},
                    ],
                    ensure_ascii=False,
                ),
                1.0,
            ),
        )
    reply = await env.router.chat.reply(scope, 202, "乙", "新问题")
    assert "最新一轮GPT回复" in reply
    assert len(env.gpt_requests) == 1
    assert len(env.ds_requests) == 1
