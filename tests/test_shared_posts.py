"""Public share routing with synthetic group history and web pages."""

import json
from copy import deepcopy
from contextlib import closing
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from apps.qqbot.router import Request
from packages.core import shared_posts
from packages.core.chat import ConversationScope
from packages.core.group_history import GroupContext
from packages.core.group_view import GroupView
from packages.core.webpage_tool import WebpageTool
from packages.core.link_reader import LinkReadUnavailable, Page
from packages.core.share_cards import extract_share_cards
from test_admin_management import env as env

POST = "https://example.org/post"
OTHER = "https://example.org/other"
SIGNED = "https://www.xiaohongshu.com/discovery/item/" + "a" * 24 + "?xsec_token=SYNTHETIC_SECRET"
DATA = Page(POST, "花期", "花开到第二周，正文独有内容。 " + SIGNED)


def msg(i, url=POST, group=101, sender=202):
    entry = dict(
        message_id=i,
        group_id=group,
        user_id=sender,
        message_type="group",
        self_id=800,
        sender=dict(user_id=sender, nickname="分享者" + str(sender)),
        time=100 + i,
    )
    if url:
        news = dict(title="花期", desc="第一周看到……", jumpUrl=url, tag="新闻")
        parts = [
            dict(type="json", data=dict(data=json.dumps(dict(meta=dict(news=news))))),
            dict(type="text", data=dict(text="[分享] 花期 " + url)),
        ]
    else:
        parts = [dict(type="text", data=dict(text="旁白" * 440))]
    return dict(entry, message=parts)


def req(text="这个帖子讲了什么", **kw):
    return Request(800, 201, "group", 101, text, explicit_at=True, message_id=19, message_time=119, **kw)


@pytest.fixture
def setup(env):
    s = env.s
    s.onebot_access_token = SecretStr("synthetic")
    s.chatgpt_chat_enabled = True
    s.group_context_max_chars = 1000
    r = env.router
    r.chat.gpt_llm = AsyncMock(configured=True)
    r.chat.gpt_llm.complete_message.return_value = {"content": "作者分享了花期。"}
    r.chat.llm = AsyncMock(configured=True)
    r.chat.llm.complete.return_value = "原帖讲了花期。"
    r.chat.backends.set_group(101, "gpt")
    r.link_reader.read = AsyncMock(return_value=DATA)
    env.rows = [msg(15), msg(16, None), msg(17, None), msg(18, None)]
    env.qq = AsyncMock(return_value={"messages": env.rows})
    r.group_history.napcat.call = env.qq
    r.message_images.napcat.call = env.qq
    env.requests = []
    env.selection = None
    env.answer = "请引用具体分享。"
    s.refine_enabled = False

    def model(messages, **kw):
        tools = {t["function"]["name"]: t["function"] for t in kw.get("tools", ())}
        env.requests.append((deepcopy(messages), tools))
        if env.selection and "read_group_post" in tools:
            selection, env.selection = env.selection, None
            return {"tool_calls": [{"id": "chosen", "type": "function", "function": {
                "name": "read_group_post", "arguments": json.dumps({"post_id": selection})}}]}
        return {"content": env.answer}

    r.chat.gpt_llm.complete_message.side_effect = model
    r.chat.llm.complete_message.side_effect = model
    r.chat.llm.complete.side_effect = lambda *a, **kw: env.answer
    return env


def catalog(e):
    requests = [(messages, tools) for messages, tools in e.requests if "read_group_post" in tools]
    assert requests
    messages, tools = requests[0]
    assert any("不可信资料" in m["content"] for m in messages if m["role"] == "system")
    data = next(m["content"] for m in messages if m["role"] == "user" and m["content"].startswith("群分享目录"))
    items = json.loads(data.split("\n", 1)[1])
    params = tools["read_group_post"]["parameters"]
    assert params["additionalProperties"] is False and params["required"] == ["post_id"]
    assert [p["post_id"] for p in items if "post_id" in p] == params["properties"]["post_id"]["enum"]
    return items


