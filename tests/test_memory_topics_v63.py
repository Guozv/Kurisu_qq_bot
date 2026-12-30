import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.router import Request
from packages.core.semantic_memory import SemanticMemory
from test_compaction_retry import add, db_values, env as env
from test_memory_candidates import segment
from test_memory_evidence_v63 import cited


def message(e, mid, text, uid, *, reply=None, age=2000):
    e.archive.offer(
        Request(
            800,
            uid,
            "group",
            101,
            text,
            addressed=False,
            nickname={201: "小明", 202: "小王", 203: "小红", 204: "小李"}[uid],
            message_id=mid,
            message_time=e.now[0] - age,
            reply_message_id=reply,
        )
    )


@pytest.mark.parametrize("fallback", [True, False])
async def test_interleaved_topics_explicit_reply_and_fallback(env, fallback):
    semantic = (
        SimpleNamespace(ready=True, topic_vectors=AsyncMock(side_effect=RuntimeError()))
        if fallback
        else SemanticMemory(env.store)
    )
    if not fallback and not await semantic.warmup():
        semantic.close()
        pytest.skip("needs pinned BGE")
    env.archive.semantic = semantic
    lines = [
        ("周六去聚餐吗", 201, None),
        ("4090 显存还是不够", 202, None),
        ("我可以", 203, None),
        ("换成 5090", 204, None),
        ("那就晚上六点", 201, 101),
        ("4090 我也不够", 201, 102),
    ]
    for i, (text, uid, reply) in enumerate(lines, 101):
        message(env, i, text, uid, reply=reply, age=500 - i)
    add(env, 500, 40, "窗口", age=20)
    env.llm.complete.return_value = segment(
        cited("聚餐", "周六去聚餐", "周六去聚餐", participants=["小王", "小明"]),
        cited("显卡", "4090 显存不够", "显存", ref="M2", participants=["小明", "小红", "小王"]),
    )
    try:
        await env.archive.tick()
        payload = json.loads(env.llm.complete.await_args.args[0][1]["content"])
        messages = payload["messages"]
        assert [r["thread"] for r in messages] == ["T1", "T2", "T1", "T2", "T1", "T2"]
        assert messages[4]["reply_to"] == "M1" and messages[5]["reply_to"] == "M2"
        assert not any("101" in str(m["reply_to"]) for m in messages if "reply_to" in m)
        assert env.llm.complete.await_count == 1
        items = env.store.list_items(101)["items"]
        assert "小红" not in next(r for r in items if r["topic"] == "显卡")["participants"]
        assert not db_values(env, "SELECT * FROM group_topic_edges")
        assert len(env.archive.status(101)["segments"][0]["threads"]) == 2
    finally:
        if not fallback:
            semantic.close()


async def test_reference_half_hour_earlier_no_leak_into_isolated_pass_and_reset(env):
    message(env, 30001, "服务器打算用 4090", 201, age=2400)
    message(env, 30002, "那换成 5090 呢", 202, reply=30001, age=500)
    add(env, 40000, 39, "窗口", age=100)
    env.llm.complete.return_value = segment(cited("显卡", "考虑 4090", "4090"))
    await env.archive.tick()
    env.now[0] += 121
    add(env, 50000, 1, "窗口", age=20)
    seen = []

    async def reply(messages, **kwargs):
        p = json.loads(messages[1]["content"])
        seen.append(p)
        if p["recent_segments"]:
            return json.dumps(dict(kind="merge", rolling_summary="显卡讨论", long_term_memories=[]))
        return '{"kind":"segment","segment_summary":"讨论换显卡"}'

    env.llm.complete.side_effect = reply
    await env.archive.tick()
    assert len(seen) == 2 and not seen[0]["recent_segments"]
    assert not any(word in str(seen[0]) for word in ("4090", "30001", "小明"))
    assert seen[1]["recent_segments"][0]["related_threads"] == ["T1"]
    assert "30001" not in str(seen)
    env.archive.reset_member(101, 201)
    assert "小明" not in str(env.archive.status(101)) and "4090" not in env.archive.get_summary(101)


async def test_disabling_topics_removes_annotations_and_raw_edges(env):
    env.db.set_state("chat_controls", "800:group:101", {"topics": False})
    message(env, 301, "开会", 201)
    message(env, 302, "来了", 203, reply=301)
    add(env, 500, 40, "窗口", age=1)
    env.llm.complete.return_value = segment()
    await env.archive.tick()
    body = json.loads(env.llm.complete.await_args.args[0][1]["content"])
    assert all("thread" not in m and "reply_to" not in m for m in body["messages"])
    assert not db_values(env, "SELECT * FROM group_topic_edges")


def test_continuation_requires_unique_matching_context():
    from packages.core.memory_topics import continuation

    assert "显卡" in continuation("那换成5090呢", "今晚去聚餐。显卡显存不够。")
    assert not continuation("那换成5090呢", "显卡价格上涨。显卡显存不够。")
    assert not continuation("那多少钱", "显卡讨论。今晚聚餐。")


async def test_two_open_questions_are_not_resolved_by_proximity(env):
    message(env, 101, "周六去聚餐吗", 201)
    message(env, 102, "周六要去参加比赛吗", 202)
    message(env, 103, "我可以", 203)
    add(env, 104, 40, "窗口", age=10)
    env.llm.complete.return_value = segment()
    await env.archive.tick()
    rows = json.loads(env.llm.complete.await_args.args[0][1]["content"])["messages"]
    assert len({r["thread"] for r in rows}) == 3


async def test_reset_during_local_encoding_invalidates_cloud_request(env):
    async def reset(texts):
        env.archive.reset_member(101, 201)
        return None

    env.archive.semantic = SimpleNamespace(ready=True, topic_vectors=reset)
    add(env, 100, 50, "讨论活动")
    await env.archive.tick()
    assert env.llm.complete.await_count == 0
    assert not db_values(env, "SELECT * FROM group_topic_edges")
    assert not env.archive.get_summary(101)


async def test_fixed_topic_pairs_without_model_calls():
    from packages.core.memory_topics import cluster

    # Hold the turn lengths and speakers fixed, change subject order. Compare partitions, not names.
    dialogues = [
        ("今晚去吃饭吗", "聚餐的地方定了", "这张显卡多大显存", "4090行么"),
        ("明天校队比赛", "决赛几点开打", "明天选课了吗", "课程冲突了"),
        ("例会安排出来了", "会议在西区", "春游出发", "订票了"),
        ("数据结构考试范围", "数据结构考试的复习资料", "宿舍搬迁流程", "宿舍搬迁时间"),
        ("刚做完单元测试", "单元测试还没通过", "下周项目答辩", "项目答辩用什么"),
    ]
    expected = [0, 1, 0, 1]
    probes = []
    for a, b, c, d in dialogues:
        for texts in ([a, c, b, d], [c, a, d, b]):
            source = SimpleNamespace(
                transcript=[{"text": text} for text in texts],
                rows=[dict(message_id=str(i), speaker_id=201 + i, role="user", at=100 + i) for i in range(4)],
            )
            await cluster(source)
            for n in (2, 3):
                probes.append(
                    source.transcript[n]["thread"] == source.transcript[expected[n]]["thread"]
                    and source.transcript[n]["thread"] != source.transcript[1 - expected[n]]["thread"]
                )
    print(f"topic assignments={sum(probes)}/{len(probes)}")
    assert sum(probes) / len(probes) >= 0.90, probes
