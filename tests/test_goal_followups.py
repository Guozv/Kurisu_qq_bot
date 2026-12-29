"""Automatic follow-ups on temporary stores, using the real local event and draft pipeline."""

from types import SimpleNamespace

import pytest

from packages.core import agent_store, goal_events, goal_store
from packages.core import goal_followups as tasks
from packages.core.db import Database
from packages.core.goal_schedule import WINDOW
from services.ddl_reminder import ReminderService
from test_admin_management import env as env
from test_agent_engine import agent as agent
from test_goal_runner import owner as owner
from test_goal_events import FRI, NOW, OWNER, SAT, date, source


@pytest.fixture
def scope(tmp_path):
    db = Database(tmp_path / "followups.sqlite")
    s = SimpleNamespace(owner_qq=OWNER, bot_qq=10000002, timezone="Asia/Shanghai", ddl_enabled=True)
    ReminderService(s, db)
    db.execute_script(agent_store.SCHEMA + goal_store.SCHEMA + goal_events.SCHEMA + tasks.SCHEMA)
    db.execute_script(tasks.SCHEMA)
    spec = dict(
        objective="关注本学期选课及补选",
        starts=NOW,
        ends=date(30),
        fast_minutes=60,
        normal_minutes=360,
        sources=[
            dict(kind="site", target="notice"),
            dict(kind="gmail", target="subject:选课"),
            dict(kind="ddl", target=""),
        ],
        links=[dict(id="independent", version=1)],
    )
    with db.transaction() as c:
        for gid, kind in (("target", "goal"), ("independent", "patrol")):
            c.execute(
                """INSERT INTO agent_jobs(id,bot,owner,kind,title,spec,project_id,memory_epoch,state,created,
                updated,next_at) VALUES(?,?,?,?,'标题','{}',0,0,'queued',0,0,0)""",
                (gid, s.bot_qq, s.owner_qq, kind),
            )
        c.execute(
            """INSERT INTO agent_goals(id,bot,owner,state,starts,ends,spec,updated,next_at)
            VALUES('target',?,?,'queued',?,?,?,0,0)""",
            (s.bot_qq, s.owner_qq, NOW, date(30), agent_store.packed(spec)),
        )
        g = goal_store.decode(c.execute("SELECT * FROM agent_goals").fetchone())
    return db, s, g


def test_replay_deadline_ddl_and_version(scope):
    db, s, g = scope
    with db.transaction() as c:
        (note,) = goal_events.process(c, s, g, [FRI], NOW)
        assert "3 项" in tasks.sync(c, g, NOW)
        saved = tasks.detail(c, g, NOW)
        assert {t["action"]: (t["state"], t["depth"]) for t in saved} == {
            "watch": ("pending", 1),
            "window": ("pending", 2),
            "compare": ("done", 1),
            "draft": ("waiting", 2),
        }
        assert "补选" in str(saved) and "等待进入窗口" in str(saved)
    with Database(db.path).transaction() as c:
        tasks.sync(c, g, NOW + 1)
        assert tasks.detail(c, g, NOW + 1) == saved
        assert not c.execute("SELECT 1 FROM ddl_reminders").fetchone()
        goal_events.decide(c, s, g, note["draft"], "confirm", NOW + 2)
        tasks.sync(c, g, NOW + 2)
        assert {t["action"] for t in tasks.detail(c, g, NOW + 2) if t["state"] == "done"} == {
            "draft",
            "compare",
        }
        goal_events.process(c, s, g, [SAT], NOW + 60)
        tasks.sync(c, g, NOW + 60)
        rows = tasks.detail(c, g, NOW + 60)
        assert {t["state"] for t in rows if t["version"] == 1} == {"stale", "done"}
        assert {t["due"] for t in rows if t["version"] == 1} == {date(4)}
        assert "高频巡查中" in str(tasks.detail(c, g, date(5) - WINDOW))
        tasks.sync(c, g, date(5))
        assert [t["action"] for t in tasks.detail(c, g, date(5)) if t["state"] == "pending"] == ["watch"]
        assert [
            t["state"] for t in tasks.detail(c, g, date(5)) if t["version"] == 2 and t["action"] == "window"
        ] == ["expired"]
        assert tasks.priorities(c, g, date(5)) == [0]


