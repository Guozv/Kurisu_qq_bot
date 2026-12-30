import json

import pytest

from test_compaction_retry import add, db_values, env
from test_memory_candidates import item, segment


def claim(ref, quote):
    return dict(
        item("课程"),
        evidence=[{"id": ref, "quote": quote}],
        publisher_id=ref,
        summary="周六上课",
        publisher=999,
        evidence_seqs=[1],
        start_at=1,
    )


async def test_unique_quote_can_fix_id_and_attribution_without_a_second_call(env):
    add(env, 710, 1, "现在周五上课", uid=202)
    add(env, 711, 41, "改为　周六上课！", uid=203)
    env.llm.complete.return_value = segment(claim("M1", "改为周六上课!"))
    await env.archive.tick()
    body = json.loads(env.llm.complete.await_args.args[0][-1]["content"])
    assert [r["id"] for r in body["messages"]] == ["M1", "M2"]
    assert db_values(env, "SELECT publisher,evidence_ids_json,start_at FROM group_long_term_memories") == [
        (203, '["711"]', env.now[0] - 900)
    ]
    assert env.llm.complete.await_count == 1
    assert db_values(env, "SELECT n FROM group_memory_metrics_daily WHERE metric='realigned'") == [(1,)]


@pytest.mark.parametrize(
    "quote,ref", [("周六上课", "M9"), ("周日上课", "M1"), ("", "M1"), ("周六", "bad"), (None, "M1")]
)
async def test_ambiguous_or_missing_evidence_cannot_fall_back_to_untrusted_numbers(env, quote, ref):
    add(env, 1, 42, "周六上课")
    env.llm.complete.return_value = segment(claim(ref, quote))
    await env.archive.tick()
    assert env.archive.get_summary(101)
    assert not env.store.has_memories(101)
    assert db_values(env, "SELECT count(*) FROM group_memory_candidates") == [(1,)]


async def test_bot_only_quote_rejected_and_previous_batch_quotes_cannot_cross(env):
    from packages.core.chat import ConversationScope

    env.archive.offer_bot_reply(ConversationScope(800, "group", 101), "bot", "周六上课", at=env.now[0] - 940)
    add(env, 1, 41, "要再看看")
    env.llm.complete.return_value = segment(claim("M1", "周六上课"))
    await env.archive.tick()
    assert env.archive.status(101)["error"] == "nonhuman_evidence"
    assert not env.store.has_memories(101)


def test_projected_text_is_the_only_valid_source():
    from packages.core.compaction_protocol import parse, Rejected

    raw = segment(claim("M1", "周六上课"))

    def check(text):
        return parse(
            raw, "segment", True, (), 180, 700, {1}, 1, isolate=True, messages=[{"seq": 1, "text": text}]
        )[2][0]

    assert isinstance(check("没有此内容"), Rejected)
    ok = check("周六上课")
    assert ok["evidence_seqs"] == [1] and "evidence" not in ok
