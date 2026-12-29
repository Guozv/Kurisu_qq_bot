"""Real routing and preview IPC with synthetic group history and external services."""

import asyncio
import json
from contextlib import closing
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr

from apps.qqbot.router import Request
from packages.core import personal_delivery, post_preview, shared_posts, xhs_content, xhs_reader
from packages.core.share_cards import extract_share_cards
from test_admin_management import env as env

POST = "https://www.xiaohongshu.com/discovery/item/" + "a" * 24
SIGNED = POST + "?app_platform=qq&xsec_source=share&xsec_token=SYNTHETIC_SECRET&share_id=TRACK"
OTHER = POST.replace("a" * 24, "b" * 24)
DATA = {
    "status": "ok",
    "title": "花期",
    "author": "小花",
    "published": "2026-01-10",
    "text": "花开到第二周，正文独有内容",
    "comments": [
        dict(text="哪里买种子？", author=False, reply=False),
        dict(text="这是朋友送的种子", author=True, reply=True),
    ],
    "images": [],
    "truncated": False,
    "video": False,
}


def msg(i, url=SIGNED, group=101, sender=202):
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
        news = dict(title="花期", desc="第一周看到……", jumpUrl=url, tag="小红书")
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
def setup(env, monkeypatch):
    s = env.s
    s.onebot_access_token = SecretStr("synthetic")
    s.chatgpt_chat_enabled = True
    s.group_context_max_chars = 1000
    personal_delivery.install(s, env.db)
    r = env.router
    r.chat.gpt_llm = AsyncMock(configured=True)
    r.chat.gpt_llm.complete_message.return_value = {"content": "作者分享了花期，评论在讨论种子。"}
    r.chat.llm = AsyncMock(configured=True)
    r.chat.llm.complete.return_value = "原帖讲了花期。"
    r.chat.backends.set_group(101, "gpt")
    env.public = AsyncMock(return_value={"status": "login"})
    env.logged = AsyncMock(return_value=DATA)
    monkeypatch.setattr(xhs_content, "read_public", env.public)
    monkeypatch.setattr(xhs_reader, "read", env.logged)
    env.rows = [msg(15), msg(16, None), msg(17, None), msg(18, None)]
    env.qq = AsyncMock(return_value={"messages": env.rows})
    r.group_history.napcat.call = env.qq
    return env


def enable(e):
    xhs_reader.bind(e.s, e.db, "f" * 32, 0)
    return xhs_reader.accept(e.s, e.db, 1, None, expected_groups=["101", "102"])


@pytest.mark.parametrize("backend", ["gpt", "deepseek"])
async def test_recent_signed_post_survives_text_clipping_does_not_leak(setup, backend):
    e = setup
    r = e.router
    enable(e)
    r.chat.backends.set_group(101, backend)
    send = AsyncMock(return_value={"message_id": 5678})
    result = await r.handle(req(), send=send)
    assert result.state == "sent" and "花期" in result.text and "1 条评论、1 条回复" in result.text
    assert e.public.await_count == e.logged.await_count == 1
    link = e.logged.await_args.args[3]
    assert "SYNTHETIC_SECRET" in link and "TRACK" not in link
    selected, other = (
        (r.chat.gpt_llm.complete_message, r.chat.llm.complete)
        if backend == "gpt"
        else (r.chat.llm.complete, r.chat.gpt_llm.complete_message)
    )
    other.assert_not_awaited()
    content = str(selected.await_args.args[0])
    assert (
        "正文独有内容" in content
        and "朋友送的种子" in content
        and "SYNTHETIC_SECRET" not in content
        and "旁白" not in content
    )
    assert "tools" not in selected.await_args.kwargs
    assert "SYNTHETIC_SECRET" not in str(send.await_args)
    with closing(e.db.connect()) as c:
        history = c.execute("SELECT messages FROM conversations WHERE scope='800:group:101'").fetchone()[0]
        assert all(x not in history for x in ("SYNTHETIC_SECRET", "朋友送的种子", "正文独有内容"))
    assert xhs_reader.status(e.s, e.db)["metrics"]["101"]["successes"] == 1


@pytest.mark.parametrize("mode", ["unaccepted", "off", "no_at", "removed", "unbound"])
async def test_login_requires_explicit_grant(setup, mode):
    e = setup
    if mode == "unaccepted":
        xhs_reader.bind(e.s, e.db, "f" * 32, 0)
    elif mode != "unbound":
        enable(e)
    if mode == "off":
        xhs_reader.accept(e.s, e.db, 2, ["102"])
    if mode == "removed":
        e.router.set_group_access(101, False)
        e.router.set_group_access(101, True)
    ask = req()
    ask.explicit_at = mode != "no_at"
    answer = await e.router.handle(ask)
    assert "卡片" in answer and "截图" in answer and "登录" in answer
    e.public.assert_awaited_once()
    e.logged.assert_not_awaited()
    e.router.chat.gpt_llm.complete_message.assert_not_awaited()


@pytest.mark.parametrize(
    "mode", ["foreign", "reset", "member_reset", "future", "ambiguous", "wrong_quote", "offline", "disabled"]
)
async def test_refuse_unsafe_selection_and_network(setup, mode):
    e = setup
    enable(e)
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
    e.public.assert_not_awaited()
    e.logged.assert_not_awaited()