@pytest.mark.parametrize(
    "dest,status",
    [("cancelled", "cancelled"), ("done", "cancelled"), ("expired", "expired"), ("edited", "stale")],
)
def test_pause_resume_stop_preserves_history_and_independent_job(scope, dest, status):
    db, s, g = scope
    with db.transaction() as c:
        goal_events.process(c, s, g, [FRI], NOW)
        tasks.sync(c, g, NOW)
        tasks.stop(c, g, "paused", NOW + 1)
        assert not tasks.priorities(c, g, NOW + 1)
        assert {t["state"] for t in tasks.detail(c, g, NOW + 1)} == {"paused", "done"}
        c.execute("UPDATE agent_goals SET epoch=epoch+1")
        assert not tasks.sync(c, g, NOW + 2)
        resumed = goal_store.decode(c.execute("SELECT * FROM agent_goals").fetchone())
        tasks.sync(c, resumed, NOW + 2)
        assert tasks.priorities(c, resumed, NOW + 2) == [0]
        assert not tasks.priorities(c, resumed, g["ends"])
        tasks.stop(c, resumed, dest, NOW + 3)
        assert {t["state"] for t in tasks.detail(c, resumed, NOW + 3)} == {status, "done"}
        assert not tasks.priorities(c, resumed, NOW + 3)
        assert c.execute("SELECT state FROM agent_jobs WHERE id='independent'").fetchone()[0] == "queued"


def test_capacity_and_replenishment(scope):
    db, s, g = scope
    with db.transaction() as c:
        notices = [source(f"课程编号CS{i} 选课截止1月10日17:00。", key=str(i)) for i in range(25)]
        assert len(goal_events.process(c, s, g, notices, NOW)) == 25
        assert "上限" in tasks.sync(c, g, NOW)
        assert len([r for r in tasks.detail(c, g, NOW) if r["state"] in {"pending", "waiting"}]) == 20
        first = c.execute(
            """SELECT d.id FROM agent_goal_drafts d JOIN agent_goal_tasks t ON t.event=d.event
            WHERE t.state='waiting' LIMIT 1"""
        ).fetchone()[0]
        goal_events.decide(c, s, g, first, "ignore", NOW + 1)
        tasks.sync(c, g, NOW + 1)
        rows = tasks.detail(c, g, NOW + 1)
        assert len([r for r in rows if r["state"] in {"pending", "waiting"}]) == 20
        assert any(r["state"] == "cancelled" for r in rows)
        assert len(rows) == len({(r["event"], r["action"], r["version"]) for r in rows})


def test_priorities_restricted_to_current_grants_and_shared_budget(scope):
    db, s, g = scope
    mail = source("补选截止1月2日17:00。", title="补选通知", mail=True)
    link = dict(source=3, kind="link", title="只读结果", key="independent", text="不自动修改")
    with db.transaction() as c:
        goal_events.process(c, s, g, [FRI, mail, link], NOW)
        tasks.sync(c, g, NOW)
        assert tasks.priorities(c, g, NOW) == [1, 0]
        for invalid in [
            dict(g, owner=OWNER + 1),
            dict(g, version=2),
            dict(g, state="paused"),
            dict(g, spec=dict(g["spec"], sources=[dict(kind="gmail", target="from:other")])),
        ]:
            assert not tasks.priorities(c, invalid, NOW)
            assert not tasks.sync(c, invalid, NOW)
        c.execute(
            "INSERT INTO agent_goal_runs(goal,run,version,tools,charged_at) VALUES('target',1,1,19,?)", (NOW,)
        )
        assert tasks.priorities(c, g, NOW) == [1]
        assert not tasks.priorities(c, g, NOW + 1800)
        c.execute("UPDATE agent_goal_runs SET tools=20")
        assert not tasks.priorities(c, g, NOW)
        assert c.execute("SELECT count(*) FROM agent_jobs").fetchone()[0] == 2


def test_conflict_and_attachments_do_not_trigger_reads(scope):
    db, s, g = scope
    with db.transaction() as c:
        mail = source("选课截止1月7日17:00。", mail=True)
        attachment = source("请下载附件", mail=True, key="file", attachment_only=True)
        goal_events.process(c, s, g, [FRI, mail, attachment], NOW)
        tasks.sync(c, g, NOW)
        (row,) = tasks.detail(c, g, NOW)
        assert row["action"] == "resolve" and row["state"] == "waiting"
        assert not tasks.priorities(c, g, NOW)
        proof = c.execute("SELECT id FROM agent_event_evidence WHERE due=?", (date(7),)).fetchone()
        goal_events.resolve(c, s, g, row["event"], row["version"], proof[0], NOW + 1)
        tasks.sync(c, g, NOW + 1)
        assert tasks.priorities(c, g, NOW + 1) == [1]


