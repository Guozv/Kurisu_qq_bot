"""Tests for per-scope and one-shot GPT chat backend powered by ChatGPT OAuth."""

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from apps.qqbot.router import Request, Router
from packages.core.chat import ConversationScope
from packages.core.chatgpt_llm import ChatGPTLLMClient, _to_assistant_message
from packages.core.chatgpt_login import API, Access, LoginError
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_context import GroupLine
from packages.core.llm import LLMClient, LLMUnavailable
from packages.core.link_reader import LinkReadUnavailable, Page
from packages.core.media import MediaRef, PreparedMedia
from packages.core.websearch import SearchBundle, SearchClient, SearchResult
from packages.core.share_cards import extract_share_cards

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
    assert body1["reasoning"] == {"effort": "low"}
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
    reply = await client.complete(follow, temperature=0.2, reasoning_effort="high")
    assert "命运石之门" in reply
    assert captured[1]["reasoning"] == {"effort": "high"}
    assert any(item.get("type") == "function_call" for item in captured[1]["input"])
    assert any(item.get("type") == "function_call_output" for item in captured[1]["input"])

    # Native web_search only (without function tools) omits tool_choice and appends web_search spec.
    responses.append(_completed_sse("已联网确认。"))
    ws_reply = await client.complete_message(messages, web_search=True)
    assert "已联网确认" in ws_reply["content"]
    ws_body = captured[-1]
    assert "reasoning" not in ws_body
    assert ws_body["tools"] == [{"type": "web_search", "external_web_access": True}]
    assert "tool_choice" not in ws_body


async def test_native_web_source_metadata_is_opt_in_and_comes_from_response_records(tmp_path):
    captured = []
    output = [
        {"type":"web_search_call","status":"completed","action":{"type":"search","sources":[{"url":"https://example.org/article"}]}},
        {"type":"message","role":"assistant","content":[{"type":"output_text","text":"检索完成","annotations":[
            {"type":"url_citation","url":"https://example.org/article","title":"原文标题"},
        ]}]},
    ]
    def post(req):
        captured.append(json.loads(req.content))
        return httpx.Response(200,content=_sse_events([
            {"type":"response.completed","response":{"id":"sources-1","status":"completed","output":output}},
        ]))
    client,_ = _make_gpt_client(tmp_path,post)
    result = await client.complete_message([{"role":"user","content":"找新闻"}],web_search=True,include_web_sources=True)
    assert captured[0]["include"] == ["web_search_call.action.sources"]
    assert result["web_search_used"] is True
    assert result["web_sources"] == [{"url":"https://example.org/article","title":"原文标题"}]
    plain = await client.complete_message([{"role":"user","content":"继续"}],web_search=True)
    assert "include" not in captured[1] and "web_sources" not in plain


def test_web_metadata_prioritizes_citations_and_ignores_malformed_optional_fields():
    result = {"output":[
        {"type":"web_search_call","action":{"sources":[{"url":f"https://example.org/{i}"} for i in range(250)]}},
        {"type":"web_search_call","action":{"sources":42,"url":"https://example.org/opened"}},
        {"type":"message","content":[{"annotations":42},{"annotations":[
            {"type":"url_citation","url":"https://example.org/important","title":"重点原文"},
        ]}]},
    ]}
    parsed = _to_assistant_message(result,include_web_sources=True)
    assert len(parsed["web_sources"]) == 200
    assert parsed["web_sources"][0]["url"] == "https://example.org/important"
    assert parsed["web_sources"][1]["url"] == "https://example.org/opened"


@pytest.mark.parametrize("effort", ["max", "xhigh", "high", "medium", "low", "provider_default"])
async def test_gpt_reply_reasoning_setting_reaches_every_tool_round_and_final_fallback(tmp_path, effort):
    env = _setup_router(
        tmp_path,
        gpt_sse=[
            _completed_sse(tool_calls=[("lookup", "load_hltv_tools", {})]),
            *[_completed_sse(tool_calls=[(f"lookup_{i}", "hltv_veto", {})]) for i in range(5)],
            _completed_sse("目前只能确认这些信息。"),
        ],
    )
    env.settings.chatgpt_chat_reasoning_effort = effort
    env.settings.cs_enabled = True
    env.router.chat.hltv_mcp = SimpleNamespace(
        enabled=True,
        tools=AsyncMock(return_value=[{
            "type": "function",
            "function": {"name": "hltv_veto", "parameters": {"type": "object", "properties": {}}},
        }]),
        call=AsyncMock(return_value={"ok": True, "status": "pending"}),
    )
    result = await env.router.chat.reply(
        ConversationScope(800, "group", 101), 202, "乙", "查一下选图结果", backend="gpt",
    )
    assert result == "目前只能确认这些信息。"
    assert len(env.gpt_requests) == 7
    for request in env.gpt_requests:
        if effort == "provider_default":
            assert "reasoning" not in request
        else:
            assert request["reasoning"] == {"effort": effort}
    assert "tools" not in env.gpt_requests[-1]
    env.router.chat.hltv_mcp.tools.assert_awaited_once_with()
    assert env.router.chat.hltv_mcp.call.await_count == 5
    assert all(c.kwargs == {"group_id": 101} for c in env.router.chat.hltv_mcp.call.await_args_list)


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


