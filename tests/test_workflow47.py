"""End-to-end owner workflow tests with isolated DB and synthetic sources only."""

import asyncio
import base64
from contextlib import closing
import json
from unittest.mock import AsyncMock
import pytest

from packages.core import (
    agent_public,
    mail_queue,
    personal_delivery,
    workflow,
    workflow_dialogue,
    workflow_state,
)
from packages.core.gpt_recovery import GPTFailure
from packages.core.patrol_schedule import stamp
from packages.core.workflow_tables import validate
from scripts import sandbox_host
from test_admin_management import env as env
from test_private_documents import archive
from test_workflow import agent as agent, claim, q, reply, scripted, select, start
from test_workflow_private import mailbox, drain

RESEARCH = "查一下 Qwen 最近的量化论文，再看看 llama.cpp 最近的 GitHub 更新，分析对本地部署有什么帮助。"
MAIL = "找最新一封主题为“课程统计”的邮件，把其中的 Excel 按月份汇总，生成新的表格发给我。"
SOURCE = (("日期", "课时"), ("2026-01-08", 2), ("2026-01-18", 5), ("2026-02-02", 4))
OUTPUT = "月份,课时\n2026-01,7\n2026-02,4\n"
MATERIALS = ["近期论文包括量化模型测试结果", "项目更新提供量化运行选项", "部署说明列出量化选项的参数"]
TOOLS = ("papers_1", "github_2", "read_3")


def xlsx(rows):
    xml = ""
    for i, row in enumerate(rows, 1):
        cells = "".join(f'<c r="{chr(65 + j)}{i}"><v>{v}</v></c>' for j, v in enumerate(row))
        xml += f'<row r="{i}">{cells}</row>'
    return archive(
        {
            "xl/workbook.xml": '<workbook xmlns:r="rel"><sheets><sheet name="统计" r:id="R1"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels": '<rels><r Id="R1" Target="worksheets/sheet1.xml"/></rels>',
            "xl/worksheets/sheet1.xml": "<sheet>" + xml + "</sheet>",
        }
    )


def research_stub(monkeypatch, *, missing=False):
    ready = asyncio.Event()
    pending = set(TOOLS)
    calls = []

    async def get(tool):
        calls.append(tool)
        pending.discard(tool)
        if not pending:
            ready.set()
        await asyncio.wait_for(ready.wait(), 2)
        i = TOOLS.index(tool)
        if missing and i == 1 and calls.count(tool) == 1:
            raise TimeoutError
        return dict(
            title=f"来源{i}", text=MATERIALS[i], updated="2026-12-01", url=f"https://example.org/doc{i}"
        )

    async def papers(s, query, allowed, *, recent):
        assert allowed() and recent and query == "Qwen quantization"
        return {"records": [await get(TOOLS[0])]}

    async def github(s, target, allowed):
        assert allowed() and target[1:3] == ["ggml-org/llama.cpp", "commits"]
        return {"records": [await get(TOOLS[1])]}

    async def read(self, url):
        assert url.endswith("llama.cpp/master/README.md")
        return [await get(TOOLS[2])]

    monkeypatch.setattr(agent_public, "papers", papers)
    monkeypatch.setattr(agent_public, "github", github)
    monkeypatch.setattr(workflow.Workflow, "read", read)
    return calls


def replies():
    return [
        reply(claims=[claim(i + 1, text=t, quote=t) for i, t in enumerate(MATERIALS)]),
        reply(accepted=[1, 2, 3]),
    ]


def view(agent, job):
    row = agent.store.get(job["id"])
    with closing(agent.db.connect()) as c:
        return workflow_state.detail(c, agent.settings, row)


def packages(agent):
    with closing(agent.db.connect()) as c:
        return [r[0] for r in c.execute("select kind from personal_packages order by rowid")]


