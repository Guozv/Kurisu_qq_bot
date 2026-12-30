"""Synthetic owner goals, isolated SQLite and a simulated GPT transport."""

from __future__ import annotations

import asyncio
from functools import partial
import json
from unittest.mock import AsyncMock

import pytest

from packages.core import goal_events, goal_reasoning, gpt_recovery
from packages.core.agent_metrics import BudgetExceeded, GUARD, RUN, RunLimitExceeded, before_gpt
from packages.core.agent_store import Stale
from packages.core.goal_schedule import morning
from test_admin_management import env as env
from test_agent_engine import agent as agent
from test_goal_runner import notice, owner as owner, rows, start
from test_goal_tools import DDL, GMAIL, SITE


@pytest.fixture
def claimed(owner):
    gid = start(owner, DDL, GMAIL, SITE)
    owner.now = morning(owner.now)
    owner.goal = g = owner.goals.claim()
    assert gid == g["id"]
    owner.ask = partial(goal_reasoning.ask, owner, g)
    owner.gpt = owner.router.chat.gpt_llm.complete_message
    owner.gpt.return_value = {"content": '{"indexes":[2,1],"focus":"compare"}'}
    return owner


def run(owner):
    return rows(owner, "SELECT * FROM agent_goal_runs")[0]


def goal(owner):
    return rows(owner, "SELECT * FROM agent_goals")[0]


def change(owner):
    with owner.db.transaction() as c:
        fact = dict(notice(), source=2, kind="site", text="选课截止 1月3日17:00。私有正文")
        goal_events.process(c, owner.settings, owner.goal, [fact], owner.now)
        c.execute("UPDATE agent_goals SET dirty=1,changes=1")


async def review(owner, due=None):
    return await goal_reasoning.plan(owner, owner.goal, [0, 1, 2] if due is None else due, owner.ask)


async def test_unchanged_morning_stays_local(claimed):
    a = claimed
    assert await review(a) == [0, 1, 2]
    assert goal(a)["review_at"] == morning(a.now)
    assert not run(a)["replans"] and not goal(a)["dirty"]
    assert not rows(a, "SELECT * FROM agent_run_usage")
    a.gpt.assert_not_called()


async def test_morning_updates_only_priority_and_safe_plan(claimed):
    a = claimed
    change(a)
    before = rows(a, "SELECT * FROM agent_events")
    assert await review(a, []) == []
    a.gpt.assert_awaited_once()
    messages = a.gpt.await_args.args[0]
    assert "alice@example.com" not in str(messages) and "私有正文" not in str(messages)
    assert SITE["account"] not in str(messages)
    assert json.loads(messages[1]["content"])["ledger"]["events"][0]["kind"] == "选课"
    assert not a.gpt.await_args.kwargs["web_search"]
    assert not goal(a)["dirty"] and goal(a)["review_at"] == morning(a.now)
    assert "教务通知" in goal(a)["next_plan"] and "草稿" in goal(a)["next_plan"]
    assert run(a)["replans"] == 1 and not run(a)["inflight"]
    assert rows(a, "SELECT * FROM agent_events") == before
    assert not rows(a, "SELECT * FROM ddl_reminders")
    # A later run with a subset of due sources must still respect the local due set.
    with a.db.transaction() as c:
        a.goals.finish(c, a.goal, a.now, [], "测试")
    a.now = goal(a)["next_at"]
    a.goal = a.goals.claim()
    assert await review(a, [0, 1]) == [1, 0]
    assert await review(a) == [2, 1, 0]
    a.gpt.assert_awaited_once()


@pytest.mark.parametrize(
    "answer",
    [
        '{"indexes":[1],"date":"明天"}',
        '{"indexes":[0],"focus":"submit"}',
        '{"indexes":[false]}',
        '{"indexes":[3]}',
        '{"indexes":[1,1]}',
    ],
)
async def test_generated_arguments_or_unauthorized_sources_never_persist(claimed, answer):
    a = claimed
    change(a)
    a.gpt.return_value = {"content": answer}
    with pytest.raises(PermissionError):
        await review(a)
    assert not run(a)["plan"] and goal(a)["dirty"] and not run(a)["inflight"]


async def test_per_run_cap_counts_transport_fallbacks_across_calls(claimed):
    a = claimed

    async def transport(*args, **kwargs):
        assert GUARD.get()() and RUN.get()["kind"] == "goal" and gpt_recovery.active()
        await before_gpt()
        await before_gpt()
        return dict(content="ok")

    a.gpt.side_effect = transport
    for _ in range(6):
        assert await a.ask("核对", "进度") == "ok"
    with pytest.raises(RunLimitExceeded):
        await a.ask("核对", "进度")
    assert a.gpt.await_count == 6
    assert rows(a, "SELECT requests FROM agent_run_usage") == [{"requests": 12}]
    assert rows(a, "SELECT requests FROM agent_usage") == [{"requests": 12}]
    assert not run(a)["inflight"] and GUARD.get() is None and RUN.get() is None