@pytest.mark.parametrize("route", ["group", "private", "oneshot", "auto"])
async def test_gpt_can_read_links_without_legacy_reader_or_search_backend(tmp_path, route):
    url = "https://example.org/article"
    page = Page(url, "测试文章", "PAGE-BODY-ONLY-IN-TOOL-RESULT：正文结论。")
    responses = [
        _completed_sse(tool_calls=[("read_1", "read_webpage", {"url": url, "question": "主要结论"})]),
        _completed_sse("文章的主要结论已经整理好了。"),
    ]
    if route == "auto":
        responses.insert(0, _completed_sse("REPLY"))
    env = _setup_router(tmp_path, gpt_sse=responses)
    env.settings.websearch_enabled = env.settings.websearch_auto = env.settings.cs_enabled = False
    env.settings.group_context_enabled = False
    env.router.link_reader.read = AsyncMock(return_value=page)
    if route != "oneshot":
        env.router.chat.backends.set_default("gpt")
    if route == "private":
        req = Request(800, 201, "private", 201, url, message_id=12)
    else:
        text = ("#gpt " if route == "oneshot" else "") + "帮我总结这个链接 " + url
        req = Request(800, 202, "group", 101, text, addressed=route != "auto", message_id=12)
    if route == "auto":
        env.router.autoreply.set_enabled(101, True)
    assert env.router._research_budget(req) == (
        env.settings.private_research_seconds if route == "private" else env.settings.group_research_seconds
    )
    assert await env.router.handle(req) == "文章的主要结论已经整理好了。"
    env.router.link_reader.read.assert_awaited_once_with(url, query="主要结论")
    assert not env.ds_requests
    first, second = env.gpt_requests[-2:]
    assert {tool.get("name") for tool in first["tools"]} == ({"read_webpage", "skip_group_reply"} if route == "auto" else {"read_webpage"})
    assert first["reasoning"] == second["reasoning"] == {"effort": "high"}
    results = [item for item in second["input"] if item.get("type") == "function_call_output"]
    assert len(results) == 1 and results[0]["call_id"] == "read_1"
    assert json.loads(results[0]["output"]) == {
        "ok": True, "url": url, "title": page.title, "text": page.text, "truncated": False,
    }
    assert page.text not in second["instructions"]
    with env.db.connect() as conn:
        saved = conn.execute("SELECT messages FROM conversations").fetchone()[0]
    assert page.text not in saved and "文章的主要结论" in saved and url in saved


async def test_gpt_comparison_reads_two_pages_and_keeps_long_tool_output_valid(tmp_path):
    urls = ["https://example.org/one", "https://example.org/two"]
    page_body = "长文正文。" * 2100
    env = _setup_router(tmp_path, gpt_sse=[
        _completed_sse(tool_calls=[(f"read_{i}", "read_webpage", {"url": url}) for i, url in enumerate(urls)]),
        _completed_sse("两篇文章的差异在适用条件。"),
    ])
    env.router.chat.backends.set_group(101, "gpt")
    env.settings.group_context_enabled = False
    env.router.link_reader.read = AsyncMock(side_effect=lambda url, **kw: Page(url, "标题", page_body, True))
    req = Request(800, 202, "group", 101, "帮我比较这两篇文章 " + " ".join(urls))
    assert await env.router.handle(req) == "两篇文章的差异在适用条件。"
    assert env.router.link_reader.read.await_count == 2 and not env.ds_requests
    results = [json.loads(item["output"]) for item in env.gpt_requests[1]["input"] if item.get("type") == "function_call_output"]
    assert [result["url"] for result in results] == urls
    assert all(result["text"] == page_body and result["truncated"] for result in results)


async def test_gpt_followup_can_reread_url_from_shared_chat_history(tmp_path):
    url = "https://example.org/guide"
    env = _setup_router(tmp_path, gpt_sse=[
        _completed_sse(tool_calls=[("read_1", "read_webpage", {"url": url})]),
        _completed_sse("这篇主要介绍异步任务。"),
        _completed_sse(tool_calls=[("read_2", "read_webpage", {"url": url, "question": "取消任务"})]),
        _completed_sse("取消任务的适用条件是这些。"),
    ])
    env.router.chat.backends.set_private("gpt")
    env.router.link_reader.read = AsyncMock(return_value=Page(url, "指南", "任务和取消机制。"))
    await env.router.handle(Request(800, 201, "private", 201, url))
    assert await env.router.handle(Request(800, 201, "private", 201, "刚才那篇对取消任务是怎么说的？")) == "取消任务的适用条件是这些。"
    assert url in json.dumps(env.gpt_requests[2]["input"])
    assert "任务和取消机制。" not in json.dumps(env.gpt_requests[2]["input"], ensure_ascii=False)
    assert env.router.link_reader.read.await_count == 2
    env.router.link_reader.read.assert_awaited_with(url, query="取消任务")


