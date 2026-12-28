"""Owner patrols use the real local queue; Gmail, services and QQ are simulated."""

import asyncio
import json
from contextlib import closing
from unittest.mock import AsyncMock
import re
import time

import pytest

from packages.core import mail_queue, mail_reader, owner_tools, patrol, patrol_private as private
from packages.core.agent_store import Stale
from packages.core.personal_delivery import package
from services.ddl_reminder import ReminderService
from test_admin_management import env as env
from test_agent_engine import agent as agent


def yes():
    return True


def mail_setup(agent):
    box = "mailbox-fingerprint"
    mail_queue.bind_account(agent.db, agent.settings, box)
    query = "subject:通知"
    params = dict(
        title="定时邮件", mode="report", schedule={"minutes": 30}, sources=[dict(kind="gmail", target=query)]
    )
    receipt = patrol.save(agent.store, params, "m:1")
    identifier = re.search(r"#([a-f0-9]{10})", receipt)[1]
    agent.store.control(identifier, "approve", 1)
    job = agent.store.claim()
    src = json.loads(job["spec"])["sources"][0]
    worker = mail_reader.Queue(agent.settings.model_copy(update={"bot_qq": 0}), agent.db)
    return src, worker, f"patrol:{identifier}:2:1:0"


@pytest.mark.parametrize("cancel_before_claim", [True, False])
async def test_stale_mailbox_lease(agent, cancel_before_claim):
    src, worker, nonce = mail_setup(agent)
    mail_reader.new(
        agent.settings, agent.db, "search", nonce, query=src["target"], expected_account=src["mailbox"]
    )
    if not cancel_before_claim:
        row = worker.claim()
        with closing(agent.db.connect()) as c:
            assert worker.valid(c, row)
    agent.store.control(nonce.split(":")[1], "cancel", 2)
    if cancel_before_claim:
        assert worker.claim() is None
    else:
        assert not worker.finish(row, {"items": []})
        with closing(agent.db.connect()) as c:
            assert not worker.valid(c, row)


async def test_queue_rejects_changed_search_and_account(agent):
    src, worker, nonce = mail_setup(agent)
    mail_reader.new(agent.settings, agent.db, "search", nonce, query="subject:other")
    assert worker.claim() is None
    mail_queue.bind_account(agent.db, agent.settings, "other")
    with pytest.raises(Stale):
        await private.collect(agent, src, allowed=yes, nonce=nonce)
    with pytest.raises(ValueError):
        mail_reader.new(
            agent.settings, agent.db, "search", nonce, query=src["target"], expected_account=src["mailbox"]
        )


@pytest.mark.parametrize("preview", [True, False])
async def test_duplicate_suppression_requires_receipt_including_gemini(agent, preview):
    src, worker, nonce = mail_setup(agent)
    now = time.time()
    s = agent.settings
    items = []
    with agent.db.transaction() as c:
        if preview:
            nonce = "preview:abcdef:0"
            c.execute(
                "INSERT INTO patrol_requests VALUES(?,?,?,?,?,?,?,?)",
                (
                    "abcdef",
                    s.bot_qq,
                    s.owner_qq,
                    now + 120,
                    "trial",
                    json.dumps(dict(spec=dict(sources=[src], schedule={}, revision=0, generation=0))),
                    "running",
                    "",
                ),
            )
        for index in range(3):
            mid = f"mid-{index}"
            items.append(
                dict(mid=mid, stamp=now - index, subject=f"教学通知 {index}", sender="office@example.org")
            )
            identity = mail_queue.capture(
                c, s, src["mailbox"], mid, "office", "教学通知", now, "PRIVATE BODY", gemini=index == 1
            )
            token = package(
                s, agent.db, c, key=identity, kind="mail", title="mail", summary="mail", source=identity
            )
            c.execute("UPDATE personal_mail SET token=? WHERE id=?", (token, identity))
            if index < 2:
                c.execute("INSERT INTO personal_receipts VALUES(?,?,?,?)", (token, "brief", str(index), now))
    task = asyncio.create_task(private.collect(agent, src, allowed=yes, nonce=nonce))
    await asyncio.sleep(0)
    row = worker.claim()
    assert row and not row["notify"] and row["expires"] - row["created"] == 3600
    assert worker.finish(row, {"items": items})
    result = await asyncio.wait_for(task, 3)
    assert [r["notified"] for r in result] == [True, True, False]
    assert all(v not in str(result) for v in ("office@example.org", "PRIVATE BODY", "mid-0"))
    with closing(agent.db.connect()) as c:
        assert not c.execute("SELECT 1 FROM personal_packages WHERE kind='mail_read'").fetchone()


