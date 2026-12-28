"""Private task continuity. No real files, tokens, model calls or deliveries."""

from contextlib import closing
import json
from unittest.mock import AsyncMock

import pytest

from packages.core import (
    document_workflow as dw,
    workflow,
    workflow_state,
    personal_delivery as delivery,
    private_reliability,
)
from packages.core.agent_metrics import before_gpt
from packages.core.gpt_recovery import GPTFailure
from test_admin_management import env as env
from test_workflow import agent as agent
from test_academic_review import SPEC
from test_document_agent import doc as doc
from test_artifact_view import copy_id as copy_id

TOKEN = "123abcdef012" * 2
TRANSCRIPT = "姓名：完全虚构\n学号：ZZ99988877\n课程名称 学分 成绩\n合成计算 3.5 96\n模型基础 A（一） 2 81"
GOOD = "建议优先核对方案中的专业选修要求 [A1]，已通过的课程应从成绩单逐项确认 [B1]。"


def add(lib, name, parts):
    d = lib.add(name, b"%PDF-test")
    item, lease = lib._claim()
    assert item["id"] == d["id"]
    assert lib._finish(item, lease, dict(chunks=parts), "")
    return dict(id=d["id"], version=d["version"])


def create(app, *, token=TOKEN, text=TRANSCRIPT):
    lib = app.memory.library
    first = add(lib, "handbook.pdf", SPEC)
    extra = add(lib, "成绩单.pdf", [("第 1 页", text)])
    args = dict(
        token=token,
        primary=dict(kind="document", **first),
        supplement=extra,
        question="根据培养方案给我选课建议",
        project=0,
        facts=[],
    )
    with app.db.transaction() as c:
        task = dw.submit(app, c, **args)
        assert dw.submit(app, c, **args) == task
    return task


def run_now(app):
    with app.db.transaction() as c:
        c.execute("update agent_jobs set next_at=0 where state='queued'")
    return app.store.claim()


def notice(app, kind):
    with closing(app.db.connect()) as c:
        rows = c.execute(
            "select o.* from outbox o join personal_packages p on o.body=p.token where p.kind=?", (kind,)
        ).fetchall()
        assert len(rows) == 1
        return delivery.lookup(c, app.settings, rows[0])


def fake(app, outcomes):
    async def call(messages, **kw):
        await before_gpt()
        assert kw["web_search"] is False
        assert "完全虚构" not in str(messages) and "ZZ999" not in str(messages)
        value = outcomes.pop(0)
        if isinstance(value, BaseException):
            raise value
        return {"content": value}

    gpt = app.router.chat.gpt_llm.complete_message
    gpt.side_effect = call
    return gpt


async def test_retry_resumes_without_reading_source_or_duplicating_notices(agent, monkeypatch):
    task = create(agent)
    gpt = fake(agent, [GPTFailure("connect"), GPTFailure("connect"), GOOD])
    job = agent.store.claim()
    await agent.run(job)
    pending = agent.store.get(task)
    assert pending["state"] == "queued" and pending["attempts"] == 1
    assert pending["next_at"] - pending["updated"] == 60
    partial = notice(agent, "reading_status")
    assert "核对" in partial["brief"] and "成绩单" in partial["brief"]
    assert "完全虚构" not in str(partial)
    monkeypatch.setattr(dw, "_parts", AsyncMock(side_effect=AssertionError("repeated extraction")))
    await agent.run(run_now(agent))
    assert agent.store.get(task)["attempts"] == 2
    await agent.run(run_now(agent))
    assert agent.store.get(task)["state"] == "done"
    assert notice(agent, "reading_status") is None
    final = notice(agent, "workflow")
    assert GOOD.replace("，", ",") in final["brief"] and "出处" in final["brief"]
    assert gpt.await_count == 3
    with closing(agent.db.connect()) as c:
        row = workflow_state.detail(c, agent.settings, agent.store.get(task))
        assert row["reading"]["delivery"]["final"] == "pending"
        assert len(row["reading"]["files"]) == 2
        assert c.execute("select requests from agent_run_usage where job=?", (task,)).fetchone()[0] == 3
        assert c.execute("select count(*) from agent_jobs").fetchone()[0] == 1
        data = str(c.execute("select cache,result from workflow_inputs where job=?", (task,)).fetchone()[:])
        assert "ZZ999" not in data and "完全虚构" not in data


@pytest.mark.parametrize("kind", ["unknown", "timeout", "certificate", "quota", "auth", "provider"])
async def test_uncertain_or_non_retryable_never_replayed(agent, kind):
    task = create(agent)
    gpt = fake(agent, [GPTFailure(kind)])
    await agent.run(agent.store.claim())
    assert agent.store.get(task)["state"] == "paused"
    assert not run_now(agent)
    assert gpt.await_count == 1