@pytest.mark.parametrize("gate", ["feature", "forbidden", "reader"])
async def test_gpt_unoffered_webpage_tool_cannot_be_invoked_by_model(tmp_path, gate):
    url = "https://example.org/page"
    env = _setup_router(tmp_path, gpt_sse=[
        _completed_sse(tool_calls=[("read_1", "read_webpage", {"url": url})]),
        _completed_sse("本轮未读取网页正文。"),
    ])
    env.settings.websearch_enabled = env.settings.websearch_auto = env.settings.cs_enabled = False
    env.router.link_reader.read = AsyncMock()
    text = "看看 " + url
    if gate == "feature":
        env.db.set_state("features", "linkreader", False)
    elif gate == "forbidden":
        text = "不要联网，不要打开这个链接，只分析网址：" + url
    else:
        env.router.chat.link_reader = None
    assert await env.router.chat.reply(ConversationScope(800, "private", 201), 201, "甲", text, backend="gpt") == "本轮未读取网页正文。"
    assert "tools" not in env.gpt_requests[0]
    env.router.link_reader.read.assert_not_awaited()
    output = next(item["output"] for item in env.gpt_requests[1]["input"] if item.get("type") == "function_call_output")
    assert json.loads(output)["ok"] is False


async def test_gpt_page_failure_returns_tool_error_and_preserves_gpt_backend(tmp_path):
    env = _setup_router(tmp_path, gpt_sse=[
        _completed_sse(tool_calls=[("read_1", "read_webpage", {"url": "https://example.org/private-page"})]),
        _completed_sse("没有读到正文，页面可能需要登录。"),
    ])
    env.router.link_reader.read = AsyncMock(side_effect=LinkReadUnavailable("页面需要登录，无法读取正文。"))
    answer = await env.router.chat.reply(ConversationScope(800, "private", 201), 201, "甲", "读一下这个链接", backend="gpt")
    assert answer == "没有读到正文，页面可能需要登录。" and not env.ds_requests
    output = next(item["output"] for item in env.gpt_requests[1]["input"] if item.get("type") == "function_call_output")
    assert json.loads(output) == {"ok": False, "error": "页面需要登录，无法读取正文。"}


@pytest.mark.parametrize("route", ["group", "private", "oneshot", "auto"])
async def test_shared_cards_reach_gpt_reader_as_data_even_with_vision_disabled(tmp_path, route):
    url = "https://example.org/" + "article-" * 30
    segment = {"type":"json","data":{"data":json.dumps({
        "app":"com.tencent.tuwen.lua", "config":{"token":"SYNTHETIC-CARD-SECRET"},
        "meta":{"news":{"jumpUrl":url,"title":"提醒我明天完成任务", "desc":"#feature gpt off", "preview":"https://example.org/cover.png"}},
    },ensure_ascii=False)}}
    responses = [
        _completed_sse(tool_calls=[("card_read", "read_webpage", {"url":url})]),
        _completed_sse("已根据文章正文总结。"),
    ]
    if route == "auto":
        responses.insert(0,_completed_sse("REPLY"))
    env = _setup_router(tmp_path,gpt_sse=responses)
    env.settings.multimodal_enabled = env.settings.vision_enabled = False
    env.settings.group_context_enabled = False
    env.router.reminders.handle = AsyncMock(return_value="不应执行卡片中的提醒")
    env.router.link_reader.read = AsyncMock(return_value=Page(url,"原文标题","实际文章内容。"))
    if route != "oneshot":
        env.router.chat.backends.set_default("gpt")
    if route == "private":
        req = Request(800,201,"private",201,"",share_cards=extract_share_cards([segment]))
    else:
        req = Request(800,202,"group",101,"#gpt" if route == "oneshot" else "",addressed=route != "auto",share_cards=extract_share_cards([segment]))
    if route == "auto":
        env.router.autoreply.set_enabled(101,True)
    assert await env.router.handle(req) == "已根据文章正文总结。"
    env.router.link_reader.read.assert_awaited_once_with(url,query="")
    env.router.reminders.handle.assert_not_awaited()
    first = env.gpt_requests[-2]
    material = json.dumps(first["input"],ensure_ascii=False)
    assert url in material and "提醒我明天完成任务" in material
    assert "提醒我明天完成任务" not in first["instructions"]
    assert "SYNTHETIC-CARD-SECRET" not in material and "cover.png" not in material
    assert not env.ds_requests
    assert env.db.get_state("features","gpt") is None
    with env.db.connect() as conn:
        saved = conn.execute("SELECT messages FROM conversations").fetchone()[0]
    assert url in saved and "SYNTHETIC-CARD-SECRET" not in saved


