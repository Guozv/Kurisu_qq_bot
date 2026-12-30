"""Isolated, synthetic evidence and retry tests. Never contact a provider."""

import json

import pytest

from test_compaction_retry import add, db_values, env


def item(topic, *seqs):
    return dict(topic=topic, summary=topic, evidence_seqs=list(seqs), category="event")


def segment(*items):
    return json.dumps(dict(kind="segment", segment_summary="周末安排", long_term_memories=list(items)))


def topics(env):
    return db_values(env, "SELECT topic FROM group_long_term_memories ORDER BY topic")


async def partial(env):
    add(env, 100, 1, "周五开会")
    add(env, 101, 1, "周六聚餐", uid=202)
    add(env, 102, 41, "周日爬山")
    env.llm.complete.return_value = segment(item("周五开会", 1), item("周六聚餐", 99), item("周日爬山", 3))
    await env.archive.tick()


async def test_partial_acceptance_is_atomic_and_retry_replays_only_failed_candidate(env):
    await partial(env)
    assert "周末安排" in env.archive.get_summary(101)
    assert len(topics(env)) == 2 and ("周六聚餐",) not in topics(env)
    assert db_values(env, "SELECT reason FROM group_memory_candidates") == [("invalid_evidence_index",)]
    assert not db_values(env, "SELECT * FROM group_compaction_retry")
    env.now[0] += 121
    env.llm.complete.return_value = segment(item("周六聚餐", 2))
    await env.archive.tick()
    body = json.loads(env.llm.complete.await_args.args[0][-1]["content"])
    assert body["repair_topic"] == "周六聚餐" and not body["recent_segments"]
    assert len(topics(env)) == 3
    assert not db_values(env, "SELECT * FROM group_memory_candidates")
    assert len(env.archive.status(101)["segments"]) == 1
    add(env, 100, 3, "重投")
    await env.archive.tick()
    assert env.archive.status(101)["buffered_count"] == 40
    assert env.llm.complete.await_count == 2


@pytest.mark.parametrize("reset", ["member", "group", "short", "long", "revoke"])
async def test_pending_erasure_survives_inflight_result(env, reset):
    from apps.qqbot.router import Router

    await partial(env)
    env.now[0] += 121

    async def reply(*args, **kwargs):
        if reset == "member":
            env.archive.reset_member(101, 202)
        elif reset == "group":
            env.archive.reset_group(101)
        elif reset == "short":
            env.archive.clear_short(101)
        elif reset == "long":
            env.store.reset_group(101)
        else:
            Router(env.s, env.db, llm=env.llm).set_group_access(101, False)
        return segment(item("周六聚餐", 2))

    env.llm.complete.side_effect = reply
    await env.archive.tick()
    assert env.llm.complete.await_count == 2
    assert ("周六聚餐",) not in topics(env)
    assert not db_values(env, "SELECT * FROM group_memory_candidates")
    assert not db_values(env, "SELECT * FROM group_memory_processing WHERE held=1")


async def test_sql_failure_rolls_back_summary_candidates_and_successful_siblings(env):
    with env.db.transaction() as conn:
        conn.execute(
            "CREATE TRIGGER fail_claim BEFORE INSERT ON group_memory_candidates "
            "BEGIN SELECT RAISE(ABORT,'synthetic'); END;"
        )
    await partial(env)
    assert not topics(env) and not env.archive.get_summary(101)
    assert env.archive.status(101)["buffered_count"] == 43
    with env.db.transaction() as conn:
        conn.execute("DROP TRIGGER fail_claim")
    env.now[0] += 121
    await env.archive.tick()
    assert len(topics(env)) == 2


async def test_daily_snapshot_keeps_accepted_memory_but_no_retry_text(env, tmp_path):
    from contextlib import closing
    import sqlite3
    from packages.core.maintenance import backup

    await partial(env)
    backup(env.db, tmp_path, "snapshot")
    with closing(sqlite3.connect(tmp_path / "bot-snapshot.sqlite3")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM group_long_term_memories").fetchone() == (2,)
        for table in ("group_context_buffer", "group_memory_candidates", "group_memory_processing"):
            assert conn.execute("SELECT COUNT(*) FROM " + table).fetchone() == (0,)
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize("action", ["delete", "confirm", "invalidate"])
async def test_manual_review_dismisses_stale_repairs_of_same_topic(env, action):
    await partial(env)
    env.store.upsert_memories(
        101, [{"topic": "周六聚餐", "summary": "已核对", "category": "event", "speakers": [201]}]
    )
    (mid,) = db_values(env, "SELECT id FROM group_long_term_memories WHERE topic='周六聚餐'")[0]
    if action == "delete":
        assert env.store.delete_item(101, mid)
    else:
        assert env.store.manage_item(101, mid, action)
    assert not db_values(env, "SELECT * FROM group_memory_candidates")
    assert env.archive.status(101)["buffered_count"] == 40