@pytest.mark.parametrize("failure", ["none", "source", "connect", "rate_limit"])
async def test_three_public_targets_parallel_and_restart(agent, monkeypatch, failure):
    calls = research_stub(monkeypatch, missing=failure == "source")
    errs = [GPTFailure(failure)] if failure in ("connect", "rate_limit") else []
    model = scripted(agent, [select(*TOOLS), *errs, *replies()])
    job = await start(agent, RESEARCH)
    await agent.run(job)
    if failure != "none":
        queued = agent.store.get(job["id"])
        assert queued["state"] == "queued" and queued["reason"] == failure
        assert agent.store.claim() is None
        assert packages(agent) == ["workflow_partial"]
        with closing(agent.db.connect()) as c:
            msg = c.execute("select * from outbox where dedupe_key like 'personal:%'").fetchone()
            partial = personal_delivery.lookup(c, agent.settings, msg)
            assert partial and "已核实" in partial["brief"]
            assert not any(t in partial["brief"] for t in MATERIALS)
        monkeypatch.setattr(agent.store, "clock", lambda: queued["next_at"] + 1)
        await agent.run(agent.store.claim())
        with closing(agent.db.connect()) as c:
            assert not personal_delivery.lookup(c, agent.settings, msg)
        assert packages(agent).count("workflow_partial") == 1
    assert packages(agent).count("workflow") == 1
    assert sorted(calls) == sorted([*TOOLS, *(["github_2"] if failure == "source" else [])])
    data = view(agent, job)
    assert data["outcome"] == "done"
    assert [g["status"] for g in data["goals"]] == ["done"] * 3
    assert all(g["evidence"][0]["url"] for g in data["goals"])
    assert all(t in data["result"] for t in MATERIALS)
    assert model.await_count == 3 + len(errs)


async def test_hidden_claim_missing_must_not_complete(agent, monkeypatch):
    research_stub(monkeypatch)
    scripted(agent, [select(*TOOLS), *([replies()[0], reply(accepted=[1, 2])] * 2)])
    job = await start(agent, RESEARCH)
    await agent.run(job)
    assert view(agent, job)["outcome"] != "done"
    assert "workflow" not in packages(agent)


async def test_restarted_inflight_unknown_never_replays(agent):
    model = scripted(agent, [])
    job = await start(agent, RESEARCH)
    with agent.db.transaction() as c:
        c.execute(
            "UPDATE workflow_inputs SET cache=json_set(cache,'$.workflow_inflight',1) WHERE job=?",
            (job["id"],),
        )
    await agent.run(job)
    assert agent.store.get(job["id"])["reason"] in ("uncertain", "interrupted")
    assert not agent.store.claim()
    model.assert_not_awaited()


def prepare_mail(agent, *, two=False):
    worker, api, _ = mailbox(agent)
    msg = api.message_data["mid"]
    for header in msg["payload"]["headers"]:
        if header["name"] == "Subject":
            header["value"] = "课程统计"
    blob = xlsx(SOURCE)
    excel = dict(
        partId="3",
        filename="课时.xlsx",
        mimeType="application/octet-stream",
        body=dict(attachmentId="bb", size=len(blob)),
    )
    msg["payload"]["parts"].append(excel)
    if two:
        msg["payload"]["parts"].append(dict(excel, partId="4", filename="其他课时.xlsx"))
    api.attachment.return_value = {"data": base64.urlsafe_b64encode(blob).decode()}
    return worker, api, blob


