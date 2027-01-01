"""Offline tests for per-group smart auto-reply configuration, judge, and routing."""

import asyncio
import json
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.router import Request, Router
from packages.core.autoreply import (
    AUTO_REPLY_HINT,
    DEFAULT_CHECK_INTERVAL,
    DEFAULT_COOLDOWN,
    DEFAULT_LEVEL,
    AutoReplyStore,
    format_judge_context,
    parse_judge_decision,
    should_auto_reply,
)
from packages.core.chat import ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_history import GroupContext
from packages.core.llm import LLMUnavailable
from packages.core.media import MediaRef, MediaUnavailable, PreparedMedia


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_parse_judge_decision():
    assert parse_judge_decision("REPLY") is True
    assert parse_judge_decision("  reply.  ") is True
    assert parse_judge_decision("`REPLY`") is True
    assert parse_judge_decision("SKIP") is False
    assert parse_judge_decision("skip") is False
    assert parse_judge_decision("") is False
    assert parse_judge_decision("我觉得应该 SKIP") is False


@pytest.mark.parametrize("quoted_sender,target_label", [(202, "成员2"), (800, "机器人")])
def test_judge_preserves_quoted_target_outside_recent_excerpt(quoted_sender, target_label):
    scope = ConversationScope(800, "group", 101)
    req = Request(800, 201, "group", 101, "你刚才说的还算数吗", addressed=False, message_id=30, reply_message_id=1)
    context = GroupContext(scope.key, (
        {"message_id": "1", "speaker_id": quoted_sender, "text": "等大家到齐再开始。"},
        *({"message_id": str(i), "speaker_id": 201, "text": f"无关话题 {i}"} for i in range(2, 20)),
    ))
    rendered = format_judge_context(scope, req, context, "Asia/Shanghai")
    assert f'{target_label} 说："等大家到齐再开始。"' in rendered
    assert f'成员1 →{target_label} 说："你刚才说的还算数吗"' in rendered
    assert rendered.count("等大家到齐再开始。") == 1
    assert str(quoted_sender) not in rendered


def test_judge_does_not_assume_unknown_quote_is_from_bot():
    req = Request(800, 201, "group", 101, "你怎么不回我", addressed=False, reply_message_id=77, quoted_text="一会儿聊")
    rendered = format_judge_context(ConversationScope(800, "group", 101), req, None, "Asia/Shanghai")
    assert '一会儿聊' not in rendered and '回复未列消息 成员1 →未知成员' in rendered
    assert "→机器人" not in rendered


def test_autoreply_store_persistence_clamping_and_throttling(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900, allowed_groups="101,102")
    db = Database(settings.database_path)
    clock = FakeClock()
    store = AutoReplyStore(settings, db, clock=clock)

    assert store.config(101) == {
        "enabled": False,
        "cooldown": DEFAULT_COOLDOWN,
        "check_interval": DEFAULT_CHECK_INTERVAL,
        "level": DEFAULT_LEVEL,
    }
    assert store.enabled(101) is False
    assert store.can_check(101) is False

    store.set_enabled(101, True)
    assert store.enabled(101) is True
    assert store.enabled_groups([101, 102]) == [101]
    assert store.can_check(101) is True

    store.set_cooldown(101, 60)
    store.set_check_interval(101, 15)
    store.set_level(101, "高")
    assert store.config(101) == {"enabled": True, "cooldown": 60, "check_interval": 15, "level": "high"}

    with pytest.raises(ValueError):
        store.set_cooldown(101, 5)
    with pytest.raises(ValueError):
        store.set_check_interval(101, 999)
    with pytest.raises(ValueError):
        store.set_level(101, "ultra")

    # Corrupted state values clamp cleanly
    db.set_state("autoreply", "group:102", {"enabled": 1, "cooldown": 99999, "check_interval": -3, "level": "bad"})
    assert store.config(102) == {"enabled": True, "cooldown": 3600, "check_interval": 5, "level": "normal"}

    # Check interval throttling
    store.mark_checked(101)
    assert store.can_check(101) is False
    clock.advance(14)
    assert store.can_check(101) is False
    clock.advance(2)
    assert store.can_check(101) is True

    # Cooldown throttling after reply
    store.mark_replied(101)
    assert store.can_check(101) is False
    clock.advance(59)
    assert store.can_check(101) is False
    clock.advance(2)
    assert store.can_check(101) is True

    store.clear_group(101)
    assert store.enabled(101) is False
    assert store.config(101)["cooldown"] == DEFAULT_COOLDOWN