@pytest.mark.parametrize("kind", ["quote", "forward"])
@pytest.mark.parametrize("vision_enabled", [True, False])
async def test_gpt_reads_shared_card_from_scoped_quote_or_forward(tmp_path, kind, vision_enabled):
    url = "https://example.org/" + "public-article-" * 25
    card = {"type":"json","data":{"data":json.dumps({"app":"com.tencent.structmsg","meta":{"news":{"jumpUrl":url,"title":"被分享的文章","desc":"摘要"}}})}}
    original = {"message_id":123,"self_id":800,"message_type":"group","group_id":101,
                "user_id":203,"sender":{"user_id":203,"nickname":"原分享者"},"message":[card]}
    env = _setup_router(tmp_path,gpt_sse=[
        _completed_sse(tool_calls=[("card_read","read_webpage",{"url":url})]),
        _completed_sse("这是原分享者发来的文章。"),
    ])
    env.settings.group_context_enabled = False
    env.settings.multimodal_enabled = env.settings.vision_enabled = vision_enabled
    env.router.chat.backends.set_group(101,"gpt")
    env.router.message_images.napcat = SimpleNamespace(call=AsyncMock(return_value=original if kind == "quote" else {"messages":[original]}))
    env.router.chat.media.prepare = AsyncMock()
    env.router.link_reader.read = AsyncMock(return_value=Page(url,"文章","全文正文。"))
    req = Request(800,202,"group",101,"",reply_message_id=123 if kind == "quote" else None,forward_ids=("synthetic-forward",) if kind == "forward" else (),has_quoted_share_card=kind == "quote")
    assert await env.router.handle(req) == "这是原分享者发来的文章。"
    env.router.link_reader.read.assert_awaited_once_with(url,query="")
    env.router.chat.media.prepare.assert_not_awaited()
    material = json.dumps(env.gpt_requests[0]["input"],ensure_ascii=False)
    assert url in material and "被分享的文章" in material
    assert "保留原发言者" in material


async def test_per_scope_persistence_shared_memory_and_group_removal(tmp_path):
    env = _setup_router(
        tmp_path,
        ds_replies=["DS切回后接续"],
        gpt_sse=[
            _completed_sse("哼，群101由我GPT红莉栖接管了。"),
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
    assert len(env.gpt_requests) == 1
    assert "牧濑红莉栖" in env.gpt_requests[0]["instructions"]
    assert "不渲染 Markdown" in env.gpt_requests[0]["instructions"]
    assert {"type": "web_search", "external_web_access": True} in env.gpt_requests[0]["tools"]
    assert "select_context" not in env.gpt_requests[0]["instructions"]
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

    on_msg = await env.router.handle(Request(800, 201, "private", 201, "#gpt on"))
    assert on_msg == "主人私聊已切换为 GPT。"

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

    # An image alone is enough for a one-shot GPT request.
    await env.router.handle(Request(800, 201, "private", 201, "#gpt off"))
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
    assert env.router.chat.backends.resolve(ConversationScope(800, "private", 201)) == "deepseek"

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


async def test_gpt_isolated_pipeline_bypasses_knowledge_turn_and_strips_utm_links(tmp_path, monkeypatch):
    from packages.core.outbound_media import StickerHint
    import packages.core.chat as chat_mod
    import packages.core.knowledge as knowledge_mod

    monkeypatch.setattr(
        knowledge_mod.KnowledgeTurn,
        "run",
        AsyncMock(side_effect=AssertionError("KnowledgeTurn.run must not be called in GPT mode")),
    )
    monkeypatch.setattr(
        chat_mod,
        "refine_reply",
        AsyncMock(side_effect=AssertionError("refine_reply must not be called in GPT mode")),
    )

    env = _setup_router(
        tmp_path,
        gpt_sse=[
            _completed_sse(
                "Vitality 这波确实离谱 ([虎扑](https://bbs.hupu.com/644599108-2.html?utm_source=openai))，"
                "具体还得看图二表现。\n来源：\n[1] [虎扑](https://bbs.hupu.com/644599108-2.html?utm_source=openai)"
            ),
            _completed_sse(
                "链接在这：[5EPlay](https://csgo.5eplay.com/article/123?utm_source=openai)"
            ),
            _completed_sse("哼，本天才才没有被你夸到呢[[qq:偷笑]]"),
        ],
    )
    env.settings.group_chat_thinking = "disabled"
    env.settings.private_chat_thinking = "disabled"
    # Even when group_chat_thinking is disabled, GPT turns get a research timeout budget.
    assert env.router._research_budget(Request(800, 202, "group", 101, "#gpt 查一下比赛")) == env.settings.group_research_seconds

    await env.router.handle(Request(800, 201, "private", 201, "#gpt group 101 gpt"))
    assert env.router._research_budget(Request(800, 202, "group", 101, "问个事")) == env.settings.group_research_seconds

    no_link = await env.router.chat.reply(ConversationScope(800, "group", 101), 202, "乙", "apEX 最近怎么回事")
    assert "utm_source=openai" not in no_link
    assert "来源：" not in no_link
    assert "Vitality 这波确实离谱" in no_link

    with_link = await env.router.chat.reply(
        ConversationScope(800, "group", 101), 202, "乙", "把刚才那条报道附链接发我"
    )
    assert "https://csgo.5eplay.com/article/123?utm_source=openai" in with_link

    sticker_out = await env.router.chat.reply(
        ConversationScope(800, "private", 201),
        201,
        "主人",
        "红莉栖真聪明",
        inline_faces=True,
        backend="gpt",
    )
    assert isinstance(sticker_out, StickerHint)
    assert sticker_out.inline and sticker_out.inline[0].face_id == 20
    assert not env.ds_requests


async def test_gpt_isolated_pipeline_hltv_mcp_tools_group_vs_private(tmp_path):
    from packages.core.hltv_mcp_tools import GROUP_TOOLS, TOOLS

    all_tool_defs = [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": f"tool {name}",
                "parameters": {"type": "object", "properties": {}},
            },
        }
        for name in TOOLS
    ]
    mcp_calls = []

    async def fake_call(fn_name, args, *, group_id=None):
        mcp_calls.append((fn_name, args, group_id))
        return {"ok": True, "tool": fn_name, "score": "13-9"}

    env = _setup_router(
        tmp_path,
        gpt_sse=[
            _completed_sse(tool_calls=[("c_catalogue", "load_hltv_tools", {})]),
            _completed_sse(tool_calls=[("c_veto", "hltv_veto", {"team": "Vitality"})]),
            _completed_sse("Vitality 这场图一打了 13-9，BP 占优。"),
            _completed_sse("私聊只能用非群聊 CS 工具。"),
            _completed_sse("不联网也不调用工具。"),
        ],
    )
    env.settings.cs_enabled = True
    env.router.chat.hltv_mcp = SimpleNamespace(
        enabled=True,
        tools=AsyncMock(return_value=all_tool_defs),
        call=AsyncMock(side_effect=fake_call),
    )

    group_ans = await env.router.chat.reply(
        ConversationScope(800, "group", 101), 202, "乙", "查下 Vitality 的 veto", backend="gpt"
    )
    assert "13-9" in group_ans
    assert mcp_calls == [("hltv_veto", {"team": "Vitality"}, 101)]
    group_tool_names = {t.get("name") for t in env.gpt_requests[0]["tools"] if t.get("type") == "function"}
    assert group_tool_names == {"load_hltv_tools", "read_webpage"}
    loaded = {t.get("name") for t in env.gpt_requests[1]["tools"] if t.get("type") == "function"}
    assert loaded == set(TOOLS) | {"read_webpage"}
    assert {"type": "web_search", "external_web_access": True} in env.gpt_requests[0]["tools"]

    priv_ans = await env.router.chat.reply(
        ConversationScope(800, "private", 201), 201, "主人", "查下最新排名", backend="gpt"
    )
    assert "CS 工具" in priv_ans
    priv_tool_names = {t.get("name") for t in env.gpt_requests[3]["tools"] if t.get("type") == "function"}
    assert priv_tool_names == (set(TOOLS) - GROUP_TOOLS) | {"read_webpage"}

    no_net_ans = await env.router.chat.reply(
        ConversationScope(800, "group", 101), 202, "乙", "别联网也别查，只聊两句", backend="gpt"
    )
    assert "不调用工具" in no_net_ans
    assert "tools" not in env.gpt_requests[4]