def test_no_grant_expansion_and_atomic_rollback(scope):
    db, s, g = scope
    g["spec"]["sources"].pop()
    with db.transaction() as c:
        c.execute("UPDATE agent_goals SET spec=?", (agent_store.packed(g["spec"]),))
    untrusted = dict(FRI, action="send", target="other", parent=42, depth=3)
    with pytest.raises(RuntimeError), db.transaction() as c:
        goal_events.process(c, s, g, [untrusted], NOW)
        tasks.sync(c, g, NOW)
        assert {t["action"] for t in tasks.detail(c, g, NOW)} == {"watch", "window"}
        assert tasks.priorities(c, g, NOW) == [0]
        assert not c.execute("SELECT 1 FROM outbox").fetchone()
        raise RuntimeError("模拟本轮回滚")
    with db.transaction() as c:
        assert tasks.detail(c, g, NOW) == []
        assert tasks.priorities(c, g, NOW) == []


async def test_integrated_order_and_expired_source_privacy(owner, monkeypatch):
    from packages.core import goal_tools
    from test_goal_partial import school
    from test_goal_runner import start
    from test_goal_tools import DDL, GMAIL, SITE

    gid = start(owner, DDL, SITE, GMAIL)
    order = []

    async def read(app, g, i, src, previous, allowed, ask):
        order.append(i)
        if i == 0 or previous:
            return [], previous
        item = (
            source("选课截止时间为1月6日17:00。", title="选课通知", at=owner.now)
            if i == 1
            else source("补选截止时间为1月2日17:00。", title="补选通知", mail=True, at=owner.now)
        )
        return [dict(item, source=i)], {"seen": True}

    monkeypatch.setattr(goal_tools, "read", read)
    await owner.goal_once()
    assert order == [0, 1, 2]
    first = owner.goals.detail(gid)
    assert len(first["tasks"]) == 8
    owner.now = first["next_at"]
    await owner.goal_once()
    assert order[3:] == [2, 1, 0]
    latest = owner.goals.detail(gid)["history"][0]
    assert latest["tools"] == len(latest["steps"]) == 3
    assert latest["steps"][0].startswith("Gmail")
    school(owner, "expired")
    limited = owner.goals.detail(gid)
    assert {r["kind"] for r in limited["tasks"]} == {"补选"}
    assert all(not r["steps"] for r in limited["history"])
    owner.goals.decide(gid, 1, limited["drafts"][0]["id"], "ignore")
    assert len(owner.goals.detail(gid)["tasks"]) == 4
    school(owner, "revoked")
    assert not owner.goals.detail(gid)["tasks"]


async def test_review_timeline_keeps_gpt_across_later_reservations(owner, monkeypatch):
    from unittest.mock import AsyncMock

    from packages.core import goal_tools
    from packages.core.goal_schedule import morning
    from test_goal_runner import start
    from test_goal_tools import DDL, GMAIL

    owner.now = morning(owner.now) - 3600
    gid = start(owner, DDL, GMAIL)
    monkeypatch.setattr(goal_tools, "read", AsyncMock(return_value=([], {})))
    owner.router.chat.gpt_llm.complete_message.return_value = {"content": '{"indexes":[1]}'}
    await owner.goal_once()
    with owner.db.transaction() as c:
        c.execute("UPDATE agent_goals SET dirty=1")
    owner.now += 3600
    await owner.goal_once()
    with owner.db.transaction() as c:
        c.execute("UPDATE agent_run_usage SET run=3,requests=4")
    detail = owner.goals.detail(gid)
    review, poll = detail["history"]
    assert review["status"] == "review" and review["gpt"] == 1 and review["tools"] == 0
    assert "早间" in review["steps"][0] and poll["tools"] == 2
    assert detail["gpt"] == 4 and detail["tools"] == 0


async def test_earlier_plain_text_steps_do_not_break_timeline(owner):
    from test_goal_runner import start
    from test_goal_tools import DDL

    gid = start(owner, DDL)
    await owner.goal_once()
    with owner.db.transaction() as c:
        c.execute("DELETE FROM agent_steps WHERE job=? AND step='usage'", (gid,))
        c.execute("UPDATE agent_steps SET result='暂无未到期提醒' WHERE job=? AND step='source:0'", (gid,))
    (row,) = owner.goals.detail(gid)["history"]
    assert row["steps"] == ["个人 DDL · 暂无未到期提醒"]
    assert not row["usage_recorded"]
