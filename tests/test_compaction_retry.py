import test_group_context_history as base
from test_group_context_history import _offer
import json
import pytest
from contextlib import closing
from packages.core import chat_runtime
from apps.qqbot.router import Router

env = base.env


def result(summary="正常主题"):
    return json.dumps(dict(segment_summary=summary, rolling_summary=summary, long_term_memories=[]))


def db_values(env, query):
    with closing(env.db.connect()) as conn:
        return [tuple(r) for r in conn.execute(query)]


def add(env, base, size, marker, *, age=900, gid=101, uid=201):
    for i in range(size):
        _offer(env, base + i, marker, at=env.now[0] - age, gid=gid, uid=uid)


async def test_retention_on_backlog(env):
    add(env, 1000, 100, "第一批")
    env.llm.complete.return_value = "{}"
    await env.archive.tick()
    assert db_values(env, "select count(*) from group_compaction_retry") == [(60,)]
    env.now[0] += 60
    add(env, 1100, 360, "新消息", age=1)
    retries = db_values(env, "select count(*) from group_compaction_retry")
    assert retries == [(60,)], (retries, env.archive.status(101), chat_runtime.counts(env.db, 800, 101, 0))


async def test_urgent_stuck(env):
    add(env, 1000, 60, "难压缩", age=22 * 3600 + 1)
    add(env, 1060, 50, "正常批次", age=600)

    async def model(messages, **kwargs):
        body = json.loads(messages[-1]["content"])
        if "难压缩" in body["messages"][0]["text"]:
            return "{}"
        return result()

    env.llm.complete.side_effect = model
    for _ in range(60):
        await env.archive.tick()
        env.now[0] += 120
    assert env.archive.get_summary(101) == "正常主题", (
        env.llm.complete.await_count,
        db_values(
            env, "select min(attempts), max(attempts), count(distinct chunk) from group_compaction_retry"
        ),
        env.archive.status(101),
    )


async def test_same_second(env):
    for start, size, marker in [(1000, 60, "前段"), (1060, 10, "后段"), (1070, 40, "尾部")]:
        add(env, start, size, marker)
    calls = []

    async def model(messages, **kwargs):
        body = json.loads(messages[-1]["content"])
        calls.append((body["messages"][0]["text"], [x["summary"] for x in body["recent_segments"]]))
        if len(calls) <= 2:
            return "{}"
        return result(body["messages"][0]["text"])

    env.llm.complete.side_effect = model
    for _ in range(5):
        await env.archive.tick()
        env.now[0] += 120
    cutoff = db_values(env, "select cutoff_message_id from group_context_archives")
    order = [s["text"] for s in env.archive.status(101)["segments"]]
    assert (order, cutoff) == (["前段", "前段", "后段"], [("1069",)]), (order, cutoff, calls)


@pytest.mark.parametrize("operation", ["group", "member", "remove", "disable"])
@pytest.mark.parametrize("action", ["ok", "error"])
async def test_race(env, operation, action):
    router = Router(env.s, env.db, llm=env.llm)
    add(env, 1000, 30, "前段", uid=201)
    add(env, 1030, 60, "后段", uid=202)

    async def model(messages, **kwargs):
        if operation == "group":
            env.archive.reset_group(101)
        if operation == "member":
            env.archive.reset_member(101, 201)
        if operation == "remove":
            router.set_group_access(101, False)
        if operation == "disable":
            env.db.set_state("features", "group_context_archive", False)
        return result() if action == "ok" else "{}"

    env.llm.complete.side_effect = model
    await env.archive.tick()
    assert db_values(env, "select count(*) from group_compaction_retry") == [(0,)]
    st = env.archive.status(101)
    assert st["buffered_count"] == dict(group=0, member=60, remove=0, disable=90)[operation]
    assert not st["summary"] and not env.store.has_memories(101)


async def test_unexpected_text_does_not_abort_other_groups(env):
    add(env, 1000, 50, "第一群", gid=101)
    add(env, 1000, 50, "第二群", gid=102)

    async def model(messages, **kwargs):
        if "第一群" in messages[-1]["content"]:
            return result("无效编码\ud800")
        return result()

    env.llm.complete.side_effect = model
    await env.archive.tick()
    assert env.archive.get_summary(102)
    assert db_values(env, "select count(*) from group_compaction_retry") == [(10,)]


async def test_delete_before_revoke(env):
    router = Router(env.s, env.db, llm=env.llm)
    original = router.group_context_archive.clear_group

    def side_effect(gid):
        original(gid)
        add(env, 1000, 50, "撤销前旧资料")

    router.group_context_archive.clear_group = side_effect
    router.set_group_access(101, False)
    router.set_group_access(101, True)
    assert env.archive.status(101)["buffered_count"] == 0


async def test_urgent_retry_repairs_contradiction_without_replaying_bad_text(env):
    add(env, 100, 1, "需要复核", age=24 * 3600 - 620)
    add(env, 101, 40, "留在窗口", age=60)
    invalid = json.dumps(
        dict(ignorable=True, segment_summary="旧模型不应回放", rolling_summary="", long_term_memories=[])
    )
    env.llm.complete.side_effect = [
        invalid,
        invalid,
        json.dumps(dict(ignorable=True, segment_summary="", rolling_summary="", long_term_memories=[])),
    ]
    await env.archive.tick()
    assert env.archive.status(101)["error"] == "contradictory_ignorable_payload"
    env.now[0] += 125
    await env.archive.tick()
    assert env.archive.status(101)["buffered_count"] == 41
    request = env.llm.complete.await_args.args[0]
    assert "格式复核" in request[0]["content"] and "旧模型不应回放" not in str(request)
    (retry_at,) = db_values(env, "SELECT retry_at FROM group_compaction_retry")[0]
    assert env.now[0] + 120 <= retry_at <= env.now[0] + 250
    env.now[0] = retry_at + 1
    await env.archive.tick()
    assert env.archive.status(101)["buffered_count"] == 40
    assert env.archive.get_summary(101) == ""
    assert not db_values(env, "SELECT * FROM group_compaction_retry")


def test_last_chance_preempts_traffic_but_obeys_backoff():
    from packages.core.compaction_queue import pick

    now = 90000
    retried = {"at": now - 86400 + 455, "chunk": "old", "attempts": 2, "retry_at": now - 30}
    fresh = {"at": now - 600, "chunk": None, "attempts": None, "retry_at": None}

    def chosen():
        return pick([retried, fresh], now, maximum=60, span=3600, lifetime=86400)

    assert chosen() == [retried]
    retried["retry_at"] = now + 40
    assert chosen() == [fresh]
    retried.update(at=now - 86400 + 1200, retry_at=now)
    assert chosen() == [fresh]


def test_consecutive_bad_urgent_chunks_leave_room_for_normal_work():
    from packages.core.compaction_queue import pick

    now = 90000
    bad = [
        {"at": now - 86400 + 455 + i * 120, "chunk": str(i), "attempts": 2, "retry_at": now - 30}
        for i in range(60)
    ]
    fresh = [{"at": now - 600 + i, "chunk": None, "attempts": None, "retry_at": None} for i in range(10)]
    opts = {"maximum": 60, "span": 3600, "lifetime": 86400}
    assert pick(bad + fresh, now, **opts) == bad[:1]
    assert pick(bad[1:] + fresh, now + 120, last_failed=True, **opts) == fresh
    assert pick(bad[1:], now + 240, last_failed=True, **opts) == bad[1:2]