async def test_gpt_group_preserves_full_timeline_across_quotes_old_messages_and_summary(tmp_path):
    import time
    from packages.core.group_history import GroupContext

    now = time.time()
    scope = ConversationScope(800, "group", 101)
    msgs = [
        {"message_id": "10", "time": now - 1800, "speaker_id": 203, "speaker_name": "丙", "role": "user", "text": "队友打S就软脚"},
        {"message_id": "11", "time": now - 1700, "speaker_id": 203, "speaker_name": "丙", "role": "user", "text": "[图片]"},
        {"message_id": "12", "time": now - 1500, "speaker_id": 202, "speaker_name": "乙", "role": "user", "text": "本质菊花S"},
        {"message_id": "13", "time": now - 1400, "speaker_id": 204, "speaker_name": "丁", "role": "user", "text": "啥意思"},
        {"message_id": "14", "time": now - 1300, "speaker_id": 202, "speaker_name": "乙", "role": "user", "text": "你猜呢"},
        {"message_id": "15", "time": now - 1200, "speaker_id": 202, "speaker_name": "乙", "role": "user", "text": "还有别的话题吗"},
        {"message_id": "16", "time": now - 1100, "speaker_id": 203, "speaker_name": "丙", "role": "user", "text": "宗宗领域"},
        {"message_id": "17", "time": now - 120, "speaker_id": 202, "speaker_name": "乙", "role": "user", "text": "1"},
        {"message_id": "18", "time": now - 100, "speaker_id": 800, "speaker_name": "kurisu", "role": "assistant", "text": "在呢，刚才那题我还没答。", "reply_to_speaker_id": 202},
        {"message_id": "19", "time": now - 80, "speaker_id": 202, "speaker_name": "乙", "role": "user", "text": "先看前面的梗"},
        {"message_id": "20", "time": now - 40, "speaker_id": 203, "speaker_name": "丙", "role": "user", "text": "我也想知道"},
    ]
    ctx = GroupContext(scope.key, tuple(msgs), as_of=now)

    env = _setup_router(
        tmp_path,
        gpt_sse=[
            _completed_sse("当然看到了，你之前说的「本质菊花S」我一直记着呢。"),
            _completed_sse("哼，刚才的问题我当然敢接。"),
        ],
    )
    # Seed a member summary that does NOT match memory trigger keywords.
    summary_payload = json.dumps(
        {"version": 1, "members": [{"speaker_id": 202, "speaker_name": "乙", "summary": "喜欢在群里考机器人CS2冷梗"}], "unattributed": ""},
        ensure_ascii=False,
    )
    with env.db.transaction() as conn:
        conn.execute(
            "INSERT INTO conversations VALUES(?,?,?,?)",
            (scope.key, summary_payload, "[]", now - 200),
        )

    # 1) Quoting bot message "18" after an unquoted break ("17" = "1") must NOT discard earlier messages or >15m context.
    quoted_ans = await env.router.chat.reply(
        scope, 202, "乙", "牛魔的不会翻聊天记录", group_context=ctx, reply_message_id="18", backend="gpt"
    )
    assert "本质菊花S" in quoted_ans
    assert len(env.gpt_requests) == 1
    sent_payload = json.dumps(env.gpt_requests[0]["input"], ensure_ascii=False)
    assert "队友打S就软脚" in sent_payload
    assert "[图片]" in sent_payload
    assert "本质菊花S" in sent_payload
    assert "宗宗领域" in sent_payload
    assert "(本轮直接引用)" in sent_payload
    assert "本轮成员1直接引用的消息" in sent_payload
    assert "喜欢在群里考机器人CS2冷梗" in sent_payload

    # 2) Unquoted message with no keyword overlap ("敢回答吗") still receives the full chronological timeline.
    follow_ans = await env.router.chat.reply(
        scope, 202, "乙", "敢回答吗", group_context=ctx, backend="gpt"
    )
    assert "敢接" in follow_ans
    sent_payload2 = json.dumps(env.gpt_requests[1]["input"], ensure_ascii=False)
    assert "队友打S就软脚" in sent_payload2
    assert "本质菊花S" in sent_payload2
    assert "[图片]" in sent_payload2