def _make_router(tmp_path, *, llm_complete=None, gpt_complete=None, gpt_configured=True, history_messages=()):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        bot_qq=800,
        owner_qq=900,
        allowed_groups="101,102",
        onebot_access_token="synthetic",
        websearch_enabled=False,
        websearch_auto=False,
        cs_enabled=False,
        sticker_enabled=False,
        refine_enabled=False,
        group_context_enabled=bool(history_messages),
    )
    db = Database(settings.database_path)
    llm = SimpleNamespace(
        configured=True,
        complete=AsyncMock(side_effect=llm_complete or (lambda *a, **kw: "DeepSeek 测试回复")),
        complete_message=AsyncMock(return_value={"role": "assistant", "content": "DeepSeek 消息"}),
    )
    router = Router(settings, db, llm=llm)
    router.chat.gpt_llm = SimpleNamespace(
        configured=gpt_configured,
        model="gpt-6.3-astra" if gpt_configured else "",
        login=SimpleNamespace(
            status=lambda: {
                "connected": gpt_configured,
                "plan": gpt_configured,
                "model": "gpt-6.3-astra" if gpt_configured else "",
                "models": {"gpt-6.3-astra": "gpt-6.3-astra"} if gpt_configured else {},
            }
        ),
        complete=AsyncMock(side_effect=gpt_complete or (lambda *a, **kw: "GPT 测试回复")),
        complete_message=AsyncMock(
            side_effect=lambda *a, **kw: {"role": "assistant", "content": gpt_complete(*a, **kw) if gpt_complete else "GPT 测试回复"}
        ),
    )
    router.group_history = SimpleNamespace(
        configured=bool(history_messages),
        fetch=AsyncMock(return_value=GroupContext("800:group:101", tuple(history_messages))),
    )
    return router, db, llm


async def test_should_auto_reply_follows_backend_and_handles_failures(tmp_path):
    ds_calls = []
    gpt_calls = []

    def ds_fn(messages, **kwargs):
        ds_calls.append((messages, kwargs))
        return "REPLY"

    def gpt_fn(messages, **kwargs):
        gpt_calls.append((messages, kwargs))
        return "SKIP"

    router, db, _ = _make_router(
        tmp_path,
        llm_complete=ds_fn,
        gpt_complete=gpt_fn,
        history_messages=(
            {"message_id": "10", "speaker_id": 201, "speaker_name": "Alice", "text": "这个量子力学实验真离谱", "time": 1797000000},
        ),
    )
    req = Request(800, 202, "group", 101, "我也觉得这波实验数据有问题", addressed=False, nickname="Bob", message_id=11)
    scope = ConversationScope(800, "group", 101)
    ctx = GroupContext("800:group:101", router.group_history.fetch.return_value.messages)

    assert await should_auto_reply(router.chat, scope, req, group_context=ctx) is True
    assert len(ds_calls) == 1
    assert ds_calls[0][1]["thinking"] == "disabled"

    router.chat.backends.set_group(101, "gpt")
    assert await should_auto_reply(router.chat, scope, req, group_context=ctx) is False
    assert len(gpt_calls) == 1

    # Level selection switches judge system prompt
    router.autoreply.set_level(101, "high")
    await should_auto_reply(router.chat, scope, req, group_context=ctx)
    assert "高频积极" in gpt_calls[-1][0][0]["content"]
    await should_auto_reply(router.chat, scope, req, group_context=ctx, level="low")
    assert "低频克制" in gpt_calls[-1][0][0]["content"]

    # Timeout / error must fail silently with False
    router.chat.gpt_llm.complete = AsyncMock(side_effect=LLMUnavailable("down"))
    assert await should_auto_reply(router.chat, scope, req, group_context=ctx) is False

    router.chat.gpt_llm.complete = AsyncMock(side_effect=TimeoutError())
    assert await should_auto_reply(router.chat, scope, req, group_context=ctx) is False

    # Unconfigured GPT fails closed with False
    router.chat.gpt_llm.configured = False
    assert await should_auto_reply(router.chat, scope, req, group_context=ctx) is False


