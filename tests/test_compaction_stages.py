import json

import pytest

from packages.core import compaction_protocol
from packages.core.group_context_history import GroupContextArchive
from services.admin_web.chat_runtime import dashboard
from test_compaction_retry import add, db_values, env

SKIP = '{"kind":"ignore"}'
SEGMENT = json.dumps(dict(kind="segment", segment_summary="周末去爬山", long_term_memories=[]))
MERGE = json.dumps(dict(kind="merge", rolling_summary="周末爬山，记得带水", long_term_memories=[]))


def metrics(env):
    return dashboard(env.s, env.db, 101, 1, "group", now=env.now[0])


@pytest.mark.parametrize("stage,data", [
    ("merge", SKIP), ("quiet", SEGMENT), ("segment", MERGE),
    ("segment", '{"kind":"ignore","segment_summary":"不能覆盖"}'),
    ("segment", '{"ignorable":true,"segment_summary":"","rolling_summary":"不能覆盖","long_term_memories":[]}'),
    ("merge", '{"kind":"merge","rolling_summary":"","long_term_memories":[]}'),
    ("quiet", '{"kind":"quiet","ignorable":true,"long_term_memories":[]}'),
    ("segment", '{"kind":"segment","segment_summary":"内容"}'),
])
def test_contract_is_mutually_exclusive(stage, data):
    with pytest.raises(ValueError):
        compaction_protocol.parse(data, stage, True, (), 180, 700)


async def fail_merge(env):
    add(env, 100, 50, "第一次")
    env.llm.complete.side_effect = [SEGMENT, SEGMENT, "{}"]
    await env.archive.tick()
    env.now[0] += 121
    add(env, 200, 10, "第二次")
    await env.archive.tick()
    assert db_values(env, "SELECT segment FROM group_compaction_stages") == [("周末去爬山",)]
    assert env.llm.complete.await_count == 3
    env.now[0] += 121


async def test_merge_retry_is_source_bound_and_survives_restart(env):
    await fail_merge(env)
    env.llm.complete.side_effect = [MERGE]
    archive = GroupContextArchive(env.s, env.db, env.llm, clock=lambda: env.now[0])
    await archive.tick()
    assert env.llm.complete.await_count == 4
    assert archive.get_summary(101) == "周末爬山，记得带水"
    assert metrics(env)["lifecycle"]["recovery_rate"] == 100
    assert not db_values(env, "SELECT * FROM group_compaction_stages")


async def test_reset_or_expiry_purges_saved_segment(env):
    await fail_merge(env)
    env.archive.reset_member(101, 201)
    assert not db_values(env, "SELECT * FROM group_compaction_stages")
    assert not db_values(env, "SELECT * FROM group_context_buffer")


async def test_bounded_retry_and_later_work(env):
    add(env, 100, 41, "失败批次")
    env.llm.complete.return_value = "{}"
    for _ in range(6):
        await env.archive.tick()
        env.now[0] += 600
    assert env.llm.complete.await_count == 3
    assert metrics(env)["lifecycle"]["exhausted"] == 1
    assert not db_values(env, "SELECT * FROM group_compaction_retry")
    env.llm.complete.return_value = SKIP
    add(env, 200, 10, "新消息")
    await env.archive.tick()
    assert env.archive.status(101)["buffered_count"] == 40


async def test_early_extraction_and_true_expiry_are_distinct_on_ingress(env):
    add(env, 1, 1, "低频群", age=23*3600)
    env.llm.complete.return_value = '{"kind":"quiet","long_term_memories":[]}'
    await env.archive.tick()
    add(env, 2, 1, "未处理", age=23*3600)
    assert metrics(env)["backlog"]["urgent_unprocessed"] == 1
    env.now[0] += 3601
    add(env, 3, 1, "进入时清理", age=1)
    await env.archive.tick()
    data = metrics(env)
    assert data["expired"] == 2
    assert data["lifecycle"]["expired_unprocessed"] == data["lifecycle"]["extracted"] == 1
    assert data["backlog"]["unprocessed"] == 1


async def test_quiet_exhaustion_keeps_window_without_double_counting_expiry(env):
    add(env, 1, 1, "低频群", age=19*3600)
    env.llm.complete.return_value = "{}"
    for _ in range(5):
        await env.archive.tick()
        env.now[0] += 600
    assert env.llm.complete.await_count == 3
    assert env.archive.status(101)["buffered_count"] == 1
    assert metrics(env)["backlog"]["retry_rows"] == 0
    env.now[0] += 5*3600
    await env.archive.tick()
    assert metrics(env)["lifecycle"]["expired_unprocessed"] == 0
    assert metrics(env)["lifecycle"]["exhausted"] == 1


@pytest.mark.parametrize("seqs", [None, [], [True], [2], [1, 2]])
async def test_new_contract_requires_human_evidence_before_acknowledging_batch(env, seqs):
    add(env, 100, 41, "你好")
    claim = dict(category="event", topic="无依据", summary="周五聚会", evidence_seqs=seqs)
    env.llm.complete.return_value = json.dumps(dict(
        kind="segment", segment_summary="周五聚会", long_term_memories=[claim]))
    await env.archive.tick()
    assert not env.store.has_memories(101)
    assert env.archive.status(101)["buffered_count"] == 41
    expected = "invalid_evidence_index" if seqs else "missing_human_evidence"
    assert env.archive.status(101)["error"] == expected


async def test_evidence_whitelist_skips_bot_and_repairs_only_valid_references(env):
    from packages.core.chat import ConversationScope
    env.archive.offer_bot_reply(ConversationScope(800, "group", 101), "bot", "机器人说法", at=env.now[0]-920)
    add(env, 100, 41, "周五有讲座")
    claim = dict(category="event", topic="讲座", summary="周五有讲座", evidence_seqs=[1])
    def answer():
        return json.dumps(dict(kind="segment", segment_summary="讨论讲座", long_term_memories=[claim]))
    env.llm.complete.return_value = answer()
    await env.archive.tick()
    prompt = env.llm.complete.await_args.args[0][0]["content"]
    assert "群友消息编号仅有 [2]" in prompt
    assert env.archive.status(101)["error"] == "nonhuman_evidence"
    assert not env.store.has_memories(101)
    env.now[0] += 121
    claim["evidence_seqs"] = [2]
    env.llm.complete.return_value = answer()
    await env.archive.tick()
    assert env.store.has_memories(101)
    assert metrics(env)["lifecycle"]["recovered"] == 1