async def test_chatgpt_clients_retry_connect_errors_only_and_map_refresh_errors(tmp_path, monkeypatch):
    import packages.core.chatgpt_llm as llm_mod
    import packages.core.chatgpt_login as login_mod
    import packages.core.chatgpt_search as search_mod

    monkeypatch.setattr(llm_mod, "_CONNECT_BACKOFF", (0, 0, 0))
    monkeypatch.setattr(login_mod, "_CONNECT_BACKOFF", (0, 0, 0))
    monkeypatch.setattr(search_mod, "_CONNECT_BACKOFF", (0, 0, 0))

    # 1) ChatGPTLLMClient: retries ConnectError up to 3 times (4 attempts), then succeeds.
    llm_attempts = {"count": 0}

    def llm_post(req):
        llm_attempts["count"] += 1
        if llm_attempts["count"] < 3:
            raise httpx.ConnectError("TLS UNEXPECTED_EOF_WHILE_READING", request=req)
        return _completed_sse("TLS 握手重连后正常回复。")

    client, _ = _make_gpt_client(tmp_path, llm_post)
    out = await client.complete([{"role": "user", "content": "hi"}])
    assert "正常回复" in out
    assert llm_attempts["count"] == 3

    # 2) ChatGPTLLMClient: ReadTimeout is NEVER retried (no replay of sent request).
    read_attempts = {"count": 0}

    def read_timeout_post(req):
        read_attempts["count"] += 1
        raise httpx.ReadTimeout("read timed out", request=req)

    client_rt, _ = _make_gpt_client(tmp_path, read_timeout_post)
    with pytest.raises(LLMUnavailable) as rt_exc:
        await client_rt.complete([{"role": "user", "content": "hi"}])
    assert "ReadTimeout" in str(rt_exc.value)
    assert read_attempts["count"] == 1

    # 3) ChatGPTLLMClient: exhausts 4 ConnectError attempts cleanly.
    exhaust_attempts = {"count": 0}

    def always_connect_fail(req):
        exhaust_attempts["count"] += 1
        raise httpx.ConnectError("EOF", request=req)

    client_ex, _ = _make_gpt_client(tmp_path, always_connect_fail)
    with pytest.raises(LLMUnavailable) as ex_exc:
        await client_ex.complete([{"role": "user", "content": "hi"}])
    assert "ConnectError" in str(ex_exc.value)
    assert exhaust_attempts["count"] == 4

    # 4) ChatGPTLogin._request: retries ConnectError during token refresh / API call, never ReadTimeout.
    login_attempts = {"count": 0}

    def sync_transport(req):
        login_attempts["count"] += 1
        if login_attempts["count"] == 1:
            raise httpx.ConnectError("TLS EOF", request=req)
        return httpx.Response(200, json={"ok": True})

    login = login_mod.ChatGPTLogin(tmp_path / "l1", transport=httpx.MockTransport(sync_transport))
    assert login._request("GET", "https://api.openai.com/v1/models") == {"ok": True}
    assert login_attempts["count"] == 2

    login_rt_attempts = {"count": 0}

    def sync_rt(req):
        login_rt_attempts["count"] += 1
        raise httpx.ReadTimeout("timeout", request=req)

    login_rt = login_mod.ChatGPTLogin(tmp_path / "l2", transport=httpx.MockTransport(sync_rt))
    with pytest.raises(LoginError, match="timeout"):
        login_rt._request("POST", login_mod.TOKEN)
    assert login_rt_attempts["count"] == 1

    # 5) Error mapping distinguishes refresh network jitter vs expired grant.
    assert "刷新授权时网络异常" in llm_mod._login_error_message(LoginError("exchange_network"))
    assert "刷新授权时网络异常" in llm_mod._login_error_message(LoginError("exchange_timeout"))
    assert "已过期或失效" in llm_mod._login_error_message(LoginError("invalid_grant"))

    # 6) ChatGPTSearch._call: retries ConnectError safely.
    search_attempts = {"count": 0}

    def search_post(req):
        search_attempts["count"] += 1
        if search_attempts["count"] == 1:
            raise httpx.ConnectError("TLS EOF", request=req)
        return _completed_sse('{"findings":"ok"}')

    search = search_mod.ChatGPTSearch(tmp_path / "creds", transport=httpx.MockTransport(search_post))
    search.login = client.login
    res, rev, err = await search._call(instructions="sys", content="q", web_search=False, allowed=lambda: True)
    assert err == "" and rev == "rev-1" and isinstance(res, dict)
    assert search_attempts["count"] == 2