async def test_router_default_off_and_throttle_behavior(tmp_path):
    clock = FakeClock()
    judge_calls = 0

    def ds_fn(messages, **kwargs):
        nonlocal judge_calls
        if kwargs.get("thinking") == "disabled":
            judge_calls += 1
            return "SKIP" if judge_calls == 1 else "REPLY"
        return "正好我也在看这个。"

    router, _, _ = _make_router(tmp_path, llm_complete=ds_fn)
    router.autoreply = AutoReplyStore(router.settings, router.db, clock=clock)

    # Default OFF: 0 LLM calls
    req1 = Request(800, 201, "group", 101, "有人研究过那个算法吗", addressed=False, nickname="Alice", message_id=1)
    assert await router.handle(req1) is None
    assert judge_calls == 0

    # Enable group 101
    router.autoreply.set_enabled(101, True)
    router.autoreply.set_check_interval(101, 20)
    router.autoreply.set_cooldown(101, 60)

    # First check returns SKIP -> None, throttles next message inside check_interval
    assert await router.handle(req1) is None
    assert judge_calls == 1
    req2 = Request(800, 202, "group", 101, "我也在看", addressed=False, nickname="Bob", message_id=2)
    assert await router.handle(req2) is None
    assert judge_calls == 1

    # Advance past check_interval -> judge returns REPLY -> generates reply -> sets cooldown
    clock.advance(21)
    reply = await router.handle(req2)
    assert judge_calls == 2
    assert reply == "正好我也在看这个。"

    # Within cooldown -> dropped before judge
    clock.advance(30)
    req3 = Request(800, 203, "group", 101, "然后呢", addressed=False, nickname="Charlie", message_id=3)
    assert await router.handle(req3) is None
    assert judge_calls == 2


async def test_router_autoreply_gpt_delivery_saves_memory_and_hint(tmp_path):
    clock = FakeClock()
    seen_calls = []

    def gpt_fn(messages, **kwargs):
        seen_calls.append((messages, kwargs))
        if len(seen_calls) == 1:
            return "REPLY"
        return "这题关键看边界条件。"

    router, db, _ = _make_router(
        tmp_path,
        gpt_complete=gpt_fn,
        history_messages=(
            {"message_id": "20", "speaker_id": 201, "speaker_name": "Alice", "text": "波动方程边界怎么处理", "time": 1797000000},
        ),
    )
    router.autoreply = AutoReplyStore(router.settings, router.db, clock=clock)
    router.autoreply.set_enabled(101, True)
    router.chat.backends.set_group(101, "gpt")

    sent_payloads = []

    async def fake_send(message, **kwargs):
        sent_payloads.append((message.extract_plain_text(), kwargs))
        return {"message_id": 7001}

    req = Request(800, 202, "group", 101, "我也卡在混合边界这儿了", addressed=False, nickname="Bob", message_id=21)
    report = await router.handle(req, send=fake_send)
    assert report is not None
    assert report.state == "sent"
    assert report.parts_sent == 1
    assert sent_payloads == [("这题关键看边界条件。", {"reply_message": False, "at_sender": False})]

    # Verify judge context highlights plain group send & discussion commenting,
    # and AUTO_REPLY_HINT injected on GPT generation call & metrics["auto_reply"] saved
    judge_preview = format_judge_context(
        ConversationScope(800, "group", 101),
        req,
        router.group_history.fetch.return_value,
        router.settings.timezone,
    )
    assert "不引用也不 @ 任何人" in judge_preview
    assert "发表评论" in judge_preview

    assert len(seen_calls) == 2
    gen_sys = "\n".join(m["content"] for m in seen_calls[1][0] if m["role"] == "system" and isinstance(m.get("content"), str))
    assert AUTO_REPLY_HINT in gen_sys

    with closing(db.connect()) as conn:
        row = conn.execute("SELECT metrics, state FROM chat_deliveries ORDER BY created_at DESC LIMIT 1").fetchone()
        assert row["state"] == "sent"
        assert json.loads(row["metrics"])["auto_reply"] is True
        convo = conn.execute("SELECT messages FROM conversations WHERE scope='800:group:101'").fetchone()
        assert convo is not None and "我也卡在混合边界这儿了" in convo["messages"]

    # Addressed group replies still quote by default
    addressed_payloads = []

    async def fake_send_addressed(message, **kwargs):
        addressed_payloads.append((message.extract_plain_text(), kwargs))
        return {"message_id": 7002}

    req_addressed = Request(800, 202, "group", 101, "红莉栖你怎么看", addressed=True, nickname="Bob", message_id=22)
    rep_addressed = await router.handle(req_addressed, send=fake_send_addressed)
    assert rep_addressed is not None and rep_addressed.state == "sent"
    assert addressed_payloads == [("这题关键看边界条件。", {"reply_message": True, "at_sender": True})]