async def test_due_receipts_require_matching_revision_and_owner(agent):
    reminders = ReminderService(agent.settings, agent.db)
    owner = agent.settings.owner_qq
    now = time.time()
    src = dict(kind="ddl", target="")

    async def read():
        return await private.collect(agent, src, allowed=yes, nonce="")

    rid = reminders.create(owner, "交作业", now + 1800, [0])
    assert (await read())[0]["urgent"]
    with agent.db.transaction() as c:
        agent.db.enqueue(f"ddl:{rid}:1:9", "private", owner, "ok", conn=c)
        c.execute("UPDATE outbox SET status='sent' WHERE dedupe_key GLOB 'ddl:*'")
    assert (await read())[0]["notified"]
    reminders.edit(owner, rid, "改期", now + 7200, [0])
    changed = (await read())[0]
    assert not changed["notified"] and not changed["urgent"]
    with agent.db.transaction() as c:
        job = c.execute("select id from ddl_jobs where reminder_id=?", (rid,)).fetchone()[0]
        token = package(
            agent.settings,
            agent.db,
            c,
            key="morning",
            kind="briefing",
            title="morning",
            summary="done",
            source=json.dumps(dict(jobs=[[job, 2]])),
        )
        c.execute("INSERT INTO personal_receipts VALUES(?,?,?,?)", (token, "brief", "msg", now))
    assert (await read())[0]["notified"]
    reminders.delete(owner, rid)
    assert not await read()
    agent.db.set_state("features", "ddl", False)
    with pytest.raises(Stale):
        await read()


async def test_health_alerts_only_change_on_state_change(agent, monkeypatch):
    data = dict(
        containers={"worker": "healthy"},
        last_24h={"gpt": dict(ok=True, ms=55)},
        backlog=dict(waiting=0, delivery=0, running=1),
    )
    monkeypatch.setattr(owner_tools, "status", AsyncMock(return_value=data))
    agent.db.set_state("ai_egress", "policy", {"paused": False, "verified": True})
    agent.db.set_state("ai_egress", "health", {"at": time.time(), "ok": True})

    async def read():
        return await private.collect(agent, dict(kind="health", target=""), nonce="", allowed=yes)

    first = await read()
    data["last_24h"]["gpt"]["ms"] = 12345
    data["backlog"]["waiting"] = 1
    assert first == await read()
    data["backlog"]["delivery"] = 40
    assert "严重积压" in str(await read())
    agent.db.set_state("ai_egress", "health", {"at": time.time(), "ok": False})
    assert "异常" in str(await read())
    agent.db.set_state("agent_owner_tools", agent.memory.scope, {"health": False})
    with pytest.raises(Stale):
        await read()


def test_patrol_expiry_fences_inflight_mail_request(agent):
    src, worker, nonce = mail_setup(agent)
    mail_reader.new(
        agent.settings, agent.db, "search", nonce, query=src["target"], expected_account=src["mailbox"]
    )
    job = worker.claim()
    assert job
    with agent.db.transaction() as c:
        c.execute(
            "UPDATE agent_jobs SET spec=json_set(spec,'$.schedule.until',?) WHERE id=?",
            (time.time() - 10, nonce.split(":")[1]),
        )
        assert not worker.valid(c, job)
    assert not worker.finish(job, {"items": []})