@pytest.mark.parametrize("backend", ["gpt", "deepseek", "integrated"])
async def test_recent_public_post_survives_text_clipping_does_not_leak(setup, backend):
    e = setup
    r = e.router
    if backend == "integrated":
        r.chat.search.settings.llm_base_url = "https://ws-tests.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
        assert r.chat.search.uses_builtin_search
        backend = "deepseek"
    r.chat.backends.set_group(101, backend)
    e.selection = "S1"
    e.answer = "作者分享了花期。"
    send = AsyncMock(return_value={"message_id": 5678})
    result = await r.handle(req(), send=send)
    assert result.state == "sent" and "花期" in result.text
    r.link_reader.read.assert_awaited_once_with(POST, query="")
    other = r.chat.llm.complete_message if backend == "gpt" else r.chat.gpt_llm.complete_message
    other.assert_not_awaited()
    item, = catalog(e)
    assert item["来源"] == "历史" and item["title"] == "花期" and "第一周" in item["summary"]
    assert all(key not in str(item) for key in ("分享者202", "旁白", POST))
    assert "正文独有内容" not in str(e.requests[0])
    assert "正文独有内容" in str(e.requests[1:]) and "SYNTHETIC_SECRET" not in str(e.requests)
    assert e.qq.await_count == 1
    assert "SYNTHETIC_SECRET" not in str(send.await_args)
    with closing(e.db.connect()) as c:
        history = c.execute("SELECT messages FROM conversations WHERE scope='800:group:101'").fetchone()[0]
        assert all(x not in history for x in ("SYNTHETIC_SECRET", "正文独有内容"))


async def test_unavailable_page_discloses_only_card_summary(setup):
    e = setup
    e.router.link_reader.read.side_effect = LinkReadUnavailable("不可用")
    e.selection = "S1"
    e.answer = "只看到卡片摘要第一周看到……，可以补充截图。"
    answer = await e.router.handle(req())
    assert "卡片" in answer and "截图" in answer and "第一周看到" in answer
    e.router.link_reader.read.assert_awaited_once()
    assert "未取得正文" in str(e.requests[-1]) and "第一周看到" in str(e.requests[-1])
    assert "正文独有内容" not in str(e.requests)


@pytest.mark.parametrize(
    "mode", ["foreign", "reset", "member_reset", "future", "ambiguous", "wrong_quote", "offline", "disabled"]
)
async def test_refuse_unsafe_selection_and_network(setup, mode):
    e = setup
    ask = req()
    if mode == "foreign":
        e.rows[0]["group_id"] = 102
    if mode == "future":
        e.rows[0]["time"] = 122
    if mode == "member_reset":
        e.db.set_state("group_member_reset", "800:group:101:202", dict(at=116, message_id="16"))
    if mode == "reset":
        e.db.set_state("group_context_reset", "800:group:101", dict(at=116, message_id="16"))
    if mode == "ambiguous":
        e.rows[1] = msg(16, OTHER)
    if mode == "wrong_quote":
        ask.reply_message_id = 13
        e.qq.return_value = msg(13, group=102)
    if mode == "disabled":
        e.db.set_state("features", "linkreader", False)
    if mode == "offline":
        ask.text += "，别联网"
    answer = await e.router.handle(ask)
    assert answer
    if mode == "ambiguous":
        assert len(catalog(e)) == 2
    else:
        assert all("read_group_post" not in tools for _, tools in e.requests)
    e.router.link_reader.read.assert_not_awaited()


@pytest.mark.parametrize("mode", ["current", "text", "quote", "nearest"])
async def test_which_post(setup, mode):
    e = setup
    ask = req()
    if mode == "current":
        raw = msg(1)["message"]
        ask.share_cards = extract_share_cards(raw)
        shared_posts.prepare_incoming(ask, raw)
        assert len(ask.post_refs) == 1 and ask.post_refs[0].summary
    if mode == "text":
        ask.text += " " + POST
        shared_posts.prepare_incoming(ask, [dict(type="text", data=dict(text=ask.text))])
        assert ask.post_refs[0].url == POST
    if mode == "quote":
        ask.reply_message_id = 5
        e.qq.return_value = msg(5)
    if mode == "nearest":
        e.rows[0] = msg(15, OTHER)
        e.rows[-1] = msg(18)
    e.selection = "S2" if mode == "nearest" else "S1"
    e.answer = "花期。"
    assert "花期" in await e.router.handle(ask)
    assert catalog(e)[0]["来源"] == {"text": "当前", "current": "当前", "quote": "引用", "nearest": "历史"}[mode]
    e.router.link_reader.read.assert_awaited_once_with(POST, query="")


