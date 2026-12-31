"""Offline regression tests for DeepSeek-based group URL auto-summary."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.router import Request, Router
from packages.core.admin_catalog import render as render_action
from packages.core.admin_workspace import WorkspaceStore, execute as execute_operation
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.link_reader import LinkReadUnavailable, Page
from packages.core.napcat import SendRejected, SendUncertain
from packages.core.profile_memory import ProfileError
from packages.core.share_cards import ShareCard
from packages.core.url_auto_summary import (
    UrlAutoSummaryStore,
    canonical_dedupe_key,
    check_page_quality,
    domain_blocked,
    extract_auto_url,
    is_pure_link_message,
)


def _page(url="https://example.org/post", title="PyTorch 2.7", text=None):
    body = text if text is not None else (
        "PyTorch 2.7 正式发布，重点改进了编译速度、FP8 推理性能以及分布式训练的内存占用。"
        "官方基准测试显示多个主流大模型推理吞吐提升显著，同时修复了若干已知兼容性问题。"
    )
    return Page(url=url, title=title, text=body, truncated=False)


def _ds_response(title="PyTorch 2.7 发布", summary="优化编译速度并扩展 FP8 推理支持。", tags=None):
    return json.dumps(
        {
            "title": title,
            "summary": summary,
            "tags": tags if tags is not None else ["PyTorch", "AI框架", "版本发布"],
        },
        ensure_ascii=False,
    )


@pytest.fixture
def env(tmp_path):
    now = [2_000_000_000.0]
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        bot_qq=800,
        owner_qq=900,
        allowed_groups="101,102",
        onebot_access_token="synthetic",
        linkreader_enabled=True,
        url_auto_summary_enabled=True,
        autoreply_enabled=True,
        chat_enabled=True,
        group_context_enabled=True,
        sticker_enabled=False,
        cs_enabled=False,
        websearch_enabled=False,
        websearch_auto=False,
        refine_enabled=False,
    )
    db = Database(settings.database_path)
    llm = SimpleNamespace(configured=True, complete=AsyncMock(return_value=_ds_response()))
    router = Router(settings, db, llm=llm)
    router.url_auto_summary.clock = lambda: now[0]
    router.url_auto_summary.update(101, {"enabled": True, "cooldown": 30, "include_share_cards": True})
    router.link_reader = SimpleNamespace(read=AsyncMock(return_value=_page()))
    router.chat.link_reader = router.link_reader
    router.group_history = SimpleNamespace(configured=False, fetch=AsyncMock(return_value=None))
    gpt_llm = SimpleNamespace(
        configured=True,
        model="gpt-6.3-astra",
        complete=AsyncMock(side_effect=AssertionError("GPT must not be called for URL auto-summary")),
        complete_message=AsyncMock(side_effect=AssertionError("GPT must not be called for URL auto-summary")),
    )
    router.chat.gpt_llm = gpt_llm
    router.chat.backends.set_group(101, "gpt")
    return SimpleNamespace(s=settings, db=db, llm=llm, gpt_llm=gpt_llm, router=router, now=now)


def test_extract_auto_url_and_pure_link_detection():
    req = lambda text, **kw: Request(800, 201, "group", 101, text, addressed=kw.get("addressed", False), message_id=1, share_cards=kw.get("cards", ()))
    assert extract_auto_url(req("https://example.org/a。")) == "https://example.org/a"
    assert extract_auto_url(req("[文章](https://example.org/b)")) == "https://example.org/b"
    assert extract_auto_url(req("看看 https://example.org/a.png 和 https://example.org/doc")) == "https://example.org/doc"
    assert extract_auto_url(req("#读链接 https://example.org/a")) is None
    assert extract_auto_url(req("/help https://example.org/a")) is None
    assert extract_auto_url(req("不要打开 https://example.org/a")) is None
    assert extract_auto_url(req("http://127.0.0.1:8080/secret")) is None
    assert extract_auto_url(req("https://example.org/a?token=secret123")) is None
    assert extract_auto_url(req("https://example.org/a", addressed=True)) is None

    card = ShareCard(url="https://example.org/card", title="卡片")
    assert extract_auto_url(req("", cards=(card,)), include_share_cards=True) == "https://example.org/card"
    assert extract_auto_url(req("", cards=(card,)), include_share_cards=False) is None

    assert is_pure_link_message(req("https://example.org/a")) is True
    assert is_pure_link_message(req("  [标题](https://example.org/a)  ")) is True
    assert is_pure_link_message(req("", cards=(card,))) is True
    assert is_pure_link_message(req("这篇讲得不错 https://example.org/a")) is False


def test_canonical_dedupe_domain_block_and_page_quality():
    u1 = "https://example.org/post/?utm_source=qq&utm_medium=share&id=42#top"
    u2 = "https://example.org/post?id=42&spm_id_from=333.1"
    assert canonical_dedupe_key(u1) == canonical_dedupe_key(u2)
    assert domain_blocked("https://m.bilibili.com/video/BV1xx", ["bilibili.com"]) is True
    assert domain_blocked("https://notbilibili.com/x", ["bilibili.com"]) is False

    assert check_page_quality(_page()) is True
    assert check_page_quality(_page(text="太短了")) is False
    assert check_page_quality(_page(text="请先登录账号后再查看完整文章内容。" * 4)) is False
    assert check_page_quality(_page(text="Just a moment... Checking your browser before accessing. Cloudflare verify you are human.")) is False
    assert check_page_quality(_page(text="!@#$%^&*()_+=" * 10)) is False


async def test_uses_deepseek_only_quotes_without_repeating_url_and_redacts_privacy(env):
    env.llm.complete.return_value = _ds_response(
        title="**PyTorch 2.7 发布**",
        summary="联系 QQ 123456789 邮箱 a@b.com，**重点提升编译速度**。",
        tags=["#PyTorch", "AI 框架", "pytorch", "版本发布"],
    )
    sent = []

    async def send(message, **kwargs):
        sent.append((message.extract_plain_text(), kwargs))
        return {"message_id": 5001}

    req = Request(800, 123456789, "group", 101, "https://example.org/post", addressed=False, message_id=10)
    report = await env.router.handle(req, send=send)
    assert report is not None and report.state == "sent"
    assert env.llm.complete.await_count == 1
    assert env.gpt_llm.complete.await_count == 0
    assert env.gpt_llm.complete_message.await_count == 0

    body, kwargs = sent[0]
    assert kwargs["reply_message"] is True
    assert kwargs["at_sender"] is True
    assert "**" not in body
    assert "标题：PyTorch 2.7 发布" in body
    assert "概括：" in body
    assert "标签：#PyTorch #AI框架 #版本发布" in body
    # Quote reply must NOT repeat the original URL by default
    assert "https://example.org/post" not in body
    # Privacy redaction strips QQ & email
    assert "123456789" not in body
    assert "a@b.com" not in body
    assert env.router.url_auto_summary.stats(101)["sent"] == 1


async def test_works_independently_when_autoreply_and_chat_are_disabled(env):
    env.db.set_state("features", "autoreply", False)
    env.db.set_state("features", "chat", False)
    env.router.autoreply.update(101, {"enabled": False})
    req = Request(800, 201, "group", 101, "https://example.org/post", addressed=False, message_id=11)
    answer = await env.router.handle(req)
    assert answer is not None
    assert "标题：PyTorch 2.7 发布" in answer


async def test_pure_link_stops_silently_without_consuming_gpt_on_skip_or_failure(env, monkeypatch):
    env.router.autoreply.update(101, {"enabled": True, "check_interval": 5, "cooldown": 10})
    judge_mock = AsyncMock(return_value=True)
    monkeypatch.setattr("apps.qqbot.router.should_auto_reply", judge_mock)

    # 1. Unreadable pure link
    env.router.link_reader.read.side_effect = LinkReadUnavailable("无法访问")
    assert await env.router.handle(Request(800, 201, "group", 101, "https://example.org/fail", addressed=False, message_id=20)) is None
    assert judge_mock.await_count == 0
    assert env.router.url_auto_summary.stats(101)["skipped_unreadable"] == 1

    # 2. Low-quality pure link (login wall)
    env.router.link_reader.read.side_effect = None
    env.router.link_reader.read.return_value = _page(text="请先登录后查看完整内容。" * 4)
    assert await env.router.handle(Request(800, 201, "group", 101, "https://example.org/login", addressed=False, message_id=21)) is None
    assert judge_mock.await_count == 0
    assert env.llm.complete.await_count == 0
    assert env.router.url_auto_summary.stats(101)["skipped_low_quality"] == 1

    # 3. Blocked domain pure link
    env.router.url_auto_summary.update(101, {"blocked_domains": ["blocked.test"]})
    assert await env.router.handle(Request(800, 201, "group", 101, "https://sub.blocked.test/p", addressed=False, message_id=22)) is None
    assert judge_mock.await_count == 0
    assert env.router.url_auto_summary.stats(101)["skipped_blocked_domain"] == 1

    # 4. Duplicate & cooldown pure link
    env.router.link_reader.read.return_value = _page()
    assert await env.router.handle(Request(800, 201, "group", 101, "https://example.org/ok?utm_source=a", addressed=False, message_id=23)) is not None
    # Same URL with different tracking param -> duplicate
    assert await env.router.handle(Request(800, 201, "group", 101, "https://example.org/ok?utm_source=b", addressed=False, message_id=24)) is None
    assert env.router.url_auto_summary.stats(101)["skipped_duplicate"] == 1
    # Different URL inside 30s cooldown -> cooldown
    assert await env.router.handle(Request(800, 201, "group", 101, "https://example.org/other", addressed=False, message_id=25)) is None
    assert env.router.url_auto_summary.stats(101)["skipped_cooldown"] == 1
    assert judge_mock.await_count == 0
    assert env.gpt_llm.complete.await_count == 0
    assert env.gpt_llm.complete_message.await_count == 0

    # 5. Message with substantive prose + unreadable URL MAY still fall back to autoreply
    env.now[0] += 60
    env.router.link_reader.read.side_effect = LinkReadUnavailable("无法访问")
    judge_mock.return_value = False
    await env.router.handle(Request(800, 201, "group", 101, "大家看看这个新闻咋样 https://example.org/fail2", addressed=False, message_id=26))
    assert judge_mock.await_count == 1


async def test_group_concurrency_mutex_and_nonblocking_direct_chat(env):
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_read(url, **kwargs):
        started.set()
        await release.wait()
        return _page(url=url)

    env.router.link_reader.read.side_effect = slow_read
    env.router.chat.backends.set_group(101, "deepseek")
    env.llm.complete.side_effect = None
    env.router._chat_turn = AsyncMock(return_value="直接回复正常完成")

    first_task = asyncio.create_task(
        env.router.handle(Request(800, 201, "group", 101, "https://example.org/1", addressed=False, message_id=30))
    )
    await started.wait()

    # Second concurrent URL in the same group exits immediately with skipped_busy
    second_res = await env.router.handle(
        Request(800, 202, "group", 101, "https://example.org/2", addressed=False, message_id=31)
    )
    assert second_res is None
    assert env.router.url_auto_summary.stats(101)["skipped_busy"] == 1

    # Direct @bot chat in the same group completes immediately without waiting for URL lock
    direct_res = await asyncio.wait_for(
        env.router.handle(Request(800, 203, "group", 101, "你好", addressed=True, message_id=32)),
        timeout=0.5,
    )
    assert direct_res == "直接回复正常完成"

    release.set()
    first_res = await first_task
    assert first_res is not None and "标题：PyTorch 2.7 发布" in first_res


@pytest.mark.parametrize("revoke_kind", ["group_access", "feature_off", "blacklist", "block_domain"])
async def test_permission_revoked_mid_flight_aborts_send(env, revoke_kind):
    async def revoke_during_llm(messages, **kwargs):
        if revoke_kind == "group_access":
            env.router.set_group_access(101, False)
        elif revoke_kind == "feature_off":
            env.router.url_auto_summary.update(101, {"enabled": False})
        elif revoke_kind == "blacklist":
            env.router.blacklist.add(201, 101)
        elif revoke_kind == "block_domain":
            env.router.url_auto_summary.update(101, {"blocked_domains": ["example.org"]})
        return _ds_response()

    env.llm.complete.side_effect = revoke_during_llm
    sent = []

    async def send(message, **kwargs):
        sent.append(message)
        return {"message_id": 6001}

    res = await env.router.handle(
        Request(800, 201, "group", 101, "https://example.org/post", addressed=False, message_id=40),
        send=send,
    )
    assert res is None
    assert sent == []
    if revoke_kind != "group_access":
        assert env.router.url_auto_summary.stats(101)["skipped_revoked"] == 1


async def test_uncertain_delivery_sets_cooldown_and_dedupe_without_replay(env):
    async def uncertain_send(message, **kwargs):
        raise SendUncertain("timeout waiting ack")

    report = await env.router.handle(
        Request(800, 201, "group", 101, "https://example.org/u", addressed=False, message_id=50),
        send=uncertain_send,
    )
    assert report is not None and report.state == "uncertain"
    st = env.router.url_auto_summary.stats(101)
    assert st["uncertain"] == 1
    assert st["sent"] == 0

    # Immediate re-post of same URL must NOT be replayed
    res2 = await env.router.handle(
        Request(800, 202, "group", 101, "https://example.org/u", addressed=False, message_id=51),
        send=AsyncMock(return_value={"message_id": 6002}),
    )
    assert res2 is None
    assert env.router.url_auto_summary.stats(101)["skipped_duplicate"] == 1

    # Explicit rejection records send_failed and does NOT mark sent
    env.now[0] += 700
    rej_report = await env.router.handle(
        Request(800, 201, "group", 101, "https://example.org/rej", addressed=False, message_id=52),
        send=AsyncMock(side_effect=SendRejected("rejected")),
    )
    assert rej_report is not None and rej_report.state == "failed"
    assert env.router.url_auto_summary.stats(101)["send_failed"] == 1


async def test_owner_commands_catalog_and_admin_workspace_integration(env):
    # Non-owner rejected
    deny = await env.router.handle(
        Request(800, 201, "group", 101, "#读链接 自动 开启", addressed=True, message_id=60)
    )
    assert "仅供主人" in deny

    # Owner manages settings & domain blocklist
    assert "开启" in await env.router.handle(
        Request(800, 900, "private", 900, "#读链接 自动 状态", message_id=61)
    )
    assert "45 秒" in await env.router.handle(
        Request(800, 900, "private", 900, "#读链接 自动 冷却 101 45", message_id=62)
    )
    assert "关闭" in await env.router.handle(
        Request(800, 900, "private", 900, "#读链接 自动 卡片 101 off", message_id=63)
    )
    assert "bad.example" in await env.router.handle(
        Request(800, 900, "private", 900, "#读链接 自动 黑名单 101 添加 bad.example", message_id=64)
    )

    # Admin catalog render & injection guard
    _, cmd, _ = render_action("link.auto.开启", {"group": "101"})
    assert cmd == "#读链接 自动 开启 101"
    with pytest.raises(ProfileError):
        render_action("link.auto.开启", {"group": "101\n#reset"})

    # Admin Web workspace model & operation
    ws = WorkspaceStore(env.s, env.db)
    data = ws.group("101")
    assert data["url_auto_summary"]["cooldown"] == 45
    assert data["url_auto_summary"]["include_share_cards"] is False
    assert data["url_auto_summary"]["blocked_domains"] == ["bad.example"]
    assert "sent" in data["url_auto_summary_stats"]

    await execute_operation(
        env.router,
        "ui.group.url_auto_summary",
        {"group": "101", "changes": {"blocked_domains": ["new.example.org"], "cooldown": 60}},
        "op-url-1",
    )
    assert ws.group("101")["url_auto_summary"]["blocked_domains"] == ["new.example.org"]
    assert ws.group("101")["url_auto_summary"]["cooldown"] == 60
    with pytest.raises(ProfileError):
        await execute_operation(
            env.router,
            "ui.group.url_auto_summary",
            {"group": "101", "changes": {"blocked_domains": ["http://evil.com/path"]}},
            "op-url-2",
        )


async def test_p1_1_private_pdf_and_unconfigured_ds_pure_links_never_reach_gpt(env, monkeypatch):
    env.router.autoreply.update(101, {"enabled": True, "check_interval": 5, "cooldown": 10})
    env.router.autoreply.update(102, {"enabled": True, "check_interval": 5, "cooldown": 10})
    judge_mock = AsyncMock(return_value=True)
    monkeypatch.setattr("apps.qqbot.router.should_auto_reply", judge_mock)

    # Case A: pure token URL
    assert await env.router.handle(
        Request(800, 201, "group", 101, "https://example.org/a?token=SECRET_TOKEN_XYZ", addressed=False, message_id=101)
    ) is None
    # Case B: pure PDF URL
    assert await env.router.handle(
        Request(800, 201, "group", 101, "https://example.org/doc.pdf", addressed=False, message_id=102)
    ) is None
    # Case C: DeepSeek unconfigured + pure public URL
    env.llm.configured = False
    assert await env.router.handle(
        Request(800, 201, "group", 101, "https://example.org/post", addressed=False, message_id=103)
    ) is None
    # Case D: prose + private token URL -> private link must NOT reach passive auto-reply / GPT
    env.llm.configured = True
    assert await env.router.handle(
        Request(800, 201, "group", 101, "帮看看这个链接 https://example.org/x?token=SECRET_TOKEN_XYZ", addressed=False, message_id=104)
    ) is None
    assert judge_mock.await_count == 0
    assert env.gpt_llm.complete.await_count == 0
    assert env.gpt_llm.complete_message.await_count == 0
    assert env.llm.complete.await_count == 0

    # Case E: group 102 has url_auto_summary OFF -> original autoreply behavior preserved
    judge_mock.return_value = False
    await env.router.handle(
        Request(800, 201, "group", 102, "https://example.org/post", addressed=False, message_id=105)
    )
    assert judge_mock.await_count == 1


async def test_p1_2_group_commands_scoped_to_current_group_and_cooldown_parses_cleanly(env):
    # Owner in group 101 queries status -> MUST NOT leak group 102
    status_101 = await env.router.handle(
        Request(800, 900, "group", 101, "#读链接 自动 状态", addressed=True, message_id=110)
    )
    assert "101" in status_101
    assert "102" not in status_101

    # Owner in group 101 tries to modify group 102 -> rejected
    cross = await env.router.handle(
        Request(800, 900, "group", 101, "#读链接 自动 开启 102", addressed=True, message_id=111)
    )
    assert "仅支持" in cross
    assert env.router.url_auto_summary.enabled(102) is False

    # Owner in group 101 sets cooldown without repeating group ID
    cd_res = await env.router.handle(
        Request(800, 900, "group", 101, "#读链接 自动 冷却 45", addressed=True, message_id=112)
    )
    assert "45 秒" in cd_res
    assert env.router.url_auto_summary.config(101)["cooldown"] == 45

    # Owner in group 101 tries to modify group 102 cooldown -> rejected
    cross_cd = await env.router.handle(
        Request(800, 900, "group", 101, "#读链接 自动 冷却 102 45", addressed=True, message_id=113)
    )
    assert "仅支持" in cross_cd
    assert env.router.url_auto_summary.config(102)["cooldown"] == 30

    # Private owner sees both groups
    priv_status = await env.router.handle(
        Request(800, 900, "private", 900, "#读链接 自动 状态", message_id=114)
    )
    assert "101" in priv_status and "102" in priv_status


async def test_p2_1_domain_blocklist_blocks_redirect_target_before_fetching_or_llm(env, monkeypatch):
    import httpx
    from packages.core.link_reader import LinkReader

    fetched_urls = []

    def handler(request: httpx.Request):
        host = request.headers.get("host", "")
        fetched_urls.append(f"{request.url.scheme}://{host}{request.url.path}")
        if host == "short.example":
            return httpx.Response(302, headers={"location": "https://sub.blocked.test/article"})
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            text="<html><title>Blocked Target</title><body><p>" + ("这是一段足够长的公开文章正文。" * 10) + "</p></body></html>",
        )

    reader = LinkReader(env.s, transport=httpx.MockTransport(handler))

    async def fake_resolve(client, host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(reader, "_resolve", fake_resolve)
    env.router.link_reader = reader
    env.router.chat.link_reader = reader
    env.router.url_auto_summary.update(101, {"blocked_domains": ["blocked.test"]})

    res = await env.router.handle(
        Request(800, 201, "group", 101, "https://short.example/go", addressed=False, message_id=120)
    )
    assert res is None
    assert env.llm.complete.await_count == 0
    assert not any("blocked.test" in u for u in fetched_urls)
    assert env.router.url_auto_summary.stats(101)["skipped_blocked_domain"] == 1

    # Manual #读链接 is unaffected by auto-summary blocklist
    manual_res = await env.router.handle(
        Request(800, 201, "group", 101, "#读链接 https://short.example/go", addressed=True, message_id=121)
    )
    assert manual_res is not None
    assert any("blocked.test" in u for u in fetched_urls)


async def test_p2_2_share_card_toggle_rechecked_midflight_and_revoked_group_does_not_recreate_stats(env):
    # Case A: share card toggle turned off while reading
    async def turn_off_cards(url, **kwargs):
        env.router.url_auto_summary.update(101, {"include_share_cards": False})
        return _page(url=url)

    env.router.link_reader.read.side_effect = turn_off_cards
    card = ShareCard(url="https://example.org/card", title="分享卡片")
    res_a = await env.router.handle(
        Request(800, 201, "group", 101, "", addressed=False, message_id=130, share_cards=(card,))
    )
    assert res_a is None
    assert env.llm.complete.await_count == 0
    assert env.router.url_auto_summary.stats(101)["skipped_revoked"] == 1

    # Case B: group access revoked mid-fetch -> stats row MUST NOT be recreated
    env.router.url_auto_summary.update(101, {"include_share_cards": True})

    async def revoke_group(url, **kwargs):
        env.router.set_group_access(101, False)
        return _page(url=url)

    env.router.link_reader.read.side_effect = revoke_group
    res_b = await env.router.handle(
        Request(800, 201, "group", 101, "https://example.org/post", addressed=False, message_id=131)
    )
    assert res_b is None
    assert env.llm.complete.await_count == 0
    env.router.url_auto_summary.flush_stats()
    with env.db.connect() as conn:
        row = conn.execute(
            "SELECT value FROM state WHERE namespace='url_auto_summary_stats' AND key=?",
            (f"{env.s.bot_qq}:group:101",),
        ).fetchone()
    assert row is None


async def test_p2_3_tags_and_final_output_strip_emails_and_privacy(env):
    env.llm.complete.return_value = _ds_response(
        title="隐私清洗测试",
        summary="正文测试，含安全内容。",
        tags=["a@example.org", "QQ123456789", "安全标签"],
    )
    res = await env.router.handle(
        Request(800, 201, "group", 101, "https://example.org/priv", addressed=False, message_id=140)
    )
    assert res is not None
    assert "#安全标签" in res
    assert "a@example.org" not in res
    assert "123456789" not in res

    # If ALL tags become empty after privacy scrubbing -> silent None
    env.now[0] += 60
    env.llm.complete.return_value = _ds_response(
        title="全隐私标签",
        summary="正文测试。",
        tags=["a@example.org", "13812345678"],
    )
    res2 = await env.router.handle(
        Request(800, 201, "group", 101, "https://example.org/priv2", addressed=False, message_id=141)
    )
    assert res2 is None


async def test_global_concurrency_limit_video_annotation_daily_stats_and_throttled_flush(env):
    env.router.url_auto_summary.update(102, {"enabled": True, "cooldown": 30})
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_read(url, **kwargs):
        if "g101" in url:
            started.set()
            await release.wait()
        return _page(url=url)

    env.router.link_reader.read.side_effect = slow_read
    t1 = asyncio.create_task(
        env.router.handle(Request(800, 201, "group", 101, "https://example.org/g101", addressed=False, message_id=150))
    )
    await started.wait()

    # Global auto-summary semaphore(1) prevents group 102 auto-summary from crowding out manual reads
    res_102 = await env.router.handle(
        Request(800, 202, "group", 102, "https://example.org/g102", addressed=False, message_id=151)
    )
    assert res_102 is None
    assert env.router.url_auto_summary.stats(102)["skipped_busy"] == 1

    # Manual #读链接 still succeeds concurrently while auto-summary runs
    manual = await asyncio.wait_for(
        env.router.handle(Request(800, 202, "group", 102, "#读链接 https://example.org/manual", addressed=True, message_id=152)),
        timeout=0.5,
    )
    assert manual is not None
    release.set()
    await t1

    # Video URL annotates source as "根据视频简介概括"
    env.now[0] += 60
    res_vid = await env.router.handle(
        Request(800, 201, "group", 101, "https://www.bilibili.com/video/BV1xx411c7mD", addressed=False, message_id=153)
    )
    assert res_vid is not None and "根据视频简介概括" in res_vid

    # Beijing daily stats recorded and reset on next day
    st_today = env.router.url_auto_summary.stats(101)
    assert st_today["today_parsed"] == 2
    assert st_today["today_llm_calls"] == 2
    assert st_today["today_sent"] == 2
    env.now[0] += 86400
    st_next = env.router.url_auto_summary.stats(101)
    assert st_next["today_parsed"] == 0
    assert st_next["today_sent"] == 0

    # Throttled skip writes: multiple skips flush to DB via flush_stats()
    env.router.url_auto_summary.update(101, {"blocked_domains": ["spam.test"]})
    env.router.url_auto_summary.flush_stats(101)
    tx_count = 0
    orig_tx = env.db.transaction
    from contextlib import contextmanager

    @contextmanager
    def count_tx():
        nonlocal tx_count
        tx_count += 1
        with orig_tx() as conn:
            yield conn

    env.db.transaction = count_tx
    # First skip after >15s elapsed flushes immediately (tx_count=1)
    env.router.url_auto_summary.record_stat(101, "skipped_blocked_domain")
    assert tx_count == 1
    # Subsequent skips within 15s are buffered in memory (no extra SQLite write)
    env.router.url_auto_summary.record_stat(101, "skipped_blocked_domain")
    env.router.url_auto_summary.record_stat(101, "skipped_blocked_domain")
    assert tx_count == 1
    env.router.url_auto_summary.flush_stats(101)
    assert tx_count == 2
    assert env.router.url_auto_summary.stats(101)["skipped_blocked_domain"] == 3


async def test_private_links_do_not_leak_via_history_buffers_or_legacy_rows(env):
    from packages.core.autoreply import format_judge_context
    from packages.core.chat import ConversationScope
    from packages.core.group_history import GroupContext, GroupHistoryClient

    secret_url = "https://example.org/a?token=SECRET_TOKEN_999"
    public_url = "https://example.org/public/post?id=42"
    public_msg = f"看看这篇 {public_url} 写得不错"
    legacy_query = "https://example.org/legacy?access_token=LEGACY_SECRET_777"
    legacy_frag = "https://example.org/app#token=FRAG_SECRET_888"

    # Enable group context archive and profile learning for group 101
    env.db.set_state("features", "group_context_archive", True)
    env.db.set_state("features", "group_profiles", True)
    env.db.set_state("features", "group_profile_learning", True)
    env.router.chat.profiles.import_bundle({
        "groups": {
            "101": {
                "enabled": True,
                "members": [{"user_id": 201, "nickname": "甲", "aliases": [], "bio": ""}],
            }
        }
    })
    env.router.group_context_archive.clock = lambda: env.now[0]
    env.router.profile_learner.clock = lambda: env.now[0]

    # 1. Ingestion: member A sends private token URL and a normal public URL message
    req_secret = Request(800, 201, "group", 101, secret_url, nickname="甲", addressed=False, message_id=201, message_time=env.now[0])
    req_public = Request(800, 201, "group", 101, public_msg, nickname="甲", addressed=False, message_id=202, message_time=env.now[0] + 1)
    env.router.group_context_archive.offer(req_secret)
    env.router.group_context_archive.offer(req_public)
    env.router.profile_learner.offer(req_secret)
    env.router.profile_learner.offer(req_public)

    with env.db.connect() as conn:
        buf_texts = [r[0] for r in conn.execute("SELECT text FROM group_context_buffer WHERE gid=101").fetchall()]
        inbox_texts = [r[0] for r in conn.execute("SELECT text FROM profile_inbox WHERE gid=101").fetchall()]
    assert any(public_url in t and "写得不错" in t for t in buf_texts)
    assert all("SECRET_TOKEN_999" not in t for t in buf_texts)
    assert any(public_url in t and "写得不错" in t for t in inbox_texts)
    assert all("SECRET_TOKEN_999" not in t for t in inbox_texts)

    # 2. GroupHistoryClient.fetch() strips private link while preserving public URL and prose
    scope = ConversationScope(800, "group", 101)
    raw_history = [
        {
            "self_id": 800,
            "message_type": "group",
            "group_id": 101,
            "message_id": 201,
            "user_id": 201,
            "time": int(env.now[0]),
            "sender": {"user_id": 201, "nickname": "甲"},
            "message": [{"type": "text", "data": {"text": secret_url}}],
        },
        {
            "self_id": 800,
            "message_type": "group",
            "group_id": 101,
            "message_id": 202,
            "user_id": 201,
            "time": int(env.now[0] + 1),
            "sender": {"user_id": 201, "nickname": "甲"},
            "message": [{"type": "text", "data": {"text": public_msg}}],
        },
    ]
    fake_napcat = SimpleNamespace(call=AsyncMock(return_value={"messages": raw_history}))
    history_settings = env.s.model_copy(update={"napcat_http_url": "http://127.0.0.1:3000"})
    history_client = GroupHistoryClient(history_settings, env.db, napcat=fake_napcat, clock=lambda: env.now[0])
    ctx = await history_client.fetch(scope, message_id=203, message_time=env.now[0] + 2)
    assert fake_napcat.call.await_count >= 1
    joined_ctx = "\n".join(m["text"] for m in ctx.messages)
    assert "SECRET_TOKEN_999" not in joined_ctx
    assert public_url in joined_ctx and "写得不错" in joined_ctx

    # 3. Member B follows up with normal chat -> GPT payload must not contain secret token
    captured_gpt_prompts = []

    captured_judge_prompts = []

    async def capture_gpt(messages, **kwargs):
        dumped = json.dumps(messages, ensure_ascii=False)
        if "判断是否适合顺口接话" in dumped:
            captured_judge_prompts.append(dumped)
            return "reply"
        captured_gpt_prompts.append(dumped)
        return "收到，我在看这篇公开文章。"

    async def capture_gpt_msg(messages, **kwargs):
        captured_gpt_prompts.append(json.dumps(messages, ensure_ascii=False))
        return {"content": "收到，我在看这篇公开文章。", "tool_calls": []}

    env.gpt_llm.complete = AsyncMock(side_effect=capture_gpt)
    env.gpt_llm.complete_message = AsyncMock(side_effect=capture_gpt_msg)
    env.router.chat.gpt_llm = env.gpt_llm
    env.router.group_history = history_client
    env.router.chat.group_history = history_client
    env.router.autoreply.update(101, {"enabled": True, "cooldown": 10, "check_interval": 5})

    async def capture_judge(messages, **kwargs):
        captured_judge_prompts.append(json.dumps(messages, ensure_ascii=False))
        return "reply"

    env.router.llm.complete = AsyncMock(side_effect=capture_judge)

    # Send secret message first via router: GPT must not be called
    await env.router.handle(req_secret)
    assert not captured_gpt_prompts

    # Direct GPT chat turn from member B using fetched history
    req_b = Request(800, 202, "group", 101, "这篇文章怎么样？", nickname="乙", addressed=True, message_id=203, message_time=env.now[0] + 2)
    ans = await env.router.handle(req_b)
    assert ans is not None
    assert captured_gpt_prompts
    payload_text = "\n".join(captured_gpt_prompts)
    assert "SECRET_TOKEN_999" not in payload_text
    assert public_url in payload_text and "写得不错" in payload_text

    # Unaddressed auto-reply turn from member B (judge + GPT) must also exclude secret token
    captured_gpt_prompts.clear()
    captured_judge_prompts.clear()
    req_b_auto = Request(
        800, 202, "group", 101, "大家觉得这篇文章怎么样",
        nickname="乙", addressed=False, message_id=204, message_time=env.now[0] + 3,
    )
    ans_auto = await env.router.handle(req_b_auto)
    assert ans_auto is not None
    assert captured_judge_prompts
    assert captured_gpt_prompts
    judge_payload = "\n".join(captured_judge_prompts)
    auto_gpt_payload = "\n".join(captured_gpt_prompts)
    assert "SECRET_TOKEN_999" not in judge_payload
    assert public_url in judge_payload and "写得不错" in judge_payload
    assert "SECRET_TOKEN_999" not in auto_gpt_payload
    assert public_url in auto_gpt_payload and "写得不错" in auto_gpt_payload

    # 4. Legacy stored data + direct GroupContext with raw token/fragment URLs
    with env.db.transaction() as conn:
        conn.execute(
            "INSERT INTO group_context_buffer(bot,gid,message_id,speaker_id,speaker_name,role,text,at,epoch) VALUES(?,?,?,?,?,?,?,?,?)",
            (800, 101, "legacy1", 201, "甲", "user", f"旧链接 {legacy_query} 和 {public_url}", env.now[0], 0),
        )
        conn.execute(
            "INSERT OR REPLACE INTO group_context_archives(bot,gid,summary,segments_json,cutoff_at,updated_at,epoch,version,lease_until,last_attempt,error)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                800,
                101,
                f"旧摘要 {legacy_query} {legacy_frag} {public_url}",
                json.dumps([{"text": f"旧段 {legacy_query} {legacy_frag} {public_url}", "start_at": env.now[0] - 60, "end_at": env.now[0], "speakers": [201]}], ensure_ascii=False),
                env.now[0],
                env.now[0],
                0,
                1,
                0,
                0,
                "",
            ),
        )
        conn.execute(
            "INSERT OR REPLACE INTO profile_inbox VALUES(?,?,?,?,?,?,?,?,?)",
            (800, 101, "legacy_in1", 201, "甲", f"旧画像 {legacy_query} {public_url}", env.now[0], 0, 0),
        )
        conn.execute(
            "INSERT OR REPLACE INTO conversations(scope,summary,messages,updated_at) VALUES(?,?,?,?)",
            (
                scope.key,
                "",
                json.dumps(
                    [{"role": "user", "content": json.dumps({"speaker_id": 201, "speaker_name": "甲", "message": f"旧对话 {legacy_frag} {public_url}"}, ensure_ascii=False), "time": env.now[0]}],
                    ensure_ascii=False,
                ),
                env.now[0],
            ),
        )

    summary_out = env.router.group_context_archive.get_summary(101)
    assert "LEGACY_SECRET_777" not in summary_out
    assert "FRAG_SECRET_888" not in summary_out
    assert public_url in summary_out

    raw_direct_ctx = GroupContext(
        scope.key,
        messages=(
            {"message_id": "d1", "time": env.now[0], "speaker_id": 201, "speaker_name": "甲", "role": "user", "text": f"直传 {legacy_query} {legacy_frag} {public_url}", "mentioned_speaker_ids": [], "reply_to_message_id": None, "reply_to_speaker_id": None},
        ),
        as_of=env.now[0] + 2,
    )
    judge_text = format_judge_context(scope, req_b, raw_direct_ctx, env.s.timezone)
    assert "LEGACY_SECRET_777" not in judge_text
    assert "FRAG_SECRET_888" not in judge_text
    assert public_url in judge_text

    # Private conversation stored legacy secret is also redacted on render
    private_scope = ConversationScope(800, "private", 900)
    rendered_priv, _, _ = env.router.chat._render_history(
        private_scope,
        [{"role": "user", "content": f"私聊 {legacy_query} {public_url}"}],
        0,
    )
    assert "LEGACY_SECRET_777" not in rendered_priv[0]["content"]
    assert public_url in rendered_priv[0]["content"]

    # Group stored legacy conversation + raw profile_inbox checked via privacy helper & LLM render
    rendered_grp, _, _ = env.router.chat._render_history(
        scope,
        [{"role": "user", "content": json.dumps({"speaker_id": 201, "speaker_name": "甲", "message": f"群历史 {legacy_frag} {public_url}"}, ensure_ascii=False)}],
        0,
        group_view=__import__("packages.core.group_view", fromlist=["GroupView"]).GroupView(800, 202),
    )
    assert "FRAG_SECRET_888" not in rendered_grp[0]["content"]
    assert public_url in rendered_grp[0]["content"]

    from packages.core.memory_privacy import redact_privacy

    assert "LEGACY_SECRET_777" not in redact_privacy(f"旧画像 {legacy_query} {public_url}")
    assert public_url in redact_privacy(f"旧画像 {legacy_query} {public_url}")


async def test_redirect_original_domain_blocked_mid_flight(env):
    async def redirect_read(url, url_policy=None, **kwargs):
        if url_policy:
            url_policy("https://short.example/go")
            url_policy("https://dest.example/article")
        return _page(url="https://dest.example/article")

    async def block_origin_during_llm(messages, **kwargs):
        env.router.url_auto_summary.update(101, {"blocked_domains": ["short.example"]})
        return _ds_response()

    env.router.link_reader.read.side_effect = redirect_read
    env.llm.complete.side_effect = block_origin_during_llm
    sent = []

    async def send(msg, **kwargs):
        sent.append(msg)
        return {"message_id": 999}

    res = await env.router.handle(
        Request(800, 201, "group", 101, "https://short.example/go", addressed=False, message_id=220),
        send=send,
    )
    assert res is None
    assert not sent
    st = env.router.url_auto_summary.stats(101)
    assert st["skipped_blocked_domain"] + st["skipped_revoked"] == 1


async def test_wmpvp_api_domain_blocked_before_http_request(env):
    import httpx
    from packages.core.link_reader import LinkReader
    from packages.core.url_auto_summary import BlockedDomainError

    requested_urls = []

    def handler(request: httpx.Request) -> httpx.Response:
        host_hdr = request.headers.get("host", "")
        requested_urls.append(f"{host_hdr}{request.url}")
        if request.url.host == "appactivity.wmpvp.com" or "appactivity.wmpvp.com" in host_hdr:
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json={"code": 0, "result": {"news": {"newsId": "123456", "title": "测试新闻", "content": "<p>足够长的新闻正文内容用于验证正常手动读取不受影响。</p>"}}},
            )
        return httpx.Response(404)

    reader = LinkReader(env.s, transport=httpx.MockTransport(handler))
    reader._resolve = AsyncMock(return_value=["93.184.216.34"])
    wmpvp_url = "https://news.wmpvp.com/news.html?id=123456&game=csgo"

    def policy(target: str) -> None:
        if domain_blocked(target, ["appactivity.wmpvp.com"]):
            raise BlockedDomainError("domain_blocked")

    with pytest.raises(BlockedDomainError):
        await reader.read(wmpvp_url, url_policy=policy)
    assert requested_urls == []

    # Manual read without url_policy still works
    manual_page = await reader.read(wmpvp_url)
    assert "测试新闻" in manual_page.title
    assert any("appactivity.wmpvp.com" in u for u in requested_urls)

    # Router skips blocked WMPVP API domain with 0 HTTP and 0 LLM calls
    requested_urls.clear()
    env.router.link_reader = reader
    env.router.url_auto_summary.update(101, {"blocked_domains": ["appactivity.wmpvp.com"]})
    res = await env.router.handle(
        Request(800, 201, "group", 101, wmpvp_url, addressed=False, message_id=221)
    )
    assert res is None
    assert requested_urls == []
    assert env.llm.complete.call_count == 0
    assert env.router.url_auto_summary.stats(101)["skipped_blocked_domain"] == 1


async def test_stats_first_skip_flushes_and_cross_midnight_preserves_date_bucket(env):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    cst = ZoneInfo("Asia/Shanghai")
    # Part A: 3 low-quality skips over 135s -> visible to an independent DB reader (Admin Web)
    t0 = datetime(2026, 12, 25, 12, 0, 0, tzinfo=cst).timestamp()
    env.now[0] = t0
    env.router.link_reader.read.side_effect = lambda url, **kw: _page(url=url, text="太短")
    for idx, offset in enumerate((0, 45, 135)):
        env.now[0] = t0 + offset
        await env.router.handle(
            Request(800, 201, "group", 101, f"https://example.org/low{idx}", addressed=False, message_id=230 + idx)
        )
    # Even before the 15s background flush, throttling already persisted earlier skips (unlike before when DB stayed 0)
    reader_before_flush = UrlAutoSummaryStore(env.s, env.db, clock=lambda: env.now[0])
    assert reader_before_flush.stats(101)["skipped_low_quality"] >= 2
    assert reader_before_flush.stats(101)["parsed"] == 3
    # Periodic 15s background flush (or shutdown flush) persists the trailing skip
    env.router.url_auto_summary.flush_stats()
    reader_after_flush = UrlAutoSummaryStore(env.s, env.db, clock=lambda: env.now[0])
    assert reader_after_flush.stats(101)["skipped_low_quality"] == 3
    assert reader_after_flush.stats(101)["parsed"] == 3

    # Part B: Cross-midnight Beijing date bucketing (group 102)
    env.router.url_auto_summary.update(102, {"enabled": True, "cooldown": 30})
    before_midnight = datetime(2026, 12, 25, 23, 59, 50, tzinfo=cst).timestamp()
    after_midnight = datetime(2026, 12, 26, 0, 0, 10, tzinfo=cst).timestamp()
    env.now[0] = before_midnight
    for _ in range(3):
        env.router.url_auto_summary.record_stat(102, "parsed")
        env.router.url_auto_summary.record_stat(102, "skipped_low_quality")

    env.now[0] = after_midnight
    # Check stats BEFORE flush across midnight
    st_pending = env.router.url_auto_summary.stats(102)
    assert st_pending["today_date"] == "2026-12-26"
    assert st_pending["parsed"] == 3
    assert st_pending["skipped_low_quality"] == 3
    assert st_pending["today_parsed"] == 0
    assert st_pending["today_llm_calls"] == 0
    assert st_pending["today_sent"] == 0

    # Flush AFTER midnight and check both active store and fresh DB reader
    env.router.url_auto_summary.flush_stats(102)
    for store in (env.router.url_auto_summary, UrlAutoSummaryStore(env.s, env.db, clock=lambda: env.now[0])):
        st = store.stats(102)
        assert st["today_date"] == "2026-12-26"
        assert st["parsed"] == 3
        assert st["skipped_low_quality"] == 3
        assert st["today_parsed"] == 0
        assert st["today_llm_calls"] == 0
        assert st["today_sent"] == 0


async def test_privacy_url_scanner_catches_colon_and_equals_prefixed_links(env):
    from packages.core.chat import ConversationScope
    from packages.core.group_history import GroupHistoryClient

    colon_secret = "链接:https://example.org/post?token=SYNTHETIC_COLON"
    eq_secret = "url=https://example.org/post?token=SYNTHETIC_EQ"
    public_url = "https://example.org/public?id=42"
    colon_public = f"链接:{public_url}"
    eq_public = f"url={public_url}"

    # Enable archive, profiles, profile learning, and autoreply on group 101
    env.db.set_state("features", "group_context_archive", True)
    env.db.set_state("features", "group_profiles", True)
    env.db.set_state("features", "group_profile_learning", True)
    env.router.chat.profiles.import_bundle({
        "groups": {
            "101": {
                "enabled": True,
                "members": [{"user_id": 201, "nickname": "甲", "aliases": [], "bio": ""}],
            }
        }
    })
    env.router.group_context_archive.clock = lambda: env.now[0]
    env.router.profile_learner.clock = lambda: env.now[0]
    env.router.autoreply.update(101, {"enabled": True, "cooldown": 10, "check_interval": 5})

    captured_gpt_prompts = []
    captured_judge_prompts = []
    captured_ds_prompts = []

    async def capture_gpt(messages, **kwargs):
        dumped = json.dumps(messages, ensure_ascii=False)
        if "判断是否适合顺口接话" in dumped:
            captured_judge_prompts.append(dumped)
            return "reply"
        captured_gpt_prompts.append(dumped)
        return "收到，我在看这篇公开文章。"

    async def capture_gpt_msg(messages, **kwargs):
        captured_gpt_prompts.append(json.dumps(messages, ensure_ascii=False))
        return {"content": "收到，我在看这篇公开文章。", "tool_calls": []}

    async def capture_ds(messages, **kwargs):
        captured_ds_prompts.append(json.dumps(messages, ensure_ascii=False))
        return _ds_response()

    env.gpt_llm.complete = AsyncMock(side_effect=capture_gpt)
    env.gpt_llm.complete_message = AsyncMock(side_effect=capture_gpt_msg)
    env.router.chat.gpt_llm = env.gpt_llm
    env.llm.complete = AsyncMock(side_effect=capture_ds)

    # 1. Current-turn GPT / auto-reply gating for colon- and equals-prefixed private URLs
    req_colon = Request(800, 201, "group", 101, colon_secret, nickname="甲", addressed=False, message_id=301, message_time=env.now[0])
    req_eq = Request(800, 201, "group", 101, eq_secret, nickname="甲", addressed=False, message_id=302, message_time=env.now[0] + 1)
    assert await env.router.handle(req_colon) is None
    assert await env.router.handle(req_eq) is None
    assert not captured_judge_prompts
    assert not captured_gpt_prompts
    assert not captured_ds_prompts

    # 2. Group context buffer ingestion strips secrets while keeping public URL intact
    req_colon_pub = Request(800, 201, "group", 101, colon_public, nickname="甲", addressed=False, message_id=303, message_time=env.now[0] + 2)
    req_eq_pub = Request(800, 201, "group", 101, eq_public, nickname="甲", addressed=False, message_id=304, message_time=env.now[0] + 3)
    for req_item in (req_colon, req_eq, req_colon_pub, req_eq_pub):
        env.router.group_context_archive.offer(req_item)
    with env.db.connect() as conn:
        buf_texts = [r[0] for r in conn.execute("SELECT text FROM group_context_buffer WHERE gid=101").fetchall()]
    assert all("SYNTHETIC_COLON" not in t and "SYNTHETIC_EQ" not in t for t in buf_texts)
    assert any(public_url in t for t in buf_texts)

    # 3. Subsequent group history & unaddressed auto-reply (judge + GPT) exclude secrets
    scope = ConversationScope(800, "group", 101)
    raw_history = [
        {
            "self_id": 800, "message_type": "group", "group_id": 101,
            "message_id": 301, "user_id": 201, "time": int(env.now[0]),
            "sender": {"user_id": 201, "nickname": "甲"},
            "message": [{"type": "text", "data": {"text": colon_secret}}],
        },
        {
            "self_id": 800, "message_type": "group", "group_id": 101,
            "message_id": 302, "user_id": 201, "time": int(env.now[0] + 1),
            "sender": {"user_id": 201, "nickname": "甲"},
            "message": [{"type": "text", "data": {"text": eq_secret}}],
        },
        {
            "self_id": 800, "message_type": "group", "group_id": 101,
            "message_id": 303, "user_id": 201, "time": int(env.now[0] + 2),
            "sender": {"user_id": 201, "nickname": "甲"},
            "message": [{"type": "text", "data": {"text": colon_public}}],
        },
    ]
    fake_napcat = SimpleNamespace(call=AsyncMock(return_value={"messages": raw_history}))
    history_settings = env.s.model_copy(update={"napcat_http_url": "http://127.0.0.1:3000"})
    history_client = GroupHistoryClient(history_settings, env.db, napcat=fake_napcat, clock=lambda: env.now[0])
    env.router.group_history = history_client
    env.router.chat.group_history = history_client

    req_b_auto = Request(
        800, 202, "group", 101, "大家觉得这篇文章怎么样",
        nickname="乙", addressed=False, message_id=305, message_time=env.now[0] + 4,
    )
    ans_auto = await env.router.handle(req_b_auto)
    assert ans_auto is not None
    assert captured_judge_prompts and captured_gpt_prompts
    for payload in (*captured_judge_prompts, *captured_gpt_prompts):
        assert "SYNTHETIC_COLON" not in payload
        assert "SYNTHETIC_EQ" not in payload
    assert public_url in "\n".join(captured_judge_prompts)
    assert public_url in "\n".join(captured_gpt_prompts)

    # 4. Profile learning ingestion + legacy inbox LLM prompt redaction
    for req_item in (req_colon, req_eq, req_colon_pub):
        env.router.profile_learner.offer(req_item)
    with env.db.connect() as conn:
        inbox_texts = [r[0] for r in conn.execute("SELECT text FROM profile_inbox WHERE gid=101").fetchall()]
    assert all("SYNTHETIC_COLON" not in t and "SYNTHETIC_EQ" not in t for t in inbox_texts)
    assert any(public_url in t for t in inbox_texts)

    with env.db.transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO profile_inbox VALUES(?,?,?,?,?,?,?,?,?)",
            (800, 101, "leg_colon", 201, "甲", colon_secret, env.now[0] + 5, 0, 0),
        )
        conn.execute(
            "INSERT OR REPLACE INTO profile_inbox VALUES(?,?,?,?,?,?,?,?,?)",
            (800, 101, "leg_eq", 201, "甲", eq_secret, env.now[0] + 6, 0, 0),
        )
    captured_profile_prompts = []

    async def capture_profile_llm(messages, **kwargs):
        captured_profile_prompts.append(json.dumps(messages, ensure_ascii=False))
        return '{"items":[]}'

    env.router.profile_learner.llm = SimpleNamespace(configured=True, complete=AsyncMock(side_effect=capture_profile_llm))
    await env.router.profile_learner._group(101)
    assert captured_profile_prompts
    profile_payload = "\n".join(captured_profile_prompts)
    assert "SYNTHETIC_COLON" not in profile_payload
    assert "SYNTHETIC_EQ" not in profile_payload

    # 5. Memory compaction (_compact_group) redacts legacy buffer rows before LLM and in saved summary
    with env.db.transaction() as conn:
        conn.execute("DELETE FROM group_context_buffer WHERE gid=101")
        for idx in range(52):
            if idx == 0:
                txt = colon_secret
            elif idx == 1:
                txt = eq_secret
            elif idx == 2:
                txt = colon_public
            else:
                txt = f"日常讨论第{idx}条"
            conn.execute(
                "INSERT INTO group_context_buffer(bot,gid,message_id,speaker_id,speaker_name,role,text,at,epoch) VALUES(?,?,?,?,?,?,?,?,?)",
                (800, 101, f"cmp_{idx}", 201, "甲", "user", txt, env.now[0] - 600 + idx, 0),
            )
    captured_compaction_prompts = []

    async def capture_compaction_llm(messages, **kwargs):
        captured_compaction_prompts.append(json.dumps(messages, ensure_ascii=False))
        return json.dumps({
            "segment_summary": "讨论了公开链接",
            "rolling_summary": "讨论了公开链接",
            "long_term_memories": [],
            "ignorable": False,
        }, ensure_ascii=False)

    env.router.group_context_archive.llm = SimpleNamespace(configured=True, complete=AsyncMock(side_effect=capture_compaction_llm))
    await env.router.group_context_archive._compact_group(101)
    assert captured_compaction_prompts
    compaction_payload = "\n".join(captured_compaction_prompts)
    assert "SYNTHETIC_COLON" not in compaction_payload
    assert "SYNTHETIC_EQ" not in compaction_payload
    assert public_url in compaction_payload
    summary_out = env.router.group_context_archive.get_summary(101)
    assert "SYNTHETIC_COLON" not in summary_out
    assert "SYNTHETIC_EQ" not in summary_out

    # 6. Business link extraction rules remain unchanged
    assert extract_auto_url(Request(800, 201, "group", 101, colon_public, addressed=False, message_id=1)) is None
    assert extract_auto_url(Request(800, 201, "group", 101, eq_public, addressed=False, message_id=2)) is None
    assert extract_auto_url(Request(800, 201, "group", 101, f"链接：{public_url}", addressed=False, message_id=3)) == public_url
    assert extract_auto_url(Request(800, 201, "group", 101, f"链接: {public_url}", addressed=False, message_id=4)) == public_url


@pytest.mark.parametrize("broken", [
    _ds_response(summary="奶蛙工坊通过重排原图像素的方式，生成一只"),
    _ds_response(summary="图" * 300 + "。"),
    '{"summary":"未完成',
])
async def test_link_summary_rewrites_instead_of_cutting_or_sending_fragments(env, broken):
    from packages.core.url_auto_summary import summarize_url_with_deepseek

    complete = "上传图片后，奶蛙工坊会把原图像素重排成一只奶蛙。"
    env.llm.complete.side_effect = [
        broken, _ds_response("奶蛙工坊", complete, ["奶蛙工坊", "像素重排"])
    ]
    result = await summarize_url_with_deepseek(
        env.llm, env.s, _page(title="奶蛙工坊", text=complete), allowed=lambda: True
    )
    assert result.summary == complete and result.tags == ("奶蛙工坊", "像素重排")
    first, second = env.llm.complete.await_args_list
    assert first.args[0][1] == second.args[0][1]
    assert first.args[0][0] != second.args[0][0]
    assert broken not in str(second.args)
    assert "像素重排" not in first.args[0][0]["content"]


async def test_link_summary_preserves_full_text_and_single_specific_tag(env):
    from packages.core.url_auto_summary import summarize_url_with_deepseek

    full = "甲" * 296 + "完成了。"
    env.llm.complete.return_value = _ds_response(summary=full, tags=["FP8"])
    result = await summarize_url_with_deepseek(env.llm, env.s, _page())
    assert result.summary == full and result.tags == ("FP8",)
    assert env.llm.complete.await_count == 1


async def test_link_summary_bad_retry_is_silent_and_not_marked_sent(env):
    env.llm.complete.return_value = _ds_response(summary="这项更新将允许用户在")
    req = Request(800, 201, "group", 101, "https://example.org/fragment", addressed=False, message_id=11123)
    send = AsyncMock()
    assert await env.router.handle(req, send=send) is None
    assert not send.called and env.llm.complete.await_count == 2
    assert not env.router.url_auto_summary.is_duplicate(101, canonical_dedupe_key(req.text))


async def test_link_summary_rechecks_access_before_rewrite(env):
    from packages.core.url_auto_summary import summarize_url_with_deepseek
    from packages.core.hybrid import Revoked

    env.llm.complete.return_value = _ds_response(summary="该研究给出的结论是")
    with pytest.raises(Revoked):
        await summarize_url_with_deepseek(
            env.llm, env.s, _page(), allowed=lambda: env.llm.complete.await_count == 0
        )
    assert env.llm.complete.await_count == 1


async def test_link_summary_hybrid_fallback_exhausts_retry(env):
    from packages.core.url_auto_summary import summarize_url_with_deepseek

    fragment = _ds_response(summary="这是一个可以帮助你")
    env.llm.complete.return_value = fragment

    async def run(gid, task, original, prepare, allowed, **kwargs):
        identity = lambda text, limit: text[:limit]
        call = prepare(SimpleNamespace(required=identity, text=identity))
        assert call.decode(fragment) is None
        call.before_fallback()
        return await original()

    hybrid = SimpleNamespace(settings=SimpleNamespace(hybrid_enabled=True), run=run)
    result = await summarize_url_with_deepseek(
        env.llm, env.s, _page(), hybrid=hybrid, gid=101, allowed=lambda: True
    )
    assert result is None and env.llm.complete.await_count == 1


async def test_link_summary_qwen_specific_tags_and_no_cloud_call(env):
    from packages.core.url_auto_summary import summarize_url_with_deepseek

    async def run(gid, task, original, prepare, allowed, **kwargs):
        identity = lambda text, limit: text[:limit]
        call = prepare(SimpleNamespace(required=identity, text=identity))
        assert call.payload["source_type"] == "网页"
        assert "有区分度" in call.system and "自检" in call.system
        assert "文章" not in call.payload["source_type"]
        return call.decode(_ds_response(
            summary="新版本提升了 FP8 推理性能。",
            tags=["#PyTorch", "pytorch", "这是一个过长而不应被截成残缺词的标签", "FP8"],
        ))

    hybrid = SimpleNamespace(settings=SimpleNamespace(hybrid_enabled=True), run=run)
    result = await summarize_url_with_deepseek(
        env.llm, env.s, _page(), hybrid=hybrid, gid=101, allowed=lambda: True
    )
    assert result.tags == ("PyTorch", "FP8")
    env.llm.complete.assert_not_awaited()
