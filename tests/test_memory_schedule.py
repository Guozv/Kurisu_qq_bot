import asyncio
import json


from packages.core.group_context_history import GroupContextArchive
from test_compaction_retry import add, db_values, env, result
from test_memory_candidates import partial, topics, segment, item


async def test_1000_messages_three_groups_max_two_parallel_and_restart(env):
    env.db.set_state("access", "groups", [101, 102, 103])
    with env.db.transaction() as conn:
        conn.executemany(
            "INSERT INTO group_context_buffer VALUES(800,?,?,201,'群友','user','讨论课程',?,0)",
            [(101 + n % 3, str(n), env.now[0] - 130 + n / 10) for n in range(1000)],
        )
    state = {"active": 0, "peak": 0}

    async def answer(*args, **kwargs):
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        await asyncio.sleep(0.002)
        state["active"] -= 1
        return result()

    env.llm.complete.side_effect = answer
    for i in range(26):
        if i == 2:
            env.archive = GroupContextArchive(env.s, env.db, env.llm, clock=lambda: env.now[0])
        await env.archive.tick()
        if i == 0:
            assert state["peak"] == 2
            assert 15 <= env.archive.next_delay <= 30
        env.now[0] += 15
    assert db_values(env, "SELECT count(*) FROM group_context_buffer GROUP BY gid") == [(40,)] * 3
    assert db_values(env, "SELECT sum(n) FROM chat_events WHERE kind='compression' AND outcome='done'") == [
        (880,)
    ]


async def test_event_and_foreground_priority(env):
    add(env, 100, 55, "周五出发")
    assert env.archive.wakeup.is_set()
    env.llm.complete.return_value = result()
    env.archive.foreground = lambda: True
    await env.archive.tick()
    assert env.llm.complete.await_count == 0
    env.archive.foreground = lambda: False
    await env.archive.tick()
    assert env.llm.complete.await_count == 1


async def test_one_lease_per_group_across_workers(env):
    add(env, 10, 70, "课程")
    second = GroupContextArchive(env.s, env.db, env.llm, clock=lambda: env.now[0])

    async def reply(*args, **kwargs):
        await asyncio.sleep(0.01)
        return result()

    env.llm.complete.side_effect = reply
    await asyncio.gather(env.archive.tick(), second.tick())
    assert env.llm.complete.await_count == 1


async def test_only_two_repairs_across_restarts_and_expiry(env):
    await partial(env)
    env.llm.complete.return_value = segment(item("周六聚餐", 99))
    for _ in range(4):
        env.now[0] += 600
        await GroupContextArchive(env.s, env.db, env.llm, clock=lambda: env.now[0]).tick()
    assert env.llm.complete.await_count == 3
    assert len(topics(env)) == 2
    assert not db_values(env, "SELECT * FROM group_memory_candidates")
    assert db_values(env, "SELECT n FROM group_memory_metrics_daily WHERE metric='exhausted'") == [(1,)]


async def test_expired_candidate_does_not_consume_a_call(env):
    await partial(env)
    env.now[0] += 86400
    await env.archive.tick()
    assert env.llm.complete.await_count == 1
    assert not db_values(env, "SELECT * FROM group_memory_candidates")
    assert not db_values(env, "SELECT * FROM group_memory_processing")


async def test_repair_takes_one_in_four_turns_with_persistent_new_load(env):
    await partial(env)
    env.now[0] += 121
    add(env, 500, 270, "新讨论", age=200)
    seen = []

    async def answer(messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        if "repair_topic" in payload:
            seen.append("retry")
            return segment(item("周六聚餐", 2))
        if not payload["recent_segments"]:
            seen.append("new")
        return result()

    env.llm.complete.side_effect = answer
    for _ in range(4):
        await env.archive.tick()
        env.now[0] += 121
    assert seen == ["new", "new", "new", "retry"]


async def test_foreground_cannot_starve_background_forever(env):
    add(env, 100, 45, "聚会")
    env.archive.foreground = lambda: True
    env.llm.complete.return_value = result()
    await env.archive.tick()
    assert not env.llm.complete.await_count
    env.now[0] += 125
    await env.archive.tick()
    assert env.llm.complete.await_count == 1


async def test_dynamic_intervals_and_provider_backoff(env):
    from packages.core.compaction_schedule import interval

    assert [interval(n) for n in (1, 10, 11, 40, 41, 100, 101)] == [120, 120, 60, 60, 30, 30, 15]
    add(env, 100, 55, "周五出发")
    env.llm.complete.return_value = result()
    env.archive._provider_result("timeout")
    env.archive._provider_result("provider_error")
    await env.archive.tick()
    assert not env.llm.complete.await_count
    env.now[0] += 16
    await env.archive.tick()
    assert env.llm.complete.await_count == 1


async def test_actual_aux_and_original_requests_share_repair_cap(env):
    from test_hybrid import attach, reply

    await partial(env)
    requests = []

    def respond(req):
        requests.append(req)
        return reply("broken")

    env.archive.hybrid = attach(env.s, env.db, respond)
    env.archive.hybrid.store.update(101, {"memory": True})
    env.llm.complete.return_value = "{}"
    for _ in range(3):
        env.now[0] += 600
        await env.archive.tick()
    assert len(requests) == 1
    assert env.llm.complete.await_count == 2  # initial extraction and one fallback
    assert db_values(env, "SELECT n FROM group_memory_metrics_daily WHERE metric='repair_attempts'") == [(2,)]
    assert not db_values(env, "SELECT * FROM group_memory_candidates")