@pytest.mark.parametrize("timed", [True, False])
async def test_selected_mail_attachment_calc_and_file(agent, monkeypatch, timed):
    worker, api, blob = prepare_mail(agent)
    text = ("明天上午九点" if timed else "") + MAIL
    python = select("python_2")
    python["tool_calls"][0]["function"]["arguments"] = json.dumps(
        {"code": "import pandas as pd\na = pd.read_excel('/input/input1.xlsx')"}
    )
    body = "已核实计算输出为 输入3行，输出2行"
    model = scripted(
        agent,
        [
            select("mail_1"),
            python,
            reply(
                claims=[
                    claim(1, "找到表格", "已核对所选邮件与唯一匹配的表格附件"),
                    claim(2, "共有两个月的课时", body),
                ]
            ),
            reply(accepted=[1, 2]),
        ],
    )
    message = q(text)
    answer = await agent.router.handle(message)
    assert "后台队列" in answer
    if timed:
        assert not agent.store.claim()
        assert "09:00" in answer
        api.search.assert_not_awaited()
        model.assert_not_awaited()
        with closing(agent.db.connect()) as c:
            due = c.execute("select next_at from agent_jobs").fetchone()[0]
            assert stamp(due).endswith("09:00")
            assert not c.execute("select 1 from mail_reads").fetchone()
        import time
        from functools import partial
        from packages.core import private_memory

        # The reader creates its own document library after the scheduled time jump.
        # Its default clock was bound at import, which can put the upload over a day in the past.
        monkeypatch.setattr(time, "time", lambda: due + 1)

        def current_time():
            return time.time()

        monkeypatch.setattr(agent.store, "clock", current_time)
        monkeypatch.setattr(agent.memory, "clock", current_time)
        monkeypatch.setattr(agent.memory.library, "clock", current_time)
        monkeypatch.setattr(
            private_memory, "PrivateMemory", partial(private_memory.PrivateMemory, clock=current_time)
        )
    job = agent.store.claim()
    assert view(agent, job)["goals"][1]["depends_on"] == ["mail_1"]
    sandbox = AsyncMock(
        return_value={
            "text": "不能作为证据的打印结果",
            "files": [{"name": "result.csv", "data": base64.b64encode(OUTPUT.encode()).decode()}],
        }
    )
    monkeypatch.setattr(sandbox_host, "request", sandbox)
    await drain(agent, worker, job)
    assert api.search.await_args.args[0] == 'subject:"课程统计"'
    api.attachment.assert_awaited_once_with("mid", "bb")
    sandbox.assert_awaited_once()
    assert sandbox.await_args.args[-1] == {"input1.xlsx": blob}
    assert [v["function"]["name"] for v in model.await_args_list[0].kwargs["tools"]] == ["mail_1"]
    assert [v["function"]["name"] for v in model.await_args_list[1].kwargs["tools"]] == ["python_2"]
    assert "不能作为证据" not in str(model.await_args_list)
    assert view(agent, job)["outcome"] == "done", dict(agent.store.get(job["id"]))
    with closing(agent.db.connect()) as c:
        if timed:
            assert c.execute("select uploaded from private_documents").fetchone()[0] == due + 1
        assert c.execute("select body from owner_artifacts").fetchone()[0] == OUTPUT.encode()
        uploads = c.execute("select * from outbox where message_format='file'").fetchall()
        assert len(uploads) == 1
        assert all(OUTPUT not in r["body"] for r in uploads)
        upload = uploads[0]
        brief = c.execute(
            "select * from outbox where body=? and message_format='text'", (upload["body"],)
        ).fetchone()
        assert brief and upload["next_attempt"] == upload["expires_at"]
    client = AsyncMock()
    client.send_owner_table.return_value = "123"
    assert await personal_delivery.transmit(agent.settings, agent.db, client, upload) is None
    client.send_owner_table.assert_not_awaited()
    with agent.db.transaction() as c:
        personal_delivery.acknowledged(agent.db, c, brief, "122")
        assert (
            c.execute(
                "select next_attempt from outbox where dedupe_key=?", (upload["dedupe_key"],)
            ).fetchone()[0]
            == 0
        )
    if timed:
        monkeypatch.setattr(time, "time", lambda: upload["expires_at"] + 1)
        assert await personal_delivery.transmit(agent.settings, agent.db, client, upload) is None
        client.send_owner_table.assert_not_awaited()
    else:
        assert await personal_delivery.transmit(agent.settings, agent.db, client, upload) == "123"
        with agent.db.transaction() as c:
            personal_delivery.acknowledged(agent.db, c, upload, "123")
        assert await personal_delivery.transmit(agent.settings, agent.db, client, upload) is None
        client.send_owner_table.assert_awaited_once_with("result.csv", OUTPUT.encode())


async def test_ambiguous_attachment_before_import(agent):
    worker, api, _ = prepare_mail(agent, two=True)
    model = scripted(agent, [select("mail_1")])
    job = await start(agent, MAIL)
    await drain(agent, worker, job)
    assert view(agent, job)["outcome"] == "needs_input"
    api.attachment.assert_not_awaited()
    assert model.await_count == 1


async def test_changed_mailbox_blocks_before_execution(agent):
    prepare_mail(agent)
    job = await start(agent, MAIL)
    mail_queue.bind_account(agent.db, agent.settings, "1" * 24)
    model = scripted(agent, [])
    await agent.run(job)
    model.assert_not_awaited()
    with closing(agent.db.connect()) as c:
        assert not c.execute("select 1 from mail_reads").fetchone()


@pytest.mark.parametrize(
    "text", ["每天九点" + MAIL, "明天" + MAIL, "今天十点和明天十点" + MAIL, "一会再说，不要" + MAIL]
)
async def test_unclear_or_repeating_mail_never_downloads(agent, text):
    _, api, _ = prepare_mail(agent)
    await agent.execute(q(text))
    assert not agent.store.claim()
    api.attachment.assert_not_awaited()


def test_reminder_target_period_is_not_execution_time():
    for text in ("帮我查一下下周有哪些提醒", "现在查看下个月的日程", "看看明天的待办"):
        assert not workflow_dialogue.is_scheduled(text)
    for text in ("下周帮我查一下有哪些提醒", "帮我查一下下周有哪些提醒，明早再查一次"):
        assert workflow_dialogue.is_scheduled(text)


def test_schedule_guard_ignores_gmail_filter():
    assert not workflow_dialogue.is_scheduled("查询邮件 subject:明天上午九点")
    assert not workflow_dialogue.is_scheduled("找最新一封主题为“每天十点查询”的邮件，把表格汇总给我")
    assert workflow_dialogue.is_scheduled("明天上午九点" + MAIL)


