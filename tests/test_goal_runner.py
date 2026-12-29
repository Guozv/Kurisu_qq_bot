"""Goal rounds use synthetic owner data and have no network or QQ transport."""

import asyncio
from contextlib import closing
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from packages.core import goal_events, goal_graph, goal_mail, goal_tools, mail_queue, site_reader
from packages.core.agent_metrics import ZONE
from packages.core.private_hybrid import private_scope
from test_admin_management import env as env
from test_agent_engine import agent as agent
from test_goal_tools import BOX, DDL, GMAIL, SITE

HOUR = 3600


@pytest.fixture
def owner(agent):
    agent.now = datetime(2030, 1, 1, 9, tzinfo=ZONE).timestamp()
    agent.goals.clock = agent.store.clock = lambda: agent.now
    mail_queue.bind_account(agent.db, agent.settings, BOX)
    agent.db.set_state(
        site_reader.NS,
        private_scope(agent.settings),
        {SITE["account"]: dict(account=SITE["account"], targets=["notice"], status="active")},
    )
    return agent


def start(owner, *sources, links=None):
    spec = dict(objective="跟踪选课", sources=list(sources), links=links or [])
    goal = owner.goals.create(spec, "one")
    owner.goals.control(goal["id"], 1, "approve")
    return goal["id"]


def rows(owner, sql):
    with closing(owner.db.connect()) as c:
        return [dict(r) for r in c.execute(sql)]


def notice():
    return dict(key="notice", title="选课通知", text="选课截止 1月2日17:00。私有正文", at=0)


async def test_merge_mail_and_site_once_before_ddl(owner, monkeypatch):
    site = AsyncMock(return_value=[notice()])
    mail = AsyncMock(side_effect=[([notice()], {"token": "abc"}), ([], {"seen": 1})])
    monkeypatch.setattr(site_reader, "collect", site)
    monkeypatch.setattr(goal_mail, "read", mail)
    gid = start(owner, SITE, GMAIL, DDL)
    await owner.goal_once()
    first = owner.goals.detail(gid)
    assert first["next_at"] == owner.now + HOUR
    assert first["changes"] == 1 and len(first["drafts"]) == 1
    assert len(first["events"]) == 1 and len(first["events"][0]["evidence"]) == 2
    assert "私有正文" not in str(first)
    owner.now += HOUR
    await owner.goal_once()
    assert mail.await_args.args[3] == {"token": "abc"}
    assert len(rows(owner, "SELECT * FROM outbox")) == 1
    assert len(rows(owner, "SELECT * FROM agent_goal_drafts")) == 1
    assert not rows(owner, "SELECT * FROM ddl_reminders")


async def test_only_retry_missing_and_combine_third_failures(owner, monkeypatch):
    calls = []

    async def read(app, goal, i, source, checkpoint, allowed, ask):
        assert allowed()
        calls.append(i)
        if i in (0, 1):
            raise OSError("private failure details")
        return [], {"done": 1}

    monkeypatch.setattr(goal_tools, "read", read)
    gid = start(owner, SITE, GMAIL, DDL)
    for hour, next_hour in [(0, 1), (1, 3), (3, 6)]:
        base = owner.now - hour * HOUR
        await owner.goal_once()
        detail = owner.goals.detail(gid)
        assert detail["next_at"] == base + next_hour * HOUR
        assert "private failure" not in str(detail)
        owner.now = detail["next_at"]
    assert calls == [0, 1, 2, 0, 1, 0, 1]
    assert rows(owner, "SELECT event FROM agent_goal_notices") == [{"event": "fault"}]
    assert rows(owner, "SELECT failures FROM agent_goal_sources ORDER BY idx") == [
        {"failures": 3},
        {"failures": 3},
        {"failures": 0},
    ]


@pytest.mark.parametrize(
    "exception,source", [(goal_mail.MailExpired, GMAIL), (site_reader.SiteExpired, SITE)]
)
async def test_expired_login_waits_for_manual_check(owner, monkeypatch, exception, source):
    read = AsyncMock(side_effect=[exception(), ([], {}), ([], {}), ([], {}), ([], {})])
    monkeypatch.setattr(goal_tools, "read", read)
    gid = start(owner, source, DDL)
    await owner.goal_once()
    assert "登录" in owner.goals.detail(gid)["sources"][0]["status"]
    assert owner.goals.detail(gid)["history"][0]["status"] == "partial"
    owner.now += 6 * HOUR
    await owner.goal_once()
    assert [call.args[2] for call in read.await_args_list] == [0, 1, 1]
    assert len(rows(owner, "SELECT * FROM agent_goal_notices")) == 1
    owner.goals.control(gid, 1, "check")
    await owner.goal_once()
    assert [call.args[2] for call in read.await_args_list] == [0, 1, 1, 0, 1]


async def test_restart_keeps_only_structured_facts_and_charged_steps(owner, monkeypatch):
    read = AsyncMock(
        side_effect=[
            ([dict(notice(), kind="gmail", source=0)], {"token": "abc"}),
            asyncio.CancelledError(),
            ([], {"seen": 1}),
        ]
    )
    monkeypatch.setattr(goal_tools, "read", read)
    start(owner, GMAIL, SITE)
    with pytest.raises(asyncio.CancelledError):
        await owner.goal_once()
    staged = rows(owner, "SELECT * FROM agent_goal_stage")
    assert len(staged) == 1 and "私有正文" not in str(staged)
    assert not rows(owner, "SELECT * FROM agent_goal_sources WHERE checkpoint!='{}'")
    assert not rows(owner, "SELECT * FROM agent_events")
    owner.now += 100
    await owner.goal_once()
    assert [call.args[2] for call in read.await_args_list] == [0, 1, 1]
    assert rows(owner, "SELECT tools FROM agent_goal_runs") == [{"tools": 3}]
    assert len(rows(owner, "SELECT * FROM agent_events")) == 1
    assert not rows(owner, "SELECT * FROM agent_goal_stage")