@pytest.mark.parametrize("cause", ["foreground", "daily", "replans", "runtime", "offline", "invalid"])
async def test_unavailable_planning_preserves_unverified_work(claimed, cause):
    a = claimed
    change(a)
    if cause == "foreground":
        a.metrics.foreground = 1
    elif cause == "daily":
        a.db.set_state("agent_limits", a.metrics.key, {"limit": 1})
        assert await a.ask("检查", "目标")
        a.gpt.reset_mock()
    elif cause == "replans":
        with a.db.transaction() as c:
            c.execute("UPDATE agent_goal_runs SET replans=3")
    elif cause == "runtime":
        with a.db.transaction() as c:
            c.execute("UPDATE agent_goal_runs SET elapsed=1800")
    elif cause == "offline":
        a.gpt.side_effect = gpt_recovery.GPTFailure("connect")
    elif cause == "invalid":
        a.gpt.return_value = dict(content="bad data")
    assert await review(a) == [0, 1, 2]
    assert goal(a)["dirty"] and not run(a)["inflight"] and not run(a)["plan"]
    assert run(a)["replans"] <= 3 and goal(a)["state"] == "running"
    if cause not in {"offline", "invalid"}:
        a.gpt.assert_not_called()


@pytest.mark.parametrize(
    "error", [TimeoutError(), gpt_recovery.GPTFailure("unknown"), asyncio.CancelledError()]
)
async def test_ambiguous_submission_survives_restart_until_explicit_resolution(claimed, error):
    a = claimed
    a.gpt.side_effect = error
    with pytest.raises((Stale, asyncio.CancelledError)):
        await a.ask("核对", "进度")
    assert goal(a)["state"] == "paused" and goal(a)["unknown"] and run(a)["inflight"]
    assert not a.goals.claim()
    with pytest.raises(ValueError):
        a.goals.control(a.goal["id"], 1, "resume")
    a.goals.control(a.goal["id"], 1, "resume", confirmed_unknown=True)
    assert a.goals.claim()["run"] == a.goal["run"]
    assert not run(a)["inflight"]
    assert rows(a, "SELECT requests FROM agent_run_usage") == [{"requests": 1}]


async def test_revocation_during_request_cannot_write_plan(claimed):
    a = claimed
    change(a)

    async def retire(*args, **kwargs):
        a.goals.control(a.goal["id"], 1, "cancel")
        return dict(content='{"indexes":[0]}')

    a.gpt.side_effect = retire
    with pytest.raises(Stale):
        await review(a)
    assert goal(a)["state"] == "cancelled" and not run(a)["plan"]


async def test_requires_active_grant_and_exact_authorized_public_search(claimed):
    a = claimed
    with pytest.raises(PermissionError):
        await a.ask("检索", "未获授权的检索词", web=True)
    with pytest.raises(Stale):
        await goal_reasoning.ask(a, dict(a.goal, lease=""), "核对", "进度")
    a.metrics.foreground = 1
    with pytest.raises(BudgetExceeded):
        await a.ask("核对", "进度")
    a.gpt.assert_not_called()


async def test_unresolved_issue_prompts_even_after_dirty_clears(claimed):
    a = claimed
    with a.db.transaction() as c:
        c.execute("UPDATE agent_goal_sources SET reason='补查' WHERE idx=1")
    mock = AsyncMock(return_value='{"indexes":[1],"focus":"retry"}')
    assert await goal_reasoning.plan(a, a.goal, [0, 1], mock) == [1, 0]
    assert "补查" in goal(a)["next_plan"]


async def test_morning_tick_preserves_source_slots_and_reuses_priority(owner, monkeypatch):
    owner.now = morning(owner.now) - 3600
    start(owner, DDL, GMAIL, SITE)
    read = AsyncMock(return_value=([], {"checked": True}))
    monkeypatch.setattr("packages.core.goal_tools.read", read)
    client = owner.router.chat.gpt_llm.complete_message
    client.return_value = {"content": '{"indexes":[2,1],"focus":"compare"}'}
    await owner.goal_once()
    next_poll = goal(owner)["next_at"]
    assert next_poll == owner.now + 6 * 3600
    read.reset_mock()
    with owner.db.transaction() as c:
        c.execute("UPDATE agent_goals SET dirty=1")
    snapshots = rows(owner, "SELECT * FROM agent_goal_sources")
    owner.now += 3600
    await owner.goal_once()
    read.assert_not_called()
    client.assert_awaited_once()
    assert goal(owner)["next_at"] == next_poll
    assert rows(owner, "SELECT * FROM agent_goal_sources") == snapshots
    owner.now = next_poll
    await owner.goal_once()
    assert [call.args[2] for call in read.await_args_list] == [2, 1, 0]
    client.assert_awaited_once()