async def test_disable_recovery_cancels_queued_retry_but_manual_resume_reuses_cache(agent):
    task = create(agent)
    fake(agent, [GPTFailure("connect"), GOOD])
    await agent.run(agent.store.claim())
    with agent.db.transaction() as c:
        private_reliability.change(c, agent.settings, "recovery", False, 0)
    assert agent.store.get(task)["state"] == "paused"
    assert run_now(agent) is None
    agent.store.control(task, "resume", agent.store.get(task)["version"])
    await agent.run(agent.store.claim())
    assert notice(agent, "workflow")


async def test_no_retry_after_reset_or_late_revocation(agent):
    task = create(agent)
    fake(agent, [GPTFailure("connect")])
    await agent.run(agent.store.claim())
    with agent.db.transaction() as c:
        from packages.core.file_context import reset

        reset(c, agent.memory.scope)
    assert notice(agent, "reading_status") is None
    assert not workflow_state_enabled(agent, task)
    await agent.run(run_now(agent))
    assert agent.router.chat.gpt_llm.complete_message.await_count == 1


def workflow_state_enabled(app, task):
    with closing(app.db.connect()) as c:
        return bool(workflow_state.load(c, app.settings, task))


async def test_lease_interruption_does_not_repeat_unknown_post(agent):
    task = create(agent)
    gpt = fake(agent, [GOOD])
    agent.store.claim()
    with agent.db.transaction() as c:
        c.execute("update workflow_inputs set cache=?", (json.dumps(dict(reading_inflight=True)),))
        c.execute("update agent_jobs set until_at=0")
    await agent.run(agent.store.claim())
    assert agent.store.get(task)["state"] == "paused"
    gpt.assert_not_awaited()


async def test_unsupported_transcript_columns_are_not_model_evidence(agent):
    task = create(agent, text="姓名：完全虚构\n课程名称 成绩 学分\n示例 96 4")
    await agent.run(agent.store.claim())
    agent.router.chat.gpt_llm.complete_message.assert_not_awaited()
    assert agent.store.get(task)["reason"] == "insufficient"


async def test_copy_and_supplement_are_separate_grants(doc, copy_id):
    from packages.core import artifact_view

    app = doc.router.personal
    copy, _ = await artifact_view.open_artifact(doc.lib, copy_id, 0)
    extra = add(doc.lib, "note.txt", [("第 1 行", "补充资料关于课程进度")])
    with doc.db.transaction() as c:
        task = dw.submit(
            app,
            c,
            token=TOKEN,
            primary=dict(kind="artifact", artifact=copy.artifact_context),
            supplement=extra,
            question="请对照这份补充资料总结差异",
            project=0,
            facts=[],
        )
        plan = workflow_state.load(c, doc.s, task)[0]
        assert plan.docs == [extra] and not plan.artifact
    worker = workflow.Workflow(app, app.store.claim())
    bundles, _ = await dw._parts(worker)
    assert "Page1" not in str(bundles) and "Page4" in str(bundles) and "Page5" not in str(bundles)
    with doc.db.transaction() as c:
        c.execute("delete from owner_artifacts where id=?", (copy_id,))
        assert not c.execute("select 1 from workflow_inputs where job=?", (task,)).fetchone()


async def test_only_source_bound_answers_pass(agent):
    create(agent)
    worker = workflow.Workflow(agent, agent.store.claim())
    material = dw._materials(worker, *await dw._parts(worker))
    assert dw._answer(worker, material, GOOD)
    assert not dw._answer(worker, material, GOOD.replace("[B1]", "[B99]"))
    assert not dw._answer(worker, material, GOOD.replace("[B1]", ""))
    assert not dw._answer(worker, material, GOOD + "你还差 999 学分。")
    assert not dw._answer(worker, material, GOOD + "请重新上传原件。")


async def test_manual_resume_retries_failed_review_only(agent, monkeypatch):
    task = create(agent)
    model = fake(agent, ["bad", "still missing references", GOOD])
    await agent.run(agent.store.claim())
    job = agent.store.get(task)
    assert job["state"] == "paused" and job["reason"] == "insufficient"
    monkeypatch.setattr(dw, "_parts", AsyncMock(side_effect=AssertionError("read again")))
    agent.store.control(task, "resume", job["version"])
    await agent.run(agent.store.claim())
    assert model.await_count == 3
    assert agent.store.get(task)["state"] == "done"