async def test_failed_join_cannot_advance_verified_checkpoint(owner, monkeypatch):
    read = AsyncMock(return_value=([dict(notice(), kind="gmail", source=0)], {"token": "abc"}))
    monkeypatch.setattr(goal_tools, "read", read)
    start(owner, GMAIL)

    def broken(*args):
        raise RuntimeError("database write interrupted")

    with monkeypatch.context() as scoped:
        scoped.setattr(goal_events, "consolidate", broken)
        with pytest.raises(RuntimeError):
            await owner.goal_once()
    assert not rows(owner, "SELECT * FROM agent_goal_sources WHERE checkpoint!='{}'")
    owner.now += 100
    await owner.goal_once()
    assert read.await_count == 1
    assert rows(owner, "SELECT checkpoint FROM agent_goal_sources") == [{"checkpoint": '{"token":"abc"}'}]


@pytest.mark.parametrize("action", ["pause", "cancel", "switch"])
async def test_inflight_data_fenced_on_revocation(owner, monkeypatch, action):
    gid = start(owner, GMAIL, SITE)

    async def read(app, goal, i, source, checkpoint, allowed, ask):
        if action == "switch":
            mail_queue.bind_account(owner.db, owner.settings, "other")
        else:
            owner.goals.control(gid, 1, action)
        assert not allowed()
        return [dict(notice(), kind="gmail", source=0)], {"seen": 1}

    monkeypatch.setattr(goal_tools, "read", read)
    await owner.goal_once()
    assert not rows(owner, "SELECT * FROM agent_goal_stage")
    assert not rows(owner, "SELECT * FROM agent_events")
    assert not rows(owner, "SELECT * FROM outbox")


@pytest.mark.parametrize("spent", ["tools=20", "elapsed=1800"])
async def test_exhausted_round_does_not_restart_tools(owner, monkeypatch, spent):
    gid = start(owner, GMAIL)
    assert owner.goals.claim()
    with owner.db.transaction() as c:
        c.execute(f"UPDATE agent_goal_runs SET {spent}")
    read = AsyncMock()
    monkeypatch.setattr(goal_tools, "read", read)
    owner.now += 100
    await owner.goal_once()
    read.assert_not_awaited()
    assert not rows(owner, "SELECT * FROM agent_goal_sources WHERE checked>0")
    assert "预算" in owner.goals.detail(gid)["sources"][0]["status"]


def test_cycle_rejected():
    with pytest.raises(ValueError, match="循环"):
        goal_graph.ordered([("a", "b", "change"), ("b", "a", "success")])


async def test_only_selected_job_result_read_without_changing_its_state(owner):
    jobs = []
    for title in ["选课调研", "未授权任务"]:
        owner.store.create(dict(kind="research", title=title, query=title), epoch=0, mid=title)
        job = owner.store.claim()
        owner.store.finish(job, dict(summary=title, body="已有独立报告", sources=[]))
        jobs.append(dict(id=job["id"], version=job["version"]))
    before = rows(owner, "SELECT * FROM agent_jobs WHERE kind='research' ORDER BY id")
    gid = start(owner, DDL, links=jobs[:1])
    await owner.goal_once()
    goal = owner.goals.detail(gid)
    assert [event["title"] for event in goal["events"]] == ["选课调研"]
    assert rows(owner, "SELECT * FROM agent_jobs WHERE kind='research' ORDER BY id") == before
    owner.now = goal["next_at"]
    await owner.goal_once()
    assert rows(owner, "SELECT count(*) AS n FROM agent_event_evidence") == [{"n": 1}]


@pytest.mark.parametrize("invalid", [[2], [0, 0], [True], [dict(kind="site")]])
async def test_out_of_scope_plan_stops_before_tool_execution(owner, monkeypatch, invalid):
    gid = start(owner, GMAIL)
    monkeypatch.setattr("packages.core.goal_runner._plan", AsyncMock(return_value=invalid))
    read = AsyncMock()
    monkeypatch.setattr(goal_tools, "read", read)
    await owner.goal_once()
    read.assert_not_awaited()
    assert owner.goals.detail(gid)["state"] == "paused"


async def test_resume_fences_old_worker_and_charges_only_active_time(owner, monkeypatch):
    gid = start(owner, GMAIL)

    async def interrupt(app, goal, i, source, checkpoint, allowed, ask):
        owner.now += 42
        owner.goals.control(gid, 1, "pause")
        assert not allowed()
        return [], {"token": "old"}

    monkeypatch.setattr(goal_tools, "read", interrupt)
    await owner.goal_once()
    owner.now += 2000
    owner.goals.control(gid, 1, "resume")
    monkeypatch.setattr(goal_tools, "read", AsyncMock(return_value=([], {"token": "fresh"})))
    await owner.goal_once()
    assert rows(owner, "SELECT tools,elapsed FROM agent_goal_runs") == [{"tools": 2, "elapsed": 42}]
    assert rows(owner, "SELECT checkpoint FROM agent_goal_sources") == [{"checkpoint": '{"token":"fresh"}'}]