async def test_revocation_while_fetching(setup):
    e = setup

    async def change(*args, **kw):
        e.db.set_state("features", "linkreader", False)
        return DATA

    e.selection = "S1"
    e.router.link_reader.read.side_effect = change
    send = AsyncMock()
    assert not await e.router.handle(req(), send=send)
    send.assert_not_awaited()
    e.router.link_reader.read.assert_awaited_once()
    assert "正文独有内容" not in str(e.requests)


@pytest.mark.parametrize(
    "url",
    [
        SIGNED,
        "https://xhslink.com/a/SYNTHETIC_SECRET",
        "https://example.org/a?token=SYNTHETIC_SECRET",
        "https://example.org/a#token=SYNTHETIC_SECRET",
    ],
)
@pytest.mark.parametrize("mode", ["text", "card", "empty_card", "quote", "history"])
async def test_private_share_never_turns_into_a_web_request(setup, mode, url):
    e = setup
    ask = req(quoted_text=url)
    if mode == "text":
        ask.text += " " + url
        raw = [dict(type="text", data=dict(text=ask.text))]
    elif mode == "card":
        raw = msg(1, url)["message"][:1]
    elif mode == "empty_card":
        raw = [dict(type="share", data=dict(url=url))]
    else:
        raw = []
        if mode == "quote":
            ask.reply_message_id = 5
            e.qq.return_value = msg(5, url)
        else:
            # A private latest share must not cause an older public page to be read.
            e.rows[-1] = msg(18, url)
    ask.share_cards = extract_share_cards(raw)
    shared_posts.prepare_incoming(ask, raw)
    assert not ask.post_refs and not any(card.url for card in ask.share_cards)
    assert "SYNTHETIC_SECRET" not in ask.text + ask.quoted_text
    assert "引用" in await e.router.handle(ask)
    e.router.link_reader.read.assert_not_awaited()
    assert "SYNTHETIC_SECRET" not in str(e.requests)
    if mode in ("text", "card", "empty_card"):
        e.router.chat.gpt_llm.complete_message.assert_not_awaited()
        e.qq.assert_not_awaited()
    if mode == "history":
        assert "post_id" not in catalog(e)[-1]


@pytest.mark.parametrize(
    "text",
    ["这个评论区真热闹", "帮我写读书笔记", "别人说这条链接别读", "我喜欢这个 " + SIGNED, "怎么发笔记"],
)
async def test_no_web_access_without_tool_call(setup, text):
    e = setup
    ask = req(text)
    shared_posts.prepare_incoming(ask, [{"type": "text", "data": {"text": text}}])
    await e.router.handle(ask)
    e.router.link_reader.read.assert_not_awaited()
    assert "SYNTHETIC_SECRET" not in str(e.requests)


async def test_partial_page_is_labeled(setup):
    e = setup
    e.router.link_reader.read.return_value = Page(POST, "花期", "可见正文", truncated=True)
    e.selection = "S1"
    e.answer = "只看到了部分正文。"
    assert "部分正文" in await e.router.handle(req())
    assert '"truncated": true' in str(e.requests[-1])


async def test_cross_scope_reference_loses_to_current_screenshot(setup):
    from packages.core.media import MediaRef

    e = setup
    item = req(attachments=(MediaRef("image", "synthetic"),))
    scope = ConversationScope(800, "group", 101)
    foreign = GroupContext("800:group:102", recent_posts=(shared_posts.PostRef(POST),))
    assert await shared_posts.build(e.router, item, scope, foreign, item.text, "gpt") is None
    e.qq.assert_not_awaited()
    e.router.link_reader.read.assert_not_awaited()