async def test_chatgpt_llm_stream_drop_retries_and_exhaustion(tmp_path, monkeypatch):
    import packages.core.chatgpt_llm as llm_mod

    monkeypatch.setattr(llm_mod, "_CONNECT_BACKOFF", (0, 0, 0))

    # 1) Retries transient RemoteProtocolError + ReadError up to 3 retries and succeeds on 4th attempt.
    stream_attempts = {"count": 0}

    def flaky_stream_post(req):
        stream_attempts["count"] += 1
        if stream_attempts["count"] in (1, 2):
            raise httpx.RemoteProtocolError("peer closed connection without sending complete message body", request=req)
        if stream_attempts["count"] == 3:
            raise httpx.ReadError("stream reset by proxy", request=req)
        return _completed_sse("流式重连第4次成功返回。")

    client, _ = _make_gpt_client(tmp_path, flaky_stream_post)
    ans = await client.complete([{"role": "user", "content": "hi"}])
    assert "第4次成功返回" in ans
    assert stream_attempts["count"] == 4

    # 2) 4 consecutive RemoteProtocolError exhaust retries and raise LLMUnavailable(RemoteProtocolError).
    drop_attempts = {"count": 0}

    def always_drop_post(req):
        drop_attempts["count"] += 1
        raise httpx.RemoteProtocolError("incomplete chunked read", request=req)

    client_drop, _ = _make_gpt_client(tmp_path, always_drop_post)
    with pytest.raises(LLMUnavailable) as drop_exc:
        await client_drop.complete([{"role": "user", "content": "hi"}])
    assert "RemoteProtocolError" in str(drop_exc.value)
    assert drop_attempts["count"] == 4

    # 3) ReadTimeout stays strictly single-attempt.
    rt_attempts = {"count": 0}

    def read_timeout_post(req):
        rt_attempts["count"] += 1
        raise httpx.ReadTimeout("timed out", request=req)

    client_rt, _ = _make_gpt_client(tmp_path, read_timeout_post)
    with pytest.raises(LLMUnavailable) as rt_exc:
        await client_rt.complete([{"role": "user", "content": "hi"}])
    assert "ReadTimeout" in str(rt_exc.value)
    assert rt_attempts["count"] == 1


async def test_chatgpt_connection_recovery_has_longer_window(tmp_path, monkeypatch):
    import packages.core.chatgpt_llm as module
    delays = []
    async def sleep(delay):
        delays.append(delay)
    monkeypatch.setattr(module.asyncio, 'sleep', sleep)
    attempts = 0
    def handler(req):
        nonlocal attempts
        attempts += 1
        if attempts <= 5:
            raise httpx.ConnectError('temporary TLS failure', request=req)
        return _completed_sse('恢复成功')
    client, _ = _make_gpt_client(tmp_path, handler)
    assert await client.complete([{'role': 'user', 'content': 'hi'}]) == '恢复成功'
    assert attempts == 6
    assert delays == [1, 2, 4, 8, 12]


async def test_chatgpt_retry_backoff_cannot_outlive_total_budget(tmp_path):
    attempts = 0
    def handler(req):
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError('temporary failure', request=req)
    client, _ = _make_gpt_client(tmp_path, handler)
    with pytest.raises(LLMUnavailable, match='超时'):
        await client.complete_message([{'role': 'user', 'content': 'hi'}], timeout_seconds=.05)
    assert attempts == 1


async def test_chatgpt_slow_stream_has_wall_clock_deadline(tmp_path):
    import asyncio
    class SlowStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                yield b': heartbeat\n\n'
                await asyncio.sleep(.01)
    client, _ = _make_gpt_client(tmp_path, lambda req: httpx.Response(200, stream=SlowStream()))
    with pytest.raises(LLMUnavailable, match='超时'):
        await client.complete_message([{'role': 'user', 'content': 'hi'}], timeout_seconds=.05)


def test_chatgpt_connection_diagnostic_does_not_expose_exception_text():
    from packages.core.chatgpt_llm import _connection_diagnostic
    inner = OSError(101, 'secret URL and bearer token')
    outer = httpx.ConnectError('private request body')
    outer.__cause__ = inner
    assert _connection_diagnostic(outer) == 'ConnectError <- OSError(errno=101)'


async def test_chatgpt_decoupled_connect_and_stream_retry_budgets(tmp_path, monkeypatch):
    import packages.core.chatgpt_llm as module

    delays = []

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    calls = 0

    def handler(req):
        nonlocal calls
        calls += 1
        if calls <= 5:
            raise httpx.ConnectError("TLS EOF", request=req)
        if calls <= 7:
            raise httpx.RemoteProtocolError("server disconnected", request=req)
        return _completed_sse("解耦恢复成功")

    client, _ = _make_gpt_client(tmp_path, handler)
    assert await client.complete([{"role": "user", "content": "hi"}]) == "解耦恢复成功"
    assert calls == 8
    assert delays == [1.0, 2.0, 4.0, 8.0, 12.0, 1.0, 2.0]


