"""Synthetic queues, real SQLite transactions, and no provider network calls."""

from contextlib import closing
import json
import time

import pytest

from packages.core import compaction_queue, goal_tools, mail_queue
from packages.core.agent_store import Stale
from packages.core.model_center import pins
from packages.core.workflow_state import get_plan
from test_admin_management import env as env
from test_agent_engine import agent as agent
from test_compaction_retry import add, result
from test_goal_runner import owner as owner, start as start_goal
from test_goal_tools import DDL
import test_group_context_history as group_tests
from test_group_summaries import app as app, save, summarize
import test_personal_delivery as delivery_tests
from test_private_memory import pm as pm, request
import test_profile_memory as profile_tests
from test_profile_memory import offer, _seed_doc_facts
from test_question_retry import active as active, start as start_question, wire, ANSWER
import test_workflow as workflow_tests
from test_workflow import start as start_workflow, fake_gh, scripted, select
from packages.core.gpt_recovery import GPTFailure

archive_env = group_tests.env
mail_env = delivery_tests.env
profiles = profile_tests.env
workflow_agent = workflow_tests.agent


def versions(db, kind):
    with closing(db.connect()) as c:
        return [
            v for (v,) in c.execute("SELECT revision FROM model_pins WHERE kind=? ORDER BY revision", (kind,))
        ]


def test_job_retry_and_resume_keep_progress_while_new_round_gets_live_policy(owner, monkeypatch):
    store = owner.store
    with pins.pinned(12):
        store.create(dict(kind="watch", title="版本", url="https://example.org", minutes=5), epoch=0, mid="1")
        with closing(owner.db.connect()) as c:
            ident = c.execute("SELECT id FROM agent_jobs WHERE kind='watch'").fetchone()[0]
        store.control(ident, "approve", 1)
    owner.now = store.get(ident)["next_at"]
    job = store.claim()
    assert job["_model_revision"] == 12
    store.checkpoint(job, "source", ["done"])
    assert store.step({**job, "_model_revision": 18}, "source") is None
    store.finish(job, reason="service")
    owner.now += 61
    retry = store.claim()
    assert retry["_model_revision"] == 12 and store.step(retry, "source") == ["done"]
    with pins.pinned(19):
        store.control(ident, "pause", retry["version"])
        store.control(ident, "resume", retry["version"] + 1)
    owner.now = store.get(ident)["next_at"]
    resumed = store.claim()
    assert resumed["_model_revision"] == 12 and store.step(resumed, "source") == ["done"]
    monkeypatch.setattr(pins, "freeze", lambda c, bot: 33)
    with pins.pinned(12):
        store.finish(resumed, baseline="next")
    owner.now = store.get(ident)["next_at"]
    following = store.claim()
    assert following["_model_revision"] == 33 and store.step(following, "source") is None
    store.control(ident, "cancel", following["version"])
    assert not versions(owner.db, "job")


async def test_workflow_resume_keeps_original_route_and_does_not_repeat_read(workflow_agent, monkeypatch):
    from test_workflow import reply, claim

    worker = workflow_agent
    tool = fake_gh(monkeypatch)
    scripted(worker, [select("github_1"), GPTFailure("provider")])
    with pins.pinned(7):
        job = await start_workflow(worker)
    await worker.run(job)
    assert worker.store.get(job["id"])["state"] == "paused"
    with pins.pinned(18):
        worker.store.control(job["id"], "resume", job["version"])
    resumed = worker.store.claim()
    assert resumed["_model_revision"] == 7
    with pytest.raises(Stale):
        get_plan(worker, {**resumed, "_model_revision": 18})
    scripted(worker, [reply(claims=[claim()]), reply(accepted=[1])])
    await worker.run(resumed)
    assert worker.store.get(job["id"])["state"] == "done"
    assert tool.await_count == 1 and not versions(worker.db, "job")


async def test_goal_round_refreshes_only_after_commit(owner, monkeypatch):
    seen = []

    async def read(*args):
        seen.append(pins.current())
        return [], {}

    monkeypatch.setattr(goal_tools, "read", read)
    with pins.pinned(8):
        gid = start_goal(owner, DDL)
    monkeypatch.setattr(pins, "freeze", lambda c, bot: 16)
    with pins.pinned(42):
        await owner.goal_once()
        assert pins.current() == 42
    assert seen == [8] and versions(owner.db, "goal") == [16]
    owner.goals.control(gid, 1, "cancel")
    assert not versions(owner.db, "goal")


async def test_owner_retry_reuses_original_and_resets_context(active):
    with pins.pinned(4):
        await start_question(active, wire())
    seen = []

    async def answer(*args, **kwargs):
        seen.append(pins.current())
        return {"content": ANSWER}

    active.router.chat.gpt_llm.complete_message.side_effect = answer
    with pins.pinned(6):
        await active.questions.tick()
        assert pins.current() == 6
    assert seen == [4]