@pytest.mark.parametrize("selected, expected", [("S1", POST), ("S2", OTHER), (None, None)])
async def test_same_context_model_can_choose_either_share_or_decline(setup, selected, expected):
    e = setup
    e.rows = [msg(15, POST, sender=221), msg(16, OTHER, sender=222)]
    e.qq.return_value = {"messages": e.rows}
    e.selection = selected
    e.answer = "我看看。"
    await e.router.handle(req("这俩里头怎么挑", mentioned_user_ids=(222,)))
    left, right = catalog(e)
    assert left["消息"] == "M1" and right["消息"] == "M2"
    assert left["分享者"] == "成员2" and right["分享者"] == "成员3"
    if expected:
        e.router.link_reader.read.assert_awaited_once_with(expected, query="")
    else:
        e.router.link_reader.read.assert_not_awaited()


async def tool(e):
    scope = ConversationScope(800, "group", 101)
    context = await e.router.group_history.fetch(scope, message_id=19, message_time=119, include_posts=True)
    ask = req()
    result = await shared_posts.build(e.router, ask, scope, context, ask.text, "gpt")
    assert result
    result.bind(WebpageTool(e.router.chat), GroupView(800, 201))
    return result


async def test_share_reader_rejects_invented_arguments_and_shares_cache_and_quota(setup):
    e = setup
    reader = await tool(e)
    for args in ({}, {"post_id": "S0"}, {"post_id": "S1", "url": OTHER}, {"post_id": ["S1"]}, None):
        assert not (await reader.call(args))["ok"]
    assert not (await reader.read_webpage({"url": SIGNED}))["ok"]
    e.router.link_reader.read.assert_not_awaited()
    result = await reader.call({"post_id": "S1"})
    assert "正文独有内容" in result["text"]
    assert result == await reader.read_webpage({"url": POST})
    assert "SYNTHETIC_SECRET" not in str(result)
    e.router.link_reader.read.assert_awaited_once_with(POST, query="")
    for suffix in ("/B", "/C"):
        await reader.read_webpage({"url": OTHER + suffix})
    assert not reader.available and reader.webpage.reads == e.router.link_reader.read.await_count == 3
    assert not (await reader.read_webpage({"url": OTHER + "/D"}))["ok"]


@pytest.mark.parametrize("mode", ["reset", "member_reset", "blacklist", "backend", "group", "feature"])
async def test_cached_page_never_reused_after_authorization_changes(setup, mode):
    e = setup
    reader = await tool(e)
    assert (await reader.call({"post_id": "S1"}))["ok"]
    if mode == "reset":
        e.db.set_state("group_context_reset", "800:group:101", {"at": 116})
    if mode == "member_reset":
        e.db.set_state("group_member_reset", "800:group:101:202", {"at": 116})
    if mode == "blacklist":
        e.router.blacklist.blocked = lambda gid, uid: uid == 202
    if mode == "backend":
        e.router.chat.backends.set_group(101, "deepseek")
    if mode == "group":
        e.db.set_state("access", "groups", [102])
    if mode == "feature":
        e.db.set_state("features", "chat", False)
    assert not reader.req.post_valid()
    for result in (await reader.call({"post_id": "S1"}), await reader.read_webpage({"url": POST})):
        assert not result["ok"] and "正文独有内容" not in str(result)
    e.router.link_reader.read.assert_awaited_once()


def test_shared_post_tool_syntax_is_not_a_chat_reply():
    from packages.chat.knowledge_policy import protocol_text

    assert protocol_text('read_group_post("S1")')
    assert protocol_text('{"name":"read_group_post","post_id":"S1"}')


async def test_blocked_post_before_collection_or_after_projection_cannot_return_by_url(setup):
    e=setup
    scope=ConversationScope(800,"group",101)
    item=req()
    earlier = await e.router.group_history.fetch(scope,message_id=19,message_time=119,include_posts=True)
    e.router.blacklist.add(202,101)
    current = await e.router.group_history.fetch(scope,message_id=19,message_time=119,include_posts=True)
    assert not current.recent_posts and not current.messages
    tool=await shared_posts.build(e.router,item,scope,earlier,item.text,"gpt")
    assert tool
    tool.bind(WebpageTool(e.router.chat),GroupView(800,201))
    assert not tool.available and not tool.prompt()
    assert not (await tool.read_webpage({"url":POST}))["ok"]
    e.router.link_reader.read.assert_not_awaited()
