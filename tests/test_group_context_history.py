"""Offline tests for rolling compression of group chat messages beyond the 40-message window."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.router import Request, Router
from packages.core.autoreply import format_judge_context
from packages.core.chat import ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_context_history import GroupContextArchive
from packages.core.group_history import GroupContext, GroupHistoryClient
from packages.core.group_memory_store import GroupMemoryStore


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
        websearch_enabled=False,
        websearch_auto=False,
        cs_enabled=False,
        sticker_enabled=False,
        refine_enabled=False,
        group_context_enabled=True,
        group_context_messages=40,
        group_context_short_ttl_hours=24,
        group_context_short_max_chars=700,
    )
    db = Database(settings.database_path)
    llm = SimpleNamespace(
        configured=True,
        complete=AsyncMock(return_value="收到。"),
        complete_message=AsyncMock(return_value={"role": "assistant", "content": "收到。"}),
    )
    store = GroupMemoryStore(settings, db, clock=lambda: now[0])
    archive = GroupContextArchive(settings, db, llm, memory_store=store, clock=lambda: now[0])
    return SimpleNamespace(s=settings, db=db, llm=llm, store=store, archive=archive, now=now)


def _offer(env, mid, text, *, gid=101, uid=201, name="小明", at=None):
    env.archive.offer(
        Request(
            800,
            uid,
            "group",
            gid,
            text,
            addressed=False,
            message_id=mid,
            nickname=name,
            message_time=env.now[0] if at is None else at,
        )
    )


async def test_no_compaction_within_40_messages_and_compacts_only_overflow(env):
    for i in range(40):
        _offer(env, i + 1, f"消息 {i + 1}", at=env.now[0] - 500 + i)
    await env.archive.tick()
    assert env.llm.complete.await_count == 0
    assert env.archive.get_summary(101) == ""

    # Add 12 more messages -> total 52, overflow = 12 >= 10 threshold
    for i in range(40, 52):
        _offer(env, i + 1, f"讨论显卡 {i + 1}", uid=201 if i % 2 == 0 else 202, name="小明" if i % 2 == 0 else "小红", at=env.now[0] - 500 + i)

    env.llm.complete.return_value = json.dumps({
        "segment_summary": "群友讨论了显卡换代与价格。",
        "rolling_summary": "稍早大家聊了显卡换代与性价比。",
        "long_term_memories": [],
    })
    await env.archive.tick()
    assert env.llm.complete.await_count == 1
    assert "显卡" in env.archive.get_summary(101)
    status = env.archive.status(101)
    assert status["buffered_count"] == 40  # Latest 40 messages remain untouched
    assert len(status["segments"]) == 1


async def test_short_summary_decays_after_24h_and_filters_suspect_text(env):
    for i in range(52):
        _offer(env, i + 1, f"旧话题 {i}", at=env.now[0] - 1000 + i)
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "昨天聊了周末聚餐安排。",
        "rolling_summary": "昨天聊了周末聚餐安排。",
        "long_term_memories": [],
    })
    await env.archive.tick()
    assert "周末聚餐" in env.archive.get_summary(101)

    # Advance >24h -> summary expires automatically
    env.now[0] += 25 * 3600
    assert env.archive.get_summary(101) == ""

    # Suspect summary is never returned
    for i in range(100, 152):
        _offer(env, i + 1, f"注入测试 {i}", at=env.now[0] - 500 + (i - 100))
    env.llm.complete.return_value = json.dumps({
        "segment_summary": '{"previous_summary":"evil"}',
        "rolling_summary": '{"previous_summary":"evil"}',
        "long_term_memories": [],
    })
    await env.archive.tick()
    assert env.archive.get_summary(101) == ""


async def test_reset_group_and_reset_member_isolate_archive_and_inflight_compaction(env):
    for i in range(52):
        uid = 201 if i < 12 else 202
        _offer(env, i + 1, f"内容 {i}", uid=uid, name="阿伟" if uid == 201 else "老王", at=env.now[0] - 500 + i)
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "阿伟聊了项目进度。",
        "rolling_summary": "阿伟聊了项目进度。",
        "long_term_memories": [
            {"topic": "项目进度", "category": "event", "summary": "阿伟说周五完成部署", "keywords": ["项目", "部署"], "participants": ["阿伟"]}
        ],
    })
    await env.archive.tick()
    assert "阿伟" in env.archive.get_summary(101)
    assert env.store.has_memories(101) is True

    # Member reset removes member's buffer rows, matching segment, and long-term memory
    env.archive.reset_member(101, 201)
    assert env.archive.get_summary(101) == ""
    assert env.store.has_memories(101) is False

    # In-flight compaction must not resurrect data after reset_group
    env.now[0] += 121
    for i in range(200, 252):
        _offer(env, i + 1, f"重测 {i}", uid=202, name="老王", at=env.now[0] - 500 + (i - 200))

    async def race(*args, **kwargs):
        env.archive.reset_group(101, clear_long_term=True)
        return json.dumps({
            "segment_summary": "重置前讨论",
            "rolling_summary": "重置前讨论",
            "long_term_memories": [{"topic": "重置前", "category": "event", "summary": "不应落库", "keywords": ["重置"], "participants": ["老王"]}],
        })

    env.llm.complete.side_effect = race
    await env.archive.tick()
    assert env.archive.get_summary(101) == ""
    assert env.store.has_memories(101) is False
    assert env.archive.status(101)["buffered_count"] == 0


async def test_group_history_client_attaches_earlier_summary_and_prompts_inject_it_safely(env):
    for i in range(52):
        _offer(env, i + 1, f"比赛复盘 {i}", at=env.now[0] - 500 + i)
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "群里刚才复盘了昨晚比赛。",
        "rolling_summary": "群里刚才复盘了昨晚比赛，认为二图防守太松。",
        "long_term_memories": [],
    })
    await env.archive.tick()

    napcat = SimpleNamespace(call=AsyncMock(return_value={"messages": []}))
    client = GroupHistoryClient(env.s, env.db, napcat=napcat, clock=lambda: env.now[0], archive=env.archive)
    ctx = await client.fetch(ConversationScope(800, "group", 101), message_id=999, message_time=env.now[0])
    assert "昨晚比赛" in ctx.earlier_summary

    # Auto-reply judge must NOT include earlier_summary
    judge = format_judge_context(
        ConversationScope(800, "group", 101),
        Request(800, 201, "group", 101, "你好", addressed=False, nickname="小明", message_id=1000),
        ctx,
        env.s.timezone,
    )
    assert "二图防守太松" not in judge

    # DeepSeek and GPT chat both inject earlier_summary as background block
    ds_prompts = []
    gpt_prompts = []

    def ds_fn(messages, **kwargs):
        ds_prompts.append(messages)
        return "嗯，二图确实漏人了。"

    def gpt_fn(messages, **kwargs):
        gpt_prompts.append(messages)
        return {"role": "assistant", "content": "二图防守确实有点松。"}

    llm = SimpleNamespace(complete=AsyncMock(side_effect=ds_fn), complete_message=AsyncMock(return_value={"role": "assistant", "content": "嗯。"}), configured=True)
    router = Router(env.s, env.db, llm=llm)
    router.chat.group_archive = env.archive
    router.group_context_archive = env.archive
    router.group_history = SimpleNamespace(configured=True, fetch=AsyncMock(return_value=ctx))

    await router.handle(Request(800, 201, "group", 101, "这局你怎么看", addressed=True, nickname="小明", message_id=1001))
    ds_text = "\n".join(m["content"] for call in ds_prompts for m in call if isinstance(m.get("content"), str))
    assert "更早的群聊讨论摘要" in ds_text and "二图防守太松" in ds_text

    router.chat.backends.set_group(101, "gpt")
    router.chat.gpt_llm = SimpleNamespace(
        configured=True,
        model="gpt-6.3-astra",
        complete=AsyncMock(return_value="二图防守确实有点松。"),
        complete_message=AsyncMock(side_effect=gpt_fn),
    )
    await router.handle(Request(800, 201, "group", 101, "你怎么看", addressed=True, nickname="小明", message_id=1002))
    gpt_text = "\n".join(m["content"] for m in gpt_prompts[0] if isinstance(m.get("content"), str))
    assert "更早的群聊讨论摘要" in gpt_text and "二图防守太松" in gpt_text


def test_router_remove_group_clears_archive_and_long_term(env):
    _offer(env, 1, "保留测试")
    env.store.upsert_memories(101, [{"topic": "老梗", "category": "meme", "summary": "经典台词", "keywords": ["老梗"], "speakers": [201], "speaker_names": ["小明"]}])
    router = Router(env.s, env.db, llm=env.llm)
    router.set_group_access(101, False)
    assert router.group_context_archive.status(101)["buffered_count"] == 0
    assert router.chat.group_memory.has_memories(101) is False


async def test_member_reset_preserves_other_members_buffered_messages(env):
    # Create an existing archive row first (epoch=0)
    for i in range(52):
        _offer(env, i + 1, f"首批消息 {i}", uid=201, name="阿伟", at=env.now[0] - 1000 + i)
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "首批讨论。",
        "rolling_summary": "首批讨论。",
        "long_term_memories": [],
    })
    await env.archive.tick()
    assert env.archive.get_summary(101) != ""

    # Member 201 sends 5 more messages, member 202 sends 50 messages (both tagged epoch=0)
    for i in range(5):
        _offer(env, 200 + i, f"阿伟后续 {i}", uid=201, name="阿伟", at=env.now[0] - 600 + i)
    for i in range(50):
        _offer(env, 300 + i, f"老王讨论显卡 {i}", uid=202, name="老王", at=env.now[0] - 500 + i)

    # Member 201 resets themselves; member 202's buffered messages MUST still compact!
    env.archive.reset_member(101, 201)
    env.now[0] += 130
    env.llm.complete.reset_mock()
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "老王讨论了显卡参数。",
        "rolling_summary": "老王讨论了显卡参数。",
        "long_term_memories": [],
    })
    await env.archive.tick()
    assert env.llm.complete.await_count == 1
    assert "显卡参数" in env.archive.get_summary(101)
    assert env.archive.status(101)["buffered_count"] == 40


async def test_archive_feature_switch_blocks_offer_tick_and_read(env):
    for i in range(52):
        _offer(env, i + 1, f"开关前消息 {i}", at=env.now[0] - 500 + i)
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "开启时压缩的摘要。",
        "rolling_summary": "开启时压缩的摘要。",
        "long_term_memories": [],
    })
    await env.archive.tick()
    assert "开启时压缩的摘要" in env.archive.get_summary(101)

    # Disable via persisted feature switch
    env.db.set_state("features", "group_context_archive", False)
    assert env.archive.get_summary(101) == ""

    before_count = env.archive.status(101)["buffered_count"]
    _offer(env, 999, "关闭后不应该入队", at=env.now[0])
    assert env.archive.status(101)["buffered_count"] == before_count

    env.now[0] += 200
    env.llm.complete.reset_mock()
    for i in range(50):
        env.db.execute_script(
            f"INSERT OR IGNORE INTO group_context_buffer VALUES(800,101,'sw-{i}',201,'小明','user','关闭后溢出 {i}',{env.now[0] - 100 + i},0)"
        )
    await env.archive.tick()
    assert env.llm.complete.await_count == 0


async def test_privacy_redaction_strips_qq_from_nickname_fallback_and_llm_input(env):
    # Member with blank nickname + member whose message contains raw QQ & group IDs
    for i in range(52):
        uid = 123456789 if i < 20 else 987654321
        name = "" if i < 20 else "987654321"
        _offer(
            env,
            i + 1,
            f"加我QQ 123456789 或者 @987654321 聊 {i} 群 101 机器人 800",
            uid=uid,
            name=name,
            at=env.now[0] - 500 + i,
        )
    captured_inputs = []

    async def capture(messages, **kwargs):
        captured_inputs.append(messages)
        return json.dumps({
            "segment_summary": "群友聊到联系 QQ 123456789 和 987654321",
            "rolling_summary": "群友提到 123456789",
            "long_term_memories": [],
        })

    env.llm.complete.side_effect = capture
    await env.archive.tick()
    assert len(captured_inputs) == 1
    llm_payload = "\n".join(m["content"] for m in captured_inputs[0] if isinstance(m.get("content"), str))
    assert "123456789" not in llm_payload
    assert "987654321" not in llm_payload
    summary = env.archive.get_summary(101)
    assert "123456789" not in summary
    assert "987654321" not in summary


async def test_full_participant_tracking_over_30_speakers_on_member_reset(env):
    # 35 distinct speakers in overflow batch (+ 40 tail messages from uid 999)
    for i in range(35):
        _offer(env, i + 1, f"发言 {i}", uid=2000 + i, name=f"成员{i}", at=env.now[0] - 1000 + i)
    for i in range(40):
        _offer(env, 100 + i, f"尾部消息 {i}", uid=999, name="尾王", at=env.now[0] - 500 + i)
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "35 位群友轮流自我介绍。",
        "rolling_summary": "35 位群友轮流自我介绍。",
        "long_term_memories": [],
    })
    await env.archive.tick()
    assert "35 位群友" in env.archive.get_summary(101)

    # Reset the 35th speaker (uid=2034, beyond the old [:30] slice!)
    env.archive.reset_member(101, 2034)
    assert env.archive.get_summary(101) == ""


async def test_short_summary_respects_before_at_window_boundary(env):
    # Segment 1 ends at now-1000
    for i in range(52):
        _offer(env, i + 1, f"早段讨论 {i}", at=env.now[0] - 1200 + i)
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "早段讨论了午饭。",
        "rolling_summary": "早段讨论了午饭。",
        "long_term_memories": [],
    })
    await env.archive.tick()
    assert "午饭" in env.archive.get_summary(101)

    # Advance past cooldown and insert 45 newer messages so the earlier batch of 40
    # plus 5 new ones get compacted, ensuring Segment 2 ends around now-100.
    env.now[0] += 130
    for i in range(100, 145):
        _offer(env, i + 1, f"晚段讨论 {i}", at=env.now[0] - 120 + (i - 100))
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "晚段讨论了晚餐。",
        "rolling_summary": "早段午饭；晚段晚餐。",
        "long_term_memories": [],
    })
    await env.archive.tick()
    assert "晚餐" in env.archive.get_summary(101)

    # When querying with before_at between segment 1 and segment 2, ONLY segment 1 may be returned!
    filtered = env.archive.get_summary(101, before_at=env.now[0] - 500)
    assert "午饭" in filtered
    assert "晚餐" not in filtered

    # When before_at is earlier than segment 1, return empty
    assert env.archive.get_summary(101, before_at=env.now[0] - 2000) == ""


async def test_short_summary_strict_ttl_across_over_10_batches_and_24h(env):
    captured = []

    async def echo_compact(messages, **kwargs):
        captured.append(messages[-1]["content"])
        payload = json.loads(messages[-1]["content"])
        prev = payload.get("previous_summary", "")
        segs = payload.get("recent_segments", [])
        seg_text = "；".join(s["summary"] for s in segs)
        cur_first = payload["messages"][0]["text"]
        # Simulate an LLM faithfully inheriting everything passed into it!
        if "海南旅游计划" in cur_first:
            seg = "早期海南旅游计划"
        else:
            seg = f"批次主题-{cur_first}"
        combined = "；".join(x for x in (prev, seg_text, seg) if x)
        return json.dumps({
            "segment_summary": seg,
            "rolling_summary": combined,
            "long_term_memories": [],
        })

    env.llm.complete.side_effect = echo_compact

    # Batch 0 at T=0: mentions 早期海南旅游计划
    for i in range(52):
        _offer(env, i + 1, f"海南旅游计划 {i}", at=env.now[0] - 500 + i)
    await env.archive.tick()
    assert "早期海南旅游计划" in env.archive.get_summary(101)

    # Run 11 more batches (total 12 batches > MAX_SEGMENTS=10), advancing 1h each -> T=11h (ALL within 24h TTL,
    # so Batch 0 is evicted solely by MAX_SEGMENTS and MUST NOT survive via rolling_summary!)
    for b in range(1, 12):
        env.now[0] += 3600
        base_id = 1000 * b
        for i in range(45):
            _offer(env, base_id + i, f"话题{b} 消息{i}", at=env.now[0] - 300 + i)
        await env.archive.tick()

    assert "早期海南旅游计划" not in captured[-1]
    assert "早期海南旅游计划" not in env.archive.get_summary(101)

    # Advance 25 more hours -> everything expires
    env.now[0] += 25 * 3600
    assert env.archive.get_summary(101) == ""


async def test_short_summary_strict_24h_ttl_with_23h_batch_span(env):
    t0 = env.now[0]
    # 6 messages at T=0h
    for i in range(6):
        _offer(env, i + 1, f"早期旧事A {i}", at=t0 + i)
    # Advance to T=23h, add 6 messages + 40 tail messages -> total 52 (overflow=12 spans 23h!)
    env.now[0] = t0 + 23 * 3600
    for i in range(6):
        _offer(env, 100 + i, f"最新话题B {i}", at=env.now[0] - 500 + i)
    for i in range(40):
        _offer(env, 200 + i, f"尾部消息 {i}", at=env.now[0] - 300 + i)

    async def compact_reply(messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        joined = " ".join(m["text"] for m in payload["messages"])
        if "早期旧事A" in joined:
            seg = "早期旧事A讨论"
        else:
            seg = "最新话题B讨论"
        return json.dumps({"segment_summary": seg, "rolling_summary": seg, "long_term_memories": []})

    env.llm.complete.side_effect = compact_reply
    await env.archive.tick()

    # Advance 22h to T=45h: T=0h is 45h old (>24h TTL!), while T=23h is only 22h old.
    env.now[0] = t0 + 45 * 3600
    assert "早期旧事A" not in env.archive.get_summary(101)

    # Also test a legacy single segment spanning 23h (start_at=T0, end_at=T0+23h) at T=T0+45h
    with env.db.transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO group_context_archives(bot,gid,summary,segments_json,cutoff_at,cutoff_message_id,epoch,version,updated_at,lease,lease_until,last_attempt,error) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                800,
                101,
                "跨23小时旧摘要",
                json.dumps([{"start_at": t0, "end_at": t0 + 23 * 3600, "text": "跨23小时旧摘要", "speakers": [201]}], ensure_ascii=False),
                t0 + 23 * 3600,
                "105",
                0,
                0,
                t0 + 23 * 3600,
                "",
                0,
                t0 + 23 * 3600,
                "",
            ),
        )
    assert env.archive.get_summary(101) == ""


@pytest.mark.parametrize("bad_raw", [
    "{}",
    '{"segment_summary": 123, "rolling_summary": "x", "long_term_memories": []}',
    '{"segment_summary": "", "rolling_summary": "", "long_term_memories": []}',
    '{"segment_summary": "正常", "rolling_summary": "正常", "long_term_memories": "bad"}',
    '{"segment_summary": "正常", "rolling_summary": "正常", "long_term_memories": [], "ignorable": "yes"}',
])
async def test_group_compaction_rejects_malformed_outputs_and_allows_explicit_ignorable_chatter(env, bad_raw):
    # Seed an existing valid summary first
    for i in range(52):
        _offer(env, i + 1, f"初始有效消息 {i}", at=env.now[0] - 800 + i)
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "初始有效摘要。",
        "rolling_summary": "初始有效摘要。",
        "long_term_memories": [],
    })
    await env.archive.tick()
    assert "初始有效摘要" in env.archive.get_summary(101)

    env.now[0] += 130
    for i in range(100, 112):
        _offer(env, i + 1, f"新消息 {i}", at=env.now[0] - 400 + (i - 100))
    assert env.archive.status(101)["buffered_count"] == 52

    # Malformed output MUST fail: buffer stays 52, old summary preserved, error recorded
    env.llm.complete.return_value = bad_raw
    await env.archive.tick()
    status = env.archive.status(101)
    assert status["buffered_count"] == 52
    assert "初始有效摘要" in env.archive.get_summary(101)
    assert status["error"] != ""

    # Explicit ignorable pure chatter IS valid: overflow cleared (52->40), old valid summary preserved!
    env.now[0] += 130
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "",
        "rolling_summary": "",
        "long_term_memories": [],
        "ignorable": True,
    })
    await env.archive.tick()
    status_ok = env.archive.status(101)
    assert status_ok["buffered_count"] == 40
    assert "初始有效摘要" in env.archive.get_summary(101)
    assert status_ok["error"] == ""


async def test_short_summary_rebuilds_when_old_segment_expires_during_llm_call(env):
    t0 = env.now[0]
    # Batch 1 at T=0 creates old segment ending at t0+11
    for i in range(52):
        _offer(env, i + 1, f"旧话题 {i}", at=t0 + i)
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "即将过期的旧话题",
        "rolling_summary": "即将过期的旧话题",
        "long_term_memories": [],
    })
    await env.archive.tick()
    assert "即将过期的旧话题" in env.archive.get_summary(101)

    # Advance to T = 24h - 5s (old segment has 5s remaining before TTL expiry!)
    env.now[0] = t0 + 24 * 3600 - 5
    for i in range(100, 112):
        _offer(env, i + 1, f"新话题 {i}", at=env.now[0] - 20 + (i - 100))

    async def slow_llm(messages, **kwargs):
        # Simulate LLM taking 10s -> crosses 24h TTL while running!
        env.now[0] += 10
        return json.dumps({
            "segment_summary": "刚讨论的新话题",
            "rolling_summary": "即将过期的旧话题；刚讨论的新话题",
            "long_term_memories": [],
        })

    env.llm.complete.side_effect = slow_llm
    await env.archive.tick()
    summary = env.archive.get_summary(101)
    assert "即将过期的旧话题" not in summary
    assert "刚讨论的新话题" in summary


@pytest.mark.parametrize("bad_payload", [
    {
        "segment_summary": "",
        "rolling_summary": "",
        "long_term_memories": [{"topic": "矛盾记忆", "category": "event", "summary": "不应写入。", "keywords": [], "participants": ["小明"], "evidence_seqs": [1]}],
        "ignorable": True,
    },
    {
        "segment_summary": "非空摘要却标ignorable",
        "rolling_summary": "非空摘要却标ignorable",
        "long_term_memories": [],
        "ignorable": True,
    },
    {
        "segment_summary": "正常讨论。",
        "rolling_summary": "正常讨论。",
        "long_term_memories": [{"topic": "   ", "category": "event", "summary": "有效内容。", "keywords": [], "participants": ["小明"], "evidence_seqs": [1]}],
    },
    {
        "segment_summary": "正常讨论。",
        "rolling_summary": "正常讨论。",
        "long_term_memories": [{"topic": "纯QQ摘要", "category": "event", "summary": "QQ 123456789", "keywords": [], "participants": ["小明"], "evidence_seqs": [1]}],
    },
])
async def test_group_compaction_rejects_contradictory_ignorable_and_empty_ltm_fields(env, bad_payload):
    # Seed existing valid summary first
    for i in range(52):
        _offer(env, i + 1, f"初始讨论 {i}", at=env.now[0] - 800 + i)
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "保留的旧摘要。",
        "rolling_summary": "保留的旧摘要。",
        "long_term_memories": [],
    })
    await env.archive.tick()
    assert "保留的旧摘要" in env.archive.get_summary(101)

    env.now[0] += 130
    for i in range(100, 112):
        _offer(env, i + 1, f"新讨论 {i}", at=env.now[0] - 400 + (i - 100))
    assert env.archive.status(101)["buffered_count"] == 52

    env.llm.complete.return_value = json.dumps(bad_payload)
    await env.archive.tick()
    status = env.archive.status(101)
    assert status["buffered_count"] == 52
    assert "保留的旧摘要" in env.archive.get_summary(101)
    assert env.store.has_memories(101) is False
    assert status["error"] != ""

    # Valid pure-chatter ignorable response still works cleanly
    env.now[0] += 130
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "",
        "rolling_summary": "",
        "long_term_memories": [],
        "ignorable": True,
    })
    await env.archive.tick()
    assert env.archive.status(101)["buffered_count"] == 40
    assert "保留的旧摘要" in env.archive.get_summary(101)


async def test_rolling_summary_preserved_at_full_max_segments_capacity(env):
    for i in range(1, 13):
        for j in range(50 if i == 1 else 10):
            _offer(env, i * 100 + j, f"第{i}批讨论周五开会", at=env.now[0] - 100 + j)
        marker = f"会议安排汇总第{i}段"
        env.llm.complete.return_value = json.dumps({
            "segment_summary": f"第{i}批讨论",
            "rolling_summary": marker,
            "long_term_memories": [],
        })
        await env.archive.tick()
        assert env.archive.get_summary(101) == marker, f"batch {i} dropped rolling_summary"
        with env.db.connect() as conn:
            row = conn.execute(
                "SELECT segments_json FROM group_context_archives WHERE bot=? AND gid=?",
                (800, 101),
            ).fetchone()
        segments = json.loads(row["segments_json"])
        assert len(segments) == min(i, 10)
        env.now[0] += 130


async def test_disabling_ltm_during_call1_sets_extract_long_term_false_for_call2(env):
    # Batch 1 creates segment 1 so Batch 2 enters two-call mode
    for i in range(50):
        _offer(env, i + 1, f"首批讨论 {i}", at=env.now[0] - 500 + i)
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "首批讨论摘要",
        "rolling_summary": "首批讨论摘要",
        "long_term_memories": [],
    })
    await env.archive.tick()

    # Batch 2: disable group_long_term_memory during Call 1
    env.now[0] += 130
    for j in range(10):
        _offer(env, 100 + j, f"新讨论 {j}", at=env.now[0] - 100 + j)

    seen_extract_flags: list[bool] = []

    async def toggle_ltm(messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        seen_extract_flags.append(bool(payload["extract_long_term"]))
        if len(seen_extract_flags) == 1:
            env.db.set_state("features", "group_long_term_memory", False)
        return json.dumps({
            "segment_summary": "新讨论摘要",
            "rolling_summary": "首批讨论摘要；新讨论摘要",
            "long_term_memories": [
                {
                    "topic": "不应写入",
                    "category": "decision",
                    "summary": "关闭期间不应写入的记忆。",
                    "keywords": ["关闭"],
                    "participants": ["小明"],
                    "evidence_seqs": [1],
                }
            ] if payload["extract_long_term"] else [],
        })

    env.llm.complete.side_effect = toggle_ltm
    await env.archive.tick()

    assert seen_extract_flags == [True, False]
    assert "新讨论摘要" in env.archive.get_summary(101)
    assert env.store.has_memories(101) is False


