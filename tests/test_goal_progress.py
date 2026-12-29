"""Goal progress stays in the owner's existing morning/evening collection."""

from packages.core import goal_events, personal_delivery, proactive
from test_goal_delivery import plan as plan, timestamp
from test_personal_delivery import env as env, rows


def changed(plan):
    with plan.db.transaction() as c:
        note = dict(
            source=0,
            kind="site",
            title="选课",
            key="notice",
            text="本轮选课截止1月4日17:00。",
            url="https://hubs.hust.edu.cn/",
            at=plan.now,
        )
        goal_events.process(c, plan.s, plan.goal, [note], plan.now)
        c.execute("UPDATE agent_goals SET changes=1, updated=?", (plan.now,))


def test_evening_change_only_once_and_goal_end(plan):
    changed(plan)
    proactive.tick(plan.s, plan.db, plan.now)
    assert not rows(plan)
    plan.now = timestamp(21)
    proactive.tick(plan.s, plan.db, plan.now)
    (row,) = rows(plan)
    with plan.db.transaction() as c:
        msg = personal_delivery.lookup(c, plan.s, row)
        assert msg["kind"] == "evening"
        assert "关注选课" in msg["brief"] and "待确认提醒 1 项" in msg["brief"]
        c.execute("UPDATE agent_goals SET runs=runs+1,updated=?", (plan.now,))
    plan.now = timestamp(21, day=2)
    proactive.tick(plan.s, plan.db, plan.now)
    assert len(rows(plan)) == 1
    with plan.db.transaction() as c:
        c.execute("UPDATE agent_goals SET state='done',updated=?", (plan.now,))
    proactive.tick(plan.s, plan.db, plan.now)
    assert len(rows(plan)) == 2
    with plan.db.transaction() as c:
        msg = personal_delivery.lookup(c, plan.s, rows(plan)[1])
        assert "已结束" in msg["brief"] and "待确认提醒" not in msg["brief"]


def test_morning_worker_and_scope_recheck(plan):
    changed(plan)
    worker = plan.s.model_copy(update={"bot_qq": None})
    plan.now = timestamp(8, day=2)
    with plan.db.transaction() as c:
        cfg = personal_delivery.route(c, worker)
        pkg = dict(token="morning", created=plan.now)
        proactive.collect_morning(c, worker, cfg, pkg["token"], plan.now)
        assert "已核实 1 项" in proactive.morning_lines(c, plan.s, cfg, pkg)[0]
        c.execute("UPDATE agent_goals SET state='paused'")
        assert not proactive.morning_lines(c, plan.s, cfg, pkg)
        c.execute("UPDATE agent_goals SET state='queued'")
        personal_delivery.put(c, "features", "ddl", False)
        assert not proactive.morning_lines(c, plan.s, cfg, pkg)