@pytest.mark.parametrize(
    "invalid",
    [
        "月份,课时\n",
        "月份,课时\n2026-01,1\n2026-02,10",
        "月份,课时\n2026-01,7",
        "月份,课时\n2026-01,7\n2026-01,4",
        "a,b\n2026-01,7\n2026-02,4",
        "月份,课时\n2026-01,=7\n2026-02,4",
    ],
)
async def test_bad_or_incomplete_monthly_result(invalid):
    with pytest.raises(ValueError):
        await validate({"input1.xlsx": xlsx(SOURCE)}, {"out.csv": invalid.encode()}, MAIL)


async def test_verified_table_agrees_per_month_and_total():
    stats = await validate({"input1.xlsx": xlsx(SOURCE)}, {"out.csv": OUTPUT.encode()}, MAIL)
    assert stats == dict(columns=["月份", "课时"], source_rows=3, rows=2, sums={"课时": "11"})


@pytest.mark.parametrize("text", [RESEARCH, MAIL, "明天上午九点" + RESEARCH, "明天上午九点" + MAIL])
async def test_disabled_combinations_never_dispatch_as_immediate(agent, text):
    prepare_mail(agent)
    agent.db.set_state("features", "workflow_combinations", False)
    assert "关闭" in await agent.execute(q(text))
    assert not agent.store.claim()
    with closing(agent.db.connect()) as c:
        assert not c.execute("select 1 from mail_reads").fetchone()
        assert not c.execute("select 1 from agent_jobs").fetchone()


async def test_pause_resume_scheduled_public_does_not_start_early(agent):
    answer = await agent.execute(q("明天上午九点" + RESEARCH))
    assert "09:00" in answer
    task = answer.split("#")[1][:10]
    original = agent.store.get(task)
    agent.store.control(task, "pause", 1)
    agent.store.control(task, "resume", 2)
    assert not agent.store.claim()
    assert original["next_at"] == agent.store.get(task)["next_at"]


async def test_budget_preserves_verified_sources_and_does_not_draft_without_review(agent, monkeypatch):
    calls = research_stub(monkeypatch)
    agent.db.set_state("agent_limits", agent.metrics.key, {"per_run": 3})
    model = scripted(agent, [select(*TOOLS), reply(claims=[])])
    job = await start(agent, RESEARCH)
    await agent.run(job)
    paused = agent.store.get(job["id"])
    assert paused["state"] == "paused" and paused["reason"] == "run_limit"
    assert sorted(calls) == sorted(TOOLS) and model.await_count == 2
    assert packages(agent) == ["workflow_partial"]
    agent.db.set_state("agent_limits", agent.metrics.key, {"per_run": 6})
    agent.store.control(job["id"], "resume", paused["version"])
    scripted(agent, replies())
    await agent.run(agent.store.claim())
    assert sorted(calls) == sorted(TOOLS)
    assert packages(agent) == ["workflow_partial", "workflow"]
    assert view(agent, job)["outcome"] == "done"


@pytest.mark.parametrize(
    "text",
    [
        "明天上午九点把主题为“名单”的邮件里的 Excel 去重生成表格发给我",
        "找最新一封主题为“课程统计”的邮件，下午四点再把其中的 Excel 按月份汇总，生成新的表格发给我。",
        "找最新一封主题为“课程统计”的邮件，十一点再把其中的 Excel 按月份汇总，生成新的表格发给我。",
        "下周把主题为“名单”的邮件里的 Excel 分组，生成表格发给我",
        "日后把主题为“名单”的邮件里的 Excel 排序，生成表格发给我",
        "等下课再把主题为“名单”的邮件里的 Excel 排序，生成表格发给我",
        "Tomorrow at 9 AM " + MAIL,
        "next week " + MAIL,
        MAIL + " in 30 minutes",
        "Find my latest Gmail attachment and sort the Excel tomorrow at 9 AM",
    ],
)
async def test_no_immediate_mail_fallback_on_deferred_table_action(agent, text):
    _, api, _ = prepare_mail(agent)
    assert workflow_dialogue.is_scheduled(text)
    answer = await agent.router.handle(q(text))
    assert answer and "北京时间" in answer
    assert not agent.store.claim()
    with closing(agent.db.connect()) as c:
        assert not c.execute("select 1 from mail_reads").fetchone()
        if text.startswith("明天上午九点"):
            assert "09:00" in answer
            assert c.execute("select next_at from agent_jobs").fetchone()[0] > agent.store.clock()
        else:
            assert not c.execute("select 1 from agent_jobs").fetchone()
    api.search.assert_not_awaited()
    agent.router.chat.gpt_llm.complete_message.assert_not_awaited()
