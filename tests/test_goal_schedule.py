"""Adaptive windows, leases and idempotency on a temporary owner database."""

import pytest
from contextlib import closing

from packages.core.goal_schedule import schedule, WINDOW
from packages.core.goal_store import Goals, current
from test_admin_management import env as env
from test_agent_engine import agent as agent

HOUR = 3600


def test_boundary_and_nearest():
    now = 1000000
    spec = dict(ends=now + 30 * 86400, fast_minutes=60, normal_minutes=360)
    for deadlines, h in [
        ([], 6),
        ([-42, 0], 6),
        ([80, 50], 2),
        ([48, 70], 1),
        ([20], 1),
        ([60], 6),
        ([48.5], 1),
    ]:
        at, why, interval = schedule(spec, now, [now + d * HOUR for d in deadlines])
        assert why and at == now + h * HOUR and interval == h * 60
    assert schedule(spec, now, [], failures=2)[0] == now + 2 * HOUR
    assert schedule(spec, now, [now + WINDOW + 2 * HOUR], failures=7)[0] == now + 2 * HOUR
    assert schedule(dict(spec, ends=now + 35), now, [])[0] == now + 35


def create(agent, now):
    agent.store.clock = agent.goals.clock = lambda: now[0]
    spec = dict(objective="跟进个人日程", sources=[{"kind": "ddl"}])
    g = agent.goals.create(spec, "one")
    assert g == agent.goals.create(spec, "one")
    assert g["state"] == "awaiting" and not agent.goals.claim() and not agent.store.claim()
    with pytest.raises(ValueError):
        agent.store.control(g["id"], "approve", 1)
    return agent.goals.control(g["id"], 1, "approve")


async def test_adaptive_live_ddl_and_expiry(agent):
    from services.ddl_reminder import ReminderService

    now = [agent.store.clock()]
    ReminderService(agent.settings, agent.db)
    g = create(agent, now)
    with agent.db.transaction() as c:
        c.execute(
            """INSERT INTO ddl_reminders(owner_id,title,due_at,created_at,updated_at,remind_minutes)
              VALUES(?,?,?,?,?,'[]')""",
            (agent.settings.owner_qq, "演示", now[0] + 50 * HOUR, now[0], now[0]),
        )
    await agent.goal_once()
    gid = g["id"]
    first = agent.goals.detail(gid)
    assert first["next_at"] == now[0] + 2 * HOUR and len(first["history"]) == 1
    now[0] = first["next_at"]
    await agent.goal_once()
    assert agent.goals.detail(gid)["next_at"] == now[0] + HOUR
    now[0] += 49 * HOUR
    await agent.goal_once()
    assert agent.goals.detail(gid)["next_at"] == now[0] + 6 * HOUR
    now[0] = first["spec"]["ends"]
    await agent.goal_once()
    assert agent.goals.detail(gid)["state"] == "expired"
    with closing(agent.db.connect()) as c:
        assert not c.execute("SELECT 1 FROM outbox").fetchone()


async def test_no_old_lease_restored_after_pause_or_reboot(agent):
    now = [agent.store.clock()]
    gid = create(agent, now)["id"]
    service = agent.goals
    first = service.claim()
    assert not service.claim()
    now[0] += 100
    fresh = Goals(agent.settings, agent.db, agent.store).claim()
    assert first["lease"] != fresh["lease"] and first["run"] == fresh["run"]
    with closing(agent.db.connect()) as c:
        assert not current(c, agent.settings, first, now[0])
        assert current(c, agent.settings, fresh, now[0])
        service.toggle(False, 0)
        assert not current(c, agent.settings, fresh, now[0])
        service.toggle(True, 1)
        assert service.detail(gid)["state"] == "paused"
    service.control(gid, 1, "resume")
    assert service.claim()["run"] == first["run"]
    service.control(gid, 1, "cancel")
    assert not service.claim()


def test_personal_reenable_cannot_revive_old_goal(agent):
    now = [agent.store.clock()]
    create(agent, now)
    g = agent.goals.claim()
    agent.db.set_state("features", "personal_agent", False)
    agent.db.set_state("features", "personal_agent", True)
    with closing(agent.db.connect()) as c:
        assert not current(c, agent.settings, g, now[0])
