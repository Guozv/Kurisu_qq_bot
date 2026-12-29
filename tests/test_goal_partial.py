"""An expired school session must not hide an independent Gmail deadline."""

from contextlib import closing
import time
from unittest.mock import AsyncMock

import pytest

from packages.core import goal_delivery, goal_events, goal_mail, goal_progress, personal_delivery, site_reader
from packages.core.notifications import Dispatcher
from packages.core.private_hybrid import private_scope
from test_admin_management import env as env
from test_agent_engine import agent as agent
from test_goal_runner import notice, owner as owner, rows, start
from test_goal_tools import DDL, GMAIL, SITE


def school(owner, status):
    owner.db.set_state(
        site_reader.NS,
        private_scope(owner.settings),
        {SITE["account"]: dict(account=SITE["account"], targets=["notice"], status=status)},
    )


def digest(owner):
    with closing(owner.db.connect()) as c:
        cfg = personal_delivery.route(c, owner.settings)
        return [entry[-1] for entry in goal_progress.observations(c, owner.settings, cfg, owner.now)]


async def test_mail_deadline_survives_school_login_expiry(owner, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: owner.now)
    gid = start(owner, SITE, GMAIL, DDL)
    school(owner, "expired")
    school_read = AsyncMock()
    monkeypatch.setattr(site_reader, "collect", school_read)
    monkeypatch.setattr(goal_mail, "read", AsyncMock(return_value=([notice()], {"seen": 1})))
    await owner.goal_once()
    school_read.assert_not_called()
    detail = owner.goals.detail(gid)
    assert detail["pending"] == owner.goals.overview()["goals"][0]["pending"] == 1
    assert detail["events"][0]["evidence"][0]["kind"] == "gmail"
    assert "待确认提醒 1 项" in digest(owner)[0]
    transport = AsyncMock()
    transport.send.side_effect = [{"message_id": 70}, {"message_id": 71}]
    dispatcher = Dispatcher(owner.settings, owner.db, transport)
    dispatcher._reserve_send = AsyncMock()
    for _ in range(2):
        await dispatcher.tick()
    assert rows(owner, "SELECT status FROM outbox") == [{"status": "sent"}] * 2
    assert sum("截止" in call.args[-1] for call in transport.send.await_args_list) == 1
    with closing(owner.db.connect()) as c:
        quoted = goal_delivery.quoted(c, owner.settings, 70)
    assert quoted == (gid, 1, detail["drafts"][0]["id"])
    assert "已新增" in owner.goals.decide(*quoted, "confirm")
    assert len(rows(owner, "SELECT id FROM ddl_reminders")) == 1


@pytest.mark.parametrize("revoke", ["school", "ddl", "mail"])
def test_partial_access_requires_evidence_and_live_grants(owner, monkeypatch, revoke):
    monkeypatch.setattr(time, "time", lambda: owner.now)
    gid = start(owner, SITE, GMAIL, DDL)
    with owner.db.transaction() as c:
        goal = owner.goals.get(c, gid)
        school_event = dict(notice(), kind="site", source=0)
        mail_event = dict(notice(), kind="gmail", source=1, title="补选", text="补选截止1月3日17:00。")
        notes = goal_events.process(c, owner.settings, goal, [school_event, mail_event], owner.now)
        goal_delivery.enqueue(c, owner, goal, notes, owner.now)
        c.execute("UPDATE agent_goals SET changes=2 WHERE id=?", (gid,))
    assert owner.goals.detail(gid)["pending"] == 2
    school(owner, "expired")
    detail = owner.goals.detail(gid)
    assert detail["pending"] == 1 and [e["kind"] for e in detail["events"]] == ["补选"]
    assert [d["id"] for d in detail["drafts"]] == [notes[1]["draft"]]
    assert "已核实 1 项" in digest(owner)[0]
    with closing(owner.db.connect()) as c:
        packages = [
            personal_delivery.lookup(c, owner.settings, r)
            for r in c.execute("SELECT * FROM outbox ORDER BY id")
        ]
    assert packages[0] is None and packages[1]
    with pytest.raises(PermissionError):
        owner.goals.decide(gid, 1, notes[0]["draft"], "confirm")
    if revoke == "school":
        school(owner, "revoked")
    elif revoke == "ddl":
        owner.db.set_state("features", "ddl", False)
    else:
        owner.db.set_state("personal_delivery", "800:900", {"mail_read": False})
    assert not digest(owner)
    assert not owner.goals.detail(gid)["pending"]
    with pytest.raises(PermissionError):
        owner.goals.decide(gid, 1, notes[1]["draft"], "confirm")
    assert not rows(owner, "SELECT id FROM ddl_reminders")
