import json

from test_compaction_retry import add, db_values, env
from test_memory_candidates import item, segment


async def test_placeholders_preserve_live_window_and_cost_no_calls(env):
    add(env, 1000, 50, "[图片]")
    await env.archive.tick()
    env.llm.complete.assert_not_awaited()
    assert env.archive.status(101)["buffered_count"] == 40
    assert not db_values(env, "SELECT * FROM group_compaction_retry")
    env.now[0] += 19 * 3600
    await env.archive.tick()
    env.llm.complete.assert_not_awaited()
    assert env.archive.status(101)["buffered_count"] == 40
    assert len(db_values(env, "SELECT * FROM group_quiet_extracted")) == 40


async def test_mixed_placeholders_are_not_evidence(env):
    add(env, 1, 1, "[图片]")
    add(env, 2, 41, "图里讲的是金牌")
    env.llm.complete.return_value = segment(item("奖牌", 1))
    await env.archive.tick()
    assert not env.store.has_memories(101)
    assert env.archive.status(101)["error"] == "nonhuman_evidence"


async def test_with_history_only_synthesis_extracts_and_summary_is_isolated(env):
    add(env, 100, 50, "周末讨论")
    env.llm.complete.return_value = segment()
    await env.archive.tick()
    env.now[0] += 121
    add(env, 200, 10, "昨天开会")
    env.llm.complete.side_effect = [
        '{"kind":"segment","segment_summary":"周末安排"}',
        json.dumps(dict(kind="merge", rolling_summary="周末讨论", long_term_memories=[item("讨论", 1)])),
    ]
    await env.archive.tick()
    calls = env.llm.complete.await_args_list
    assert len(calls) == 3
    assert "long_term_memories" not in calls[1].args[0][0]["content"]
    assert not json.loads(calls[1].args[0][1]["content"])["recent_segments"]
    assert "long_term_memories" in calls[2].args[0][0]["content"]
    assert env.store.has_memories(101)
