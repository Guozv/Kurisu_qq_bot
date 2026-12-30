"""Public share routing with synthetic group history and web pages."""

import json
from contextlib import closing
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from apps.qqbot.router import Request
from packages.core import shared_posts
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
    return env


@pytest.mark.parametrize("backend", ["gpt", "deepseek"])
async def test_recent_public_post_survives_text_clipping_does_not_leak(setup, backend):
    e = setup
    r = e.router
    r.chat.backends.set_group(101, backend)
    send = AsyncMock(return_value={"message_id": 5678})
    result = await r.handle(req(), send=send)
    assert result.state == "sent" and "花期" in result.text
    r.link_reader.read.assert_awaited_once_with(POST, query="")
    selected, other = (
        (r.chat.gpt_llm.complete_message, r.chat.llm.complete)
        if backend == "gpt"
        else (r.chat.llm.complete, r.chat.gpt_llm.complete_message)
    )
    other.assert_not_awaited()
    content = str(selected.await_args.args[0])
    assert "正文独有内容" in content and "SYNTHETIC_SECRET" not in content and "旁白" not in content
    assert "tools" not in selected.await_args.kwargs
    assert "SYNTHETIC_SECRET" not in str(send.await_args)
    with closing(e.db.connect()) as c:
        history = c.execute("SELECT messages FROM conversations WHERE scope='800:group:101'").fetchone()[0]
        assert all(x not in history for x in ("SYNTHETIC_SECRET", "正文独有内容"))


async def test_unavailable_page_discloses_only_card_summary(setup):
    e = setup
    e.router.link_reader.read.side_effect = LinkReadUnavailable("不可用")
    answer = await e.router.handle(req())
    assert "卡片" in answer and "截图" in answer and "第一周看到" in answer
    e.router.link_reader.read.assert_awaited_once()
    e.router.chat.gpt_llm.complete_message.assert_not_awaited()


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
    assert answer and any(k in answer for k in ("引用", "关闭", "不访问", "摘要"))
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
    assert "花期" in await e.router.handle(ask)
    e.router.link_reader.read.assert_awaited_once_with(POST, query="")


async def test_revocation_while_fetching(setup):
    e = setup

    async def change(*args, **kw):
        e.db.set_state("features", "linkreader", False)
        return DATA

    e.router.link_reader.read.side_effect = change
    send = AsyncMock()
    assert not await e.router.handle(req(), send=send)
    send.assert_not_awaited()
    e.router.chat.gpt_llm.complete_message.assert_not_awaited()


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
    e.router.chat.gpt_llm.complete_message.assert_not_awaited()
    if mode in ("text", "card", "empty_card"):
        e.qq.assert_not_awaited()


@pytest.mark.parametrize(
    "text",
    ["这个评论区真热闹", "帮我写读书笔记", "别人说这条链接别读", "我喜欢这个 " + SIGNED, "怎么发笔记"],
)
def test_not_a_read_request(text):
    assert not shared_posts.wants(req(text), text)


async def test_partial_page_is_labeled(setup):
    e = setup
    e.router.link_reader.read.return_value = Page(POST, "花期", "可见正文", truncated=True)
    assert "部分正文" in await e.router.handle(req())


async def test_cross_scope_reference_loses_to_current_screenshot(setup):
    from packages.core.media import MediaRef

    e = setup
    item = req(attachments=(MediaRef("image", "synthetic"),))
    assert await shared_posts.handle(
        e.router, item, None, item.text, "gpt", defer_commit=False, forbidden=False
    ) == (False, None)
    e.qq.assert_not_awaited()