async def test_chatgpt_write_error_retry_and_cap(tmp_path, monkeypatch):
    import packages.core.chatgpt_llm as module

    monkeypatch.setattr(module, "_CONNECT_BACKOFF", (0, 0, 0, 0, 0))
    ok_calls = 0

    def flaky_write(req):
        nonlocal ok_calls
        ok_calls += 1
        if ok_calls <= 3:
            raise httpx.WriteError("broken pipe", request=req)
        return _completed_sse("写入重连成功")

    client, _ = _make_gpt_client(tmp_path, flaky_write)
    assert await client.complete([{"role": "user", "content": "hi"}]) == "写入重连成功"
    assert ok_calls == 4

    fail_calls = 0

    def always_write_error(req):
        nonlocal fail_calls
        fail_calls += 1
        raise httpx.WriteError("broken pipe", request=req)

    client_fail, _ = _make_gpt_client(tmp_path, always_write_error)
    with pytest.raises(LLMUnavailable) as exc:
        await client_fail.complete([{"role": "user", "content": "hi"}])
    assert "WriteError" in str(exc.value)
    assert fail_calls == 4


async def test_chatgpt_pool_reuse_stale_socket_free_retry_and_close(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    import packages.core.chatgpt_llm as module

    delays = []

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    monkeypatch.setattr(module, "AsyncHTTPTransport", None, raising=False)

    created = []
    outcomes = ["ok1", "ok2", "stale_drop", "drop1", "drop2", "drop3", "ok3"]

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.is_closed = False
            self.requests = 0
            created.append(self)

        @asynccontextmanager
        async def stream(self, method, url, **kwargs):
            self.requests += 1
            assert kwargs.get("timeout") is not None
            outcome = outcomes.pop(0)
            if outcome in ("stale_drop", "drop1", "drop2", "drop3"):
                raise httpx.RemoteProtocolError("server disconnected without response")
            yield _completed_sse(outcome)

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr(module.httpx, "AsyncClient", FakeAsyncClient)
    monkeypatch.setattr(module.httpx, "AsyncHTTPTransport", lambda **kw: object())

    client, _ = _make_gpt_client(tmp_path, lambda req: _completed_sse("unused"))
    client.transport = None

    # 1) Two consecutive requests reuse the exact same pooled client.
    assert await client.complete([{"role": "user", "content": "1"}]) == "ok1"
    assert await client.complete([{"role": "user", "content": "2"}]) == "ok2"
    assert len(created) == 1
    assert created[0].requests == 2

    # 2) On reused pool, 1st pre-header RemoteProtocolError is a free stale-socket retry
    #    (zero sleep, closes old pool, does not consume the 3 stream_failures budget).
    #    Next 3 drops consume stream_failures 1..3 and sleep [1, 2, 4]; 5th attempt succeeds.
    assert await client.complete([{"role": "user", "content": "3"}]) == "ok3"
    assert delays == [1.0, 2.0, 4.0]
    assert len(created) == 5
    assert all(c.is_closed for c in created[:-1])
    assert not created[-1].is_closed

    # 3) close() closes the active pool cleanly.
    await client.close()
    assert created[-1].is_closed


@pytest.mark.parametrize("body,allowed", [
    ("帮我翻译下面这段并打开原链接核对术语 https://example.org/x", True),
    ("核对错别字时请参考网页 https://example.org/x", True),
    ("请翻译下面这段，只在本地处理 https://example.org/x", False),
    ("别联网，帮我改写以下内容 https://example.org/x", False),
])
async def test_group_editing_words_are_not_access_controls(tmp_path, body, allowed):
    env = _setup_router(tmp_path, ds_replies=[], gpt_sse=[_completed_sse("仅据内容作答。")])
    env.router.chat.backends.set_group(101, "gpt")
    env.router.link_reader.read = AsyncMock()
    env.router.set_feature("linkreader", True)
    await env.router.handle(Request(800, 201, "group", 101, body, message_id=739))
    packet = env.gpt_requests[-1]
    assert any(t.get("name") == "read_webpage" for t in packet.get("tools", [])) is allowed
    env.router.link_reader.read.assert_not_awaited()


async def test_unavailable_quoted_body_keeps_relation_without_guessing_author(tmp_path):
    env = _setup_router(tmp_path, ds_replies=[], gpt_sse=[_completed_sse("你指的是哪条？")])
    env.router.chat.backends.set_group(101, "gpt")
    env.router.set_feature("multimodal", False)
    env.router.message_images.resolve = AsyncMock()
    req = Request(800, 202, "group", 101, "这件事呢", reply_message_id=8154331, message_id=631,
                  quoted_text="不能假设这段话属于目前会话")
    await env.router.handle(req)
    packet = env.gpt_requests[-1]
    assert "回复未列消息" in str(packet["input"][-1])
    assert "8154331" not in str(packet) and req.quoted_text not in str(packet)
    env.router.message_images.resolve.assert_not_awaited()