async def test_daily_budget_deferral_does_not_mark_post_unknown(agent):
    from packages.core.agent_metrics import BudgetExceeded

    task = create(agent)
    agent.router.chat.gpt_llm.complete_message.side_effect = BudgetExceeded("test")
    await agent.run(agent.store.claim())
    assert agent.store.get(task)["state"] == "queued"
    with closing(agent.db.connect()) as c:
        assert not workflow_state.load(c, agent.settings, task)[1].get("reading_inflight")
    fake(agent, [GOOD])
    await agent.run(run_now(agent))
    assert agent.store.get(task)["state"] == "done"


async def test_confirmed_solicitation_reaches_single_real_job_and_delivery(doc, copy_id):
    from test_file_context import setup
    from test_file_continuation import ASK, REQUEST, inbound, receipt, parse
    from test_private_documents import req
    from packages.core import file_continuation as fc
    import asyncio

    app = doc.app = setup(doc)
    doc.gpt.return_value = {"content": "建议先核对必修课 [1]。" + REQUEST}
    await app.route(req(ASK, 141), AsyncMock(return_value={"message_id": 171}))
    follow, item = inbound(doc)
    receipt(doc, follow)
    parse(doc, TRANSCRIPT)
    assert sum(await asyncio.gather(fc.tick(app), fc.tick(app))) == 1
    current = app.store.claim()
    assert current and app.store.claim() is None
    worker = workflow.Workflow(app, current)
    assert worker.plan.reading["copy"]["id"] == copy_id
    assert worker.plan.docs == [{"id": item["id"], "version": item["version"]}]
    msg = await app.route(req("根据这个来", 301), AsyncMock(return_value={"message_id": 401}))
    assert current["id"] in msg.text
    assert not await fc.tick(app)
    assert app.store.claim() is None


@pytest.mark.parametrize(
    "claim", ["个人还缺 160 学分", "专业选修至少要 2024 学分", "还差八个学分", "你已经全部达标"]
)
async def test_credit_claims_are_only_generated_by_local_code(agent, claim):
    create(agent)
    worker = workflow.Workflow(agent, agent.store.claim())
    material = dw._materials(worker, *await dw._parts(worker))
    assert not dw._answer(worker, material, GOOD + claim)


@pytest.mark.parametrize("text", ["文件 #1 的虚拟代数成绩是什么？", "知识库里的虚拟代数成绩是什么？"])
async def test_transcript_hit_without_header_never_sent_to_gpt(agent, text):
    from test_private_documents import req
    from apps.qqbot.document_chat import answer

    add(agent.memory.library, "成绩单.txt", [("第 1 行", "课程名称 学分 成绩"), ("第 2 行", "虚拟代数 3 89")])
    result = await answer(agent.router, req(text))
    assert result and "初筛" in result and "89" not in result
    agent.router.chat.gpt_llm.complete_message.assert_not_awaited()


@pytest.mark.parametrize("kind", ["connect", "unknown", "rate_limit"])
async def test_failed_direct_pdf_preserves_inputs_and_existing_budget(doc, kind):
    from test_private_documents import req

    app = doc.router.personal
    doc.s.chatgpt_chat_enabled = True

    async def failing(*a, **kw):
        await before_gpt()
        raise GPTFailure(kind)

    doc.gpt.side_effect = failing
    result = await app.route(
        req("分析这份文件的主要课程要求", 187, reply_message_id=99),
        AsyncMock(return_value={"message_id": 211}),
    )
    assert result and "任务 #" in result.text
    with closing(doc.db.connect()) as c:
        row = c.execute("select id,state,reason from agent_jobs").fetchone()
        assert row["id"] in result.text
        assert c.execute("select requests from agent_run_usage where job=?", (row["id"],)).fetchone()[0] == 1
        assert workflow_state.load(c, doc.s, row["id"])[0].docs == [dict(id=1, version=1)]
    if kind == "unknown":
        assert row["state"] == "paused" and run_now(app) is None
    else:
        assert row["state"] == "queued"
        fake(app, ["建议先查看课程表内的必修内容，再确认你的目标学期 [A1]。"])
        await app.run(run_now(app))
        assert app.store.get(row["id"])["state"] == "done"
        assert "建议先查看" in notice(app, "workflow")["brief"]


async def test_no_raw_transcript_in_python_schema_or_output(agent):
    from packages.core import workflow_private, owner_tools
    from test_private_documents import req

    add(agent.memory.library, "report.csv", [("第 1 行", "姓名 某人 学号 X1234567"), ("第 2 行", TRANSCRIPT)])
    q = req("请用 Python 统计文件 #1 的学分数据")
    assert "本地" in workflow_private.route(agent, q)
    tool = owner_tools.OwnerTools(agent, q, None)
    assert not tool.specs
    assert not agent.store.claim()
    agent.router.chat.gpt_llm.complete_message.assert_not_awaited()