async def test_mail_dedup_does_not_replace_revision_and_revocation_cleans_up(mail_env):
    e = mail_env
    e.db.set_state("features", "gmail", True)

    def enqueue(mid):
        with e.db.transaction() as c:
            return mail_queue.capture(
                c, e.s, "box", mid, "owner@example.org", "通知", time.time(), "明天开会"
            )

    with pins.pinned(10):
        key = enqueue("a")
    with pins.pinned(20):
        assert key and enqueue("a") == key
        assert enqueue("b")
    seen = []

    async def process(text, gemini):
        seen.append(pins.current())
        return {}

    assert await e.jobs.tick(process) == "ready"
    assert seen == [10] and versions(e.db, "mail") == [20]
    e.db.set_state("features", "gmail", False)
    assert await e.jobs.tick(process) == "cancelled"
    assert seen == [10] and not versions(e.db, "mail")


async def test_private_batch_never_combines_model_revisions(pm):
    pm.m.configure({"private_qwen": True})
    seen = []
    for i, value in enumerate(("我喜欢红茶", "我喜欢咖啡"), 1):
        req = request(value, mid=i)
        with pins.pinned(i):
            pm.m.confirmed(req, await pm.m.prepare(req))
        pm.now[0] += 1

        async def reply(value=value):
            seen.append(pins.current())
            return json.dumps({"items": [{"index": 0, "text": value}]}, ensure_ascii=False)

        pm.outputs.append(reply)
    try:
        await pm.m.tick()
        assert seen == [1] and versions(pm.db, "private_work") == [2]
        assert "咖啡" not in str(pm.requests[0])
        await pm.m.tick()
        assert seen == [1, 2] and not versions(pm.db, "private_work")
    finally:
        await pm.hybrid.close()


async def test_member_fifo_splits_routes_and_forgets_cascaded_rows(app):
    seen = []

    def answer(messages, **kwargs):
        seen.append(pins.current())
        return summarize(messages, **kwargs)

    app.llm.complete.side_effect = answer
    for i in range(5):
        with pins.pinned(2 if i < 3 else 3):
            await save(app, f"消息{i}")
    assert versions(app.db, "member_summary") == [2, 2, 3, 3]
    await app.chat.group_summaries.tick()
    assert seen == [2] and versions(app.db, "member_summary") == [3, 3]
    with app.db.transaction() as c:
        c.execute("DELETE FROM conversations")
    assert not versions(app.db, "member_summary")


async def test_compaction_respects_message_revision_and_retry_identity(archive_env):
    e = archive_env
    seen = []

    async def answer(messages, **kwargs):
        seen.append((pins.current(), messages[1]["content"]))
        return result()

    e.llm.complete.side_effect = answer
    with pins.pinned(5):
        add(e, 100, 4, "原批次")
    with pins.pinned(9):
        add(e, 104, 48, "下一批")
    await e.archive.tick()
    assert seen[0][0] == 5 and "下一批" not in seen[0][1]
    assert versions(e.db, "compaction") == [9] * 48
    e.archive.reset_group(101)
    assert not versions(e.db, "compaction")
    assert compaction_queue.signature([], 0, 0, False, route="a") != compaction_queue.signature(
        [], 0, 0, False, route="b"
    )


async def test_profile_and_history_queues_split_revisions(profiles):
    e = profiles
    seen = []

    async def answer(*args, **kwargs):
        seen.append(pins.current())
        return '{"items":[],"summary":"以前的偏好"}'

    e.llm.complete.side_effect = answer
    pending = []
    for i in (1, 2):
        with pins.pinned(i):
            offer(e, i, f"我喜欢音乐{i}")
            pending.append(dict(id=f"h{i}", text="早期记录", topic=f"历史{i}", kind="fact"))
            _seed_doc_facts(e, [], history={"pending": pending, "needs_compact": True})
    for revision in (1, 2):
        await e.learner.tick()
        assert seen[-2:] == [revision, revision]
        e.now[0] += 301
    assert not versions(e.db, "learning") and not versions(e.db, "profile_history")


async def test_workflow_loss_before_first_checkpoint_preserves_uncertain_marker(workflow_agent):
    with pins.pinned(41):
        job = await start_workflow(workflow_agent)
    with workflow_agent.db.transaction() as c:
        c.execute(
            "UPDATE workflow_inputs SET cache=json_set(cache,'$.workflow_inflight',1) WHERE job=?",
            (job["id"],),
        )
        c.execute("UPDATE agent_jobs SET until_at=0 WHERE id=?", (job["id"],))
    with pins.pinned(42):
        reclaimed = workflow_agent.store.claim()
    assert reclaimed["_model_revision"] == 41
    assert get_plan(workflow_agent, reclaimed)[1]["workflow_inflight"] == 1
    workflow_agent.store.control(job["id"], "pause", job["version"])
    with pytest.raises(ValueError, match="核实"):
        workflow_agent.store.control(job["id"], "resume", job["version"] + 1)
    workflow_agent.store.control(job["id"], "cancel", job["version"] + 1)
    assert not versions(workflow_agent.db, "job")


async def test_expired_or_revoked_memory_work_forgets_pins(pm):
    for mid in (31, 32):
        req = request("我喜欢清淡饮食", mid=mid)
        with pins.pinned(mid):
            pm.m.confirmed(req, await pm.m.prepare(req))
        assert versions(pm.db, "private_work") == [mid]
        if mid == 31:
            pm.now[0] += 86401
            await pm.m.tick()
        else:
            pm.m.record("clear", version=pm.m.epoch(), confirmed=True)
        assert not versions(pm.db, "private_work") and not pm.llm.complete.called