async def test_router_autoreply_deepseek_hint_pre_gates_and_silent_errors(tmp_path):
    clock = FakeClock()
    seen_ds = []

    def ds_fn(messages, **kwargs):
        seen_ds.append((messages, kwargs))
        if kwargs.get("thinking") == "disabled":
            return "REPLY"
        return "哈哈，确实是这样。"

    router, _, _ = _make_router(tmp_path, llm_complete=ds_fn)
    router.autoreply = AutoReplyStore(router.settings, router.db, clock=clock)
    router.autoreply.set_enabled(101, True)

    # Pre-gate skips: commands (never enter auto-reply), slash, retired search, empty text, blacklisted user, global off, chat off
    for cmd_req in (
        Request(800, 201, "group", 101, "#cs 赛程", addressed=False, message_id=1),
        Request(800, 201, "group", 101, "-help", addressed=False, message_id=4),
    ):
        assert router._auto_reply_eligible(cmd_req) is False

    for bad_req in (
        Request(800, 201, "group", 101, "#reset", addressed=False, message_id=2),
        Request(800, 201, "group", 101, "/ping", addressed=False, message_id=3),
        Request(800, 201, "group", 101, "#search 查赛果", addressed=False, message_id=12),
        Request(800, 201, "group", 101, "   ", addressed=False, message_id=5),
    ):
        assert router._auto_reply_eligible(bad_req) is False
        assert await router.handle(bad_req) is None
    assert len(seen_ds) == 0

    router.blacklist.add(209, 101)
    assert await router.handle(Request(800, 209, "group", 101, "正常说话", addressed=False, message_id=6)) is None
    assert len(seen_ds) == 0

    router.db.set_state("features", "autoreply", False)
    assert await router.handle(Request(800, 201, "group", 101, "正常说话", addressed=False, message_id=7)) is None
    router.db.set_state("features", "autoreply", True)

    router.db.set_state("features", "chat", False)
    assert await router.handle(Request(800, 201, "group", 101, "正常说话", addressed=False, message_id=8)) is None
    router.db.set_state("features", "chat", True)

    # Busy lock drops immediately without waiting or calling LLM
    lock = router.request_locks.setdefault("800:group:101", asyncio.Lock())
    await lock.acquire()
    try:
        assert await router.handle(Request(800, 201, "group", 101, "我在聊正事", addressed=False, message_id=9)) is None
        assert len(seen_ds) == 0
    finally:
        lock.release()

    # Successful DeepSeek auto-reply includes AUTO_REPLY_HINT
    ok = await router.handle(Request(800, 201, "group", 101, "这个实验好有意思", addressed=False, message_id=10))
    assert ok == "哈哈，确实是这样。"
    assert len(seen_ds) == 2
    ds_sys = "\n".join(m["content"] for m in seen_ds[1][0] if m["role"] == "system" and isinstance(m.get("content"), str))
    assert AUTO_REPLY_HINT in ds_sys

    # LLM failure during reply generation must return None silently (no error text sent to group)
    clock.advance(200)

    def fail_gen(messages, **kwargs):
        if kwargs.get("thinking") == "disabled":
            return "REPLY"
        raise LLMUnavailable("temporary error")

    router.llm.complete = AsyncMock(side_effect=fail_gen)
    assert await router.handle(Request(800, 201, "group", 101, "另一句话", addressed=False, message_id=11)) is None


