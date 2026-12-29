"""Scope and lifecycle checks against temporary owner databases."""

from contextlib import closing

import pytest

from packages.core import goal_graph, goal_store, goal_tools, site_reader
from packages.core.agent_store import Stale
from packages.core.private_hybrid import private_scope
from test_admin_management import env as env
from test_agent_engine import agent as agent
from test_goal_runner import owner as owner, start, rows
from test_goal_tools import DDL, GMAIL, SITE, BOX


def test_expired_is_not_revoked_and_revocation_is_permanent(owner):
    gid = start(owner, SITE, GMAIL)
    grant = private_scope(owner.settings)
    initial = owner.db.get_state(site_reader.NS, grant)

    def change(status):
        owner.db.set_state(
            site_reader.NS, grant, {SITE["account"]: dict(initial[SITE["account"]], status=status)}
        )

    change("expired")
    goal = owner.goals.claim()
    with closing(owner.db.connect()) as c:
        assert goal_store.current(c, owner.settings, goal, owner.now)
        assert not goal_store.authorized(c, owner.settings, goal)
        assert not goal_tools.allowed(c, owner.settings, goal["spec"]["sources"][0])
        change("active")
        assert goal_store.authorized(c, owner.settings, goal)
        change("revoked")
        assert not goal_store.current(c, owner.settings, goal, owner.now)
        change("active")
        assert not goal_store.current(c, owner.settings, goal, owner.now)
    owner.now += 100
    assert not owner.goals.claim()
    assert owner.goals.detail(gid)["state"] == "paused"
    with pytest.raises(ValueError):
        owner.goals.control(gid, 1, "resume")
    assert BOX not in str(owner.goals.overview())


def test_owner_switch_does_not_revive_lease(owner):
    gid = start(owner, DDL)
    goal = owner.goals.claim()
    route = owner.db.get_state("personal_delivery", "active")
    owner.db.set_state("personal_delivery", "active", dict(route, owner=1234))
    owner.db.set_state("personal_delivery", "active", route)
    with closing(owner.db.connect()) as c:
        assert not goal_store.current(c, owner.settings, goal, owner.now)
    owner.now += 100
    assert not owner.goals.claim()
    assert owner.goals.detail(gid)["state"] == "paused"


def test_link_version_fences_reader_and_forged_source(owner):
    for title in ["已选调研", "未选调研"]:
        owner.store.create(dict(kind="research", title=title, query=title), epoch=0, mid=title)
    selected, other = rows(owner, "SELECT id,version FROM agent_jobs ORDER BY rowid")
    start(owner, DDL, links=[selected])
    goal = owner.goals.claim()
    altered = dict(goal, spec=dict(goal["spec"], links=[other]))

    def read(c, g, index):
        return goal_graph.linked(c, owner.settings, owner.db, g, index, {}, now=owner.now)

    with owner.db.transaction() as c:
        with pytest.raises(Stale):
            read(c, altered, 1)
        with pytest.raises(Stale):
            read(c, goal, 0)
        c.execute("UPDATE agent_jobs SET version=version+1 WHERE id=?", (selected["id"],))
        with pytest.raises(Stale):
            read(c, goal, 1)
        with pytest.raises(ValueError):
            goal_graph.links(c, owner.settings, [selected])
        with pytest.raises(ValueError):
            goal_graph.links(c, owner.settings, [dict(other, version=True)])


def test_pause_charges_active_time_only(owner):
    gid = start(owner, DDL)
    first = owner.goals.claim()
    owner.now += 15
    owner.goals.control(gid, 1, "pause")
    owner.now += 1200
    owner.goals.control(gid, 1, "resume")
    assert owner.goals.claim()["run"] == first["run"]
    owner.now += 5
    owner.goals.control(gid, 1, "pause")
    assert rows(owner, "SELECT elapsed,charged_at FROM agent_goal_runs") == [dict(elapsed=20, charged_at=0)]