@pytest.mark.parametrize("mode", ["current", "text", "quote", "nearest"])
async def test_which_post(setup, mode):
    e = setup
    enable(e)
    ask = req()
    if mode == "current":
        raw = msg(1)["message"]
        ask.share_cards = extract_share_cards(raw)
        shared_posts.prepare_incoming(ask, raw)
        assert "SYNTHETIC_SECRET" not in repr(ask)
    if mode == "text":
        ask.text += " " + SIGNED
        shared_posts.prepare_incoming(ask, [dict(type="text", data=dict(text=ask.text))])
        assert "SYNTHETIC_SECRET" not in ask.text
    if mode == "quote":
        ask.reply_message_id = 5
        e.qq.return_value = msg(5)
    if mode == "nearest":
        e.rows[0] = msg(15, OTHER)
        e.rows[-1] = msg(18)
    assert "花期" in await e.router.handle(ask)
    assert e.logged.await_args.args[3].startswith(POST)


async def test_revocation_while_fetching(setup):
    e = setup
    enable(e)

    async def change(*args, **kw):
        xhs_reader.revoke(e.s, e.db, 2)
        return DATA

    e.logged.side_effect = change
    send = AsyncMock()
    assert not await e.router.handle(req(), send=send)
    send.assert_not_awaited()
    e.router.chat.gpt_llm.complete_message.assert_not_awaited()


async def test_admin_preview_real_ipc_no_delivery(setup, monkeypatch, tmp_path):
    e = setup
    monkeypatch.setattr(post_preview, "_socket", lambda s: tmp_path / "preview.sock")
    xhs_reader.bind(e.s, e.db, "f" * 32, 0)
    e.db.set_state(post_preview.PROBE, "800:private:900", dict(group=101, message=5, note="a" * 24))
    e.qq.return_value = msg(5)
    server = asyncio.create_task(post_preview.serve(e.router))
    try:
        for _ in range(50):
            if post_preview._socket(e.s).is_socket():
                break
            await asyncio.sleep(0.02)
        result = await xhs_reader.preview(e.s, e.db, "", 1)
        assert result["verified"] and "花期" in result["answer"]
        assert "SYNTHETIC_SECRET" not in str(result)
        other = await xhs_reader.preview(e.s, e.db, OTHER, 1)
        assert other["ok"] and not other["verified"]
        assert not xhs_reader.grant(e.s, e.db, 101)
        assert e.qq.await_args.args[0] == "get_msg" and e.qq.await_count == 1
        with closing(e.db.connect()) as c:
            assert c.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0
            assert not c.execute("SELECT 1 FROM state WHERE value LIKE '%SYNTHETIC_SECRET%'").fetchone()
    finally:
        server.cancel()
        await asyncio.gather(server, return_exceptions=True)


@pytest.mark.parametrize(
    "text",
    ["这个评论区真热闹", "帮我写读书笔记", "别人说这条链接别读", "我喜欢这个 " + SIGNED, "小红书怎么发笔记"],
)
def test_not_a_read_request(text):
    assert not shared_posts.wants(req(text), text)


@pytest.mark.parametrize("mode", ["expired", "restricted", "challenge", "unverified"])
async def test_denied_post_does_not_leak(setup, mode):
    e = setup
    enable(e)
    if mode == "expired":

        async def expired(*args, **kwargs):
            xhs_reader.expire(e.s, e.db, 2)
            return dict(status=mode)

        e.logged.side_effect = expired
    else:
        e.public.return_value = dict(DATA, status=mode)
    response = await e.router.handle(req())
    assert "截图" in response and "正文独有内容" not in response
    if mode != "expired":
        e.logged.assert_not_awaited()
    e.router.chat.gpt_llm.complete_message.assert_not_awaited()


async def test_public_url_followup_is_actually_read_without_model_tool_calls(setup):
    from packages.core.link_reader import Page

    e = setup
    e.rows[0] = msg(15, "https://example.org/post")
    e.router.link_reader.read = AsyncMock(
        return_value=Page("https://example.org/post", "花期", "正文中有独家发现。")
    )
    response = await e.router.handle(req())
    assert "花期" in response
    e.router.link_reader.read.assert_awaited_once()
    assert "独家发现" in str(e.router.chat.gpt_llm.complete_message.await_args.args)
    e.logged.assert_not_awaited()


async def test_state_revoke_race_and_public_fallback(setup):
    e = setup
    enable(e)
    with pytest.raises(ValueError):
        xhs_reader.accept(e.s, e.db, 2, None, expected_groups=["101"])
    with pytest.raises(ValueError):
        xhs_reader.revoke(e.s, e.db, 1)
    e.public.return_value = DATA
    result = await e.router.handle(req())
    assert "花期" in result
    e.logged.assert_not_awaited()
    assert xhs_reader.status(e.s, e.db)["revision"] == 2


async def test_pin_sample_keeps_only_identifiers_and_blocks_clobber(setup, monkeypatch):
    from scripts import xhs_sample

    e = setup
    e.qq.return_value = msg(5)
    monkeypatch.setattr(xhs_sample.NapCatClient, "call", e.qq)
    await xhs_sample.pin(e.s, e.db, 101, 5)
    await xhs_sample.pin(e.s, e.db, 101, 5)
    assert e.db.get_state(post_preview.PROBE, "800:private:900") == dict(group=101, message=5, note="a" * 24)
    assert xhs_reader.status(e.s, e.db)["revision"] == 1
    e.qq.return_value = msg(6, OTHER)
    with pytest.raises(ValueError):
        await xhs_sample.pin(e.s, e.db, 101, 6)
    e.router.set_group_access(101, False)
    assert not e.db.get_state(post_preview.PROBE, "800:private:900")


async def test_cross_scope_reference_loses_to_current_screenshot(setup):
    from packages.core.media import MediaRef

    e = setup
    item = req(attachments=(MediaRef("image", "synthetic"),))
    assert await shared_posts.handle(
        e.router, item, None, item.text, "gpt", defer_commit=False, forbidden=False
    ) == (False, None)
    e.qq.assert_not_awaited()