async def test_autoreply_owner_commands_and_cleanup(tmp_path):
    router, _, _ = _make_router(tmp_path)

    async def ask(text):
        return await router.handle(Request(800, 900, "private", 900, text))

    # Permissions
    assert await router.handle(Request(800, 901, "private", 901, "#自动回复")) is None
    assert "仅供主人" in await router.handle(Request(800, 900, "group", 101, "#自动回复"))

    # Status initially all off
    st = await ask("#自动回复")
    assert "群 101：未开启" in st and "群 102：未开启" in st
    assert "**" not in st and "###" not in st

    # Enable / reject disallowed group
    en_msg = await ask("#自动回复 开启 101 999")
    assert "已开启自动回复：101" in en_msg and "不在允许名单" in en_msg and "999" in en_msg
    assert router.autoreply.enabled_groups(router.groups) == [101]

    # Router #status reflects enabled auto-reply group
    global_status = await ask("#status")
    assert "群聊自动回复：101" in global_status

    # Cooldown, interval & level commands
    assert "冷却已设为 45 秒" in await ask("#自动回复 冷却 101 45")
    assert "判断间隔已设为 10 秒" in await ask("#自动回复 间隔 101 10")
    assert "频率已设为「高」" in await ask("#自动回复 频率 101 高")
    assert router.autoreply.config(101) == {"enabled": True, "cooldown": 45, "check_interval": 10, "level": "high"}
    assert "频率 高" in await ask("#自动回复")
    assert "低、标准 或 高" in await ask("#自动回复 频率 101 invalid")
    assert "10-3600" in await ask("#自动回复 冷却 101 3")
    assert "5-600" in await ask("#自动回复 间隔 101 999")

    # Enable second group, then disable all
    await ask("#autoreply on 102")
    assert router.autoreply.enabled_groups(router.groups) == [101, 102]
    off_all = await ask("#自动回复 关闭 全部")
    assert "已关闭自动回复" in off_all
    assert router.autoreply.enabled_groups(router.groups) == []

    # #group remove cleans up autoreply state
    await ask("#自动回复 开启 102")
    await ask("#group remove 102")
    assert router.autoreply.enabled(102) is False


async def test_autoreply_pure_image_multimodal_and_prefetched_reuse(tmp_path):
    clock = FakeClock()
    seen_calls = []

    def gpt_fn(messages, **kwargs):
        seen_calls.append((messages, kwargs))
        if len(seen_calls) == 1:
            return "REPLY"
        return "这截图数据挺离谱的。"

    router, _, _ = _make_router(
        tmp_path,
        gpt_complete=gpt_fn,
        history_messages=(
            {"message_id": "29", "speaker_id": 201, "speaker_name": "Alice", "text": "刚出分了", "time": 1797000000},
        ),
    )
    router.autoreply = AutoReplyStore(router.settings, router.db, clock=clock)
    router.autoreply.set_enabled(101, True)
    router.chat.backends.set_group(101, "gpt")

    img_ref = MediaRef("image", url="https://gchat.qpic.cn/score.png")
    fake_img = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    router.chat.media.prepare = AsyncMock(return_value=PreparedMedia(images=(fake_img,)))

    req = Request(
        800,
        202,
        "group",
        101,
        "",
        addressed=False,
        nickname="Bob",
        message_id=31,
        message_time=1797000020,
        attachments=(img_ref,),
    )

    # Disabled multimodal rejects pure image cleanly
    router.db.set_state("features", "multimodal", False)
    assert router._auto_reply_eligible(req) is False
    assert await router.handle(req) is None
    assert router.chat.media.prepare.await_count == 0

    router.db.set_state("features", "multimodal", True)
    sent_payloads = []

    async def fake_send(message, **kwargs):
        sent_payloads.append((message.extract_plain_text(), kwargs))
        return {"message_id": 7010}

    report = await router.handle(req, send=fake_send)
    assert report is not None and report.state == "sent"
    assert sent_payloads == [("这截图数据挺离谱的。", {"reply_message": False, "at_sender": False})]
    # Pre-judge image download was reused for generation without downloading twice
    assert router.chat.media.prepare.await_count == 1
    assert len(seen_calls) == 2
    judge_content = seen_calls[0][0][1]["content"]
    assert isinstance(judge_content, list)
    assert "[图片]" in judge_content[0]["text"]
    assert judge_content[1] == fake_img
    gen_last_user = next(m for m in reversed(seen_calls[1][0]) if m["role"] == "user")
    assert isinstance(gen_last_user["content"], list) and fake_img in gen_last_user["content"]

    # Download failure on pure image aborts before judge LLM
    clock.advance(100)
    router.chat.media.prepare = AsyncMock(side_effect=MediaUnavailable("fail"))
    req2 = Request(800, 202, "group", 101, "", addressed=False, nickname="Bob", message_id=32, attachments=(img_ref,))
    assert await router.handle(req2) is None
    assert len(seen_calls) == 2


async def test_autoreply_scheme_b_recent_group_images_and_deepseek_vision_judge(tmp_path):
    clock = FakeClock()
    seen_calls = []

    def gpt_fn(messages, **kwargs):
        seen_calls.append((messages, kwargs))
        if len(seen_calls) == 1:
            return "REPLY"
        return "这图看着确实离谱。"

    router, db, _ = _make_router(tmp_path, gpt_complete=gpt_fn)
    router.settings.group_context_enabled = True
    router.autoreply = AutoReplyStore(router.settings, router.db, clock=clock)
    router.autoreply.set_enabled(101, True)
    router.chat.backends.set_group(101, "gpt")

    def choose_image(messages, **kwargs):
        text = gpt_fn(list(messages), **kwargs)
        if len(seen_calls) == 2:
            assert router.chat.media.prepare.await_count == 0
            assert "view_images" in [t["function"]["name"] for t in kwargs["tools"]]
            return {"role": "assistant", "tool_calls": [{"id": "visual", "type": "function",
                "function": {"name": "view_images", "arguments": '{"image_ids":["P2"]}'}}]}
        return {"role": "assistant", "content": text}

    router.chat.gpt_llm.complete_message = AsyncMock(side_effect=choose_image)

    stale_ref = MediaRef("image", url="https://gchat.qpic.cn/stale.png")
    fresh_ref = MediaRef("image", url="https://gchat.qpic.cn/fresh.png")
    sticker_ref = MediaRef("image", url="https://gchat.qpic.cn/sticker.png", sticker_hint=True)
    ctx = GroupContext(
        "800:group:101",
        messages=(
            {"message_id": "39", "speaker_id": 201, "speaker_name": "Alice", "text": "旧图 [图片]", "time": 1000.0},
            {"message_id": "40", "speaker_id": 201, "speaker_name": "Alice", "text": "刚出分的图 [图片]", "time": 1950.0},
            {"message_id": "41", "speaker_id": 203, "speaker_name": "Charlie", "text": "[图片]", "time": 1970.0},
        ),
        as_of=2000.0,
        recent_images=(
            {"message_id": "39", "time": 1000.0, "speaker_id": 201, "speaker_name": "Alice", "text": "旧图 [图片]", "refs": (stale_ref,)},
            {"message_id": "40", "time": 1950.0, "speaker_id": 201, "speaker_name": "Alice", "text": "刚出分的图 [图片]", "refs": (fresh_ref,)},
            {"message_id": "41", "time": 1970.0, "speaker_id": 203, "speaker_name": "Charlie", "text": "[图片]", "refs": (sticker_ref,)},
        ),
    )
    router.group_history = SimpleNamespace(configured=True, fetch=AsyncMock(return_value=ctx))
    png_1x1 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
    fresh_img = {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png_1x1}"}}
    router.chat.media.prepare = AsyncMock(return_value=PreparedMedia(images=(fresh_img,)))

    req = Request(800, 202, "group", 101, "牛逼", addressed=False, nickname="Bob", message_id=42, message_time=2000)
    reply = await router.handle(req)
    assert reply == "这图看着确实离谱。"

    # Only the fresh non-sticker image was downloaded after judge said REPLY
    assert router.chat.media.prepare.await_count == 1
    _, prepared_refs = router.chat.media.prepare.await_args.args
    assert prepared_refs == (fresh_ref,)
    assert len(seen_calls) == 3
    assert isinstance(seen_calls[0][0][1]["content"], str)  # Text-only judge when current message has no image
    assert all(isinstance(m["content"], str) for m in seen_calls[1][0])
    gen_texts = "\n".join(m["content"] for m in seen_calls[1][0] if isinstance(m.get("content"), str))
    assert "刚出分的图" in gen_texts
    gen_last_user = next(m for m in reversed(seen_calls[2][0]) if m["role"] == "user")
    assert isinstance(gen_last_user["content"], list) and fresh_img in gen_last_user["content"]

    # DeepSeek vision judge uses vision_model without thinking='disabled' when images are passed
    router.chat.backends.set_group(101, "deepseek")
    ds_calls = []
    router.chat.llm.complete = AsyncMock(side_effect=lambda msgs, **kw: (ds_calls.append((msgs, kw)), "REPLY")[1])
    router.chat.settings = router.chat.settings.model_copy(update={"vision_model": "vision-x"})
    assert await should_auto_reply(router.chat, ConversationScope(800, "group", 101), req, images=(fresh_img,)) is True
    assert ds_calls[-1][1]["model"] == "vision-x"
    assert "thinking" not in ds_calls[-1][1]

    # Falls back to text judge if vision_model is unconfigured
    router.chat.settings = router.chat.settings.model_copy(update={"vision_model": ""})
    assert await should_auto_reply(router.chat, ConversationScope(800, "group", 101), req, images=(fresh_img,)) is True
    assert ds_calls[-1][1]["thinking"] == "disabled"
    assert isinstance(ds_calls[-1][0][1]["content"], str)
    _ = db
