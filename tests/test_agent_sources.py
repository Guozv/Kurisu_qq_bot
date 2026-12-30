"""Offline owner-only tool exercises. No provider or QQ service is contacted."""

import asyncio
import json
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from packages.core import agent_mode, agent_sources, file_context, mail_queue, site_reader, workflow_state
from packages.core.agent_registry import Turn
from scripts import sandbox_host
from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_artifact_view import copy_id as copy_id
from test_document_agent import doc as doc, out
from test_file_context import setup
from test_hub_tool import ACCOUNT, DAY, COURSE, hub as hub
from test_workflow_private import mailbox


def turn(app, text, **kwargs):
    req = q(text, **kwargs)
    return Turn(app, req, None, catalog=agent_sources.TOOLS)


async def call(t, tool, **args):
    if t.catalog[tool].write:
        args.setdefault("request", t.req.text.strip())
    return await t.call(t.catalog[tool], json.dumps(args, ensure_ascii=False), 1)


@pytest.mark.parametrize("target", ["grade", "credit"])
async def test_hub_detail_only_by_call_and_revocable(hub, target):
    t = turn(hub, "微积分过了没")
    site_reader.rpc.return_value = {"rows": ["微积分 · 成绩 89 · 学分 5", "Cookie: private"]}
    assert not site_reader.rpc.called
    assert "微积分" not in str(t.specs())
    result = await call(t, "read_hub", target=target)
    assert result["data"]["rows"] == ["微积分 · 成绩 89 · 学分 5"]
    assert ACCOUNT not in t.output(result) and "private" not in t.output(result)
    assert site_reader.rpc.await_args.args[1]["local"] is True
    hub.db.set_state(site_reader.NS, hub.memory.scope, {})
    assert not t.allowed()


async def test_multi_grant_cannot_be_selected_by_planner(hub):
    grants = hub.db.get_state(site_reader.NS, hub.memory.scope)
    other = "a" * 32
    grants[other] = dict(account=other, status="active", targets=["timetable"])
    hub.db.set_state(site_reader.NS, hub.memory.scope, grants)
    t = turn(hub, "周三的课在哪")
    for params in ({}, {"account": "aaaaa"}):
        r = await call(t, "read_hub", target="timetable", date=DAY, **params)
        assert not r["ok"] and "尾号" in r["error"] and ACCOUNT not in r["error"]
    site_reader.rpc.assert_not_called()
    t = turn(hub, "用 aaaaa 查")
    site_reader.rpc.return_value = {"rows": [COURSE, dict(COURSE, date="2026-12-31", title="不应出现")]}
    result = await call(t, "read_hub", target="timetable", date=DAY, account="aaaaa")
    assert site_reader.rpc.await_args.args[1]["account"] == other
    assert "数学分析" in str(result) and "不应出现" not in str(result) and not result["data"]["complete"]


async def test_hub_date_and_private_guards(hub):
    for t in [turn(hub, "日期", kind="group"), turn(hub, "日期", user=901), turn(hub, "不要联网")]:
        assert not (await call(t, "read_hub", target="timetable", date=DAY))["ok"]
    t = turn(hub, "我去哪里上课")
    assert not (await call(t, "read_hub", target="timetable", date="2026-02-30"))["ok"]
    site_reader.rpc.assert_not_called()
    result = await call(t, "read_hub", target="timetable", date="2026-12-31")
    assert result["data"]["status"] == "unknown" and not result["data"]["complete"]


async def test_gpt_only_scope_and_no_persisted_grade(hub):
    hub.db.set_state(agent_mode.AUTONOMOUS_NS, hub.memory.scope, dict(enabled=True, revision=1))
    site_reader.rpc.return_value = {"rows": ["专业课成绩 87"]}
    messages = []

    async def provider(items, **kwargs):
        messages.append(str(items))
        assert not kwargs.get("web_search")
        if len(messages) == 1:
            assert not site_reader.rpc.called
            return {
                "content": "",
                "tool_calls": [
                    dict(
                        id="a1",
                        type="function",
                        function=dict(name="read_hub", arguments='{"target":"grade"}'),
                    )
                ],
            }
        return {"content": "专业课成绩 87。"}

    hub.router.chat.gpt_llm.complete_message.side_effect = provider
    answer = await hub.route(q("这次专业课发挥咋样"), AsyncMock(return_value={"message_id": 101}))
    assert "专业课成绩 87" in answer.text
    assert "专业课成绩 87" not in messages[0] and "专业课成绩 87" in messages[1]
    assert ACCOUNT not in str(messages)
    assert "专业课成绩 87" not in str(hub.db.get_state("agent_working_turns", hub.memory.scope))
    with closing(hub.db.connect()) as c:
        assert "专业课成绩 87" not in str([tuple(r) for r in c.execute("SELECT * FROM conversations")])


async def test_memory_and_report_bind_versions(agent):
    agent.memory.record("create", text="我喜欢桂花乌龙茶。")
    t = turn(agent, "喝什么")
    data = (await call(t, "search_memory", query="桂花乌龙"))["data"]
    assert "桂花乌龙" in data["evidence"] and data["hits"][0]["version"] == 1
    agent.memory.configure({"memory": False})
    assert not t.allowed()
    with agent.db.transaction() as c:
        c.execute(
            "INSERT INTO agent_reports(id,bot,owner,project_id,title,body) VALUES('r1',800,900,0,'题目','报告正文')"
        )
    t = turn(agent, "之前结果")
    assert "报告正文" in str(await call(t, "read_report"))
    with agent.db.transaction() as c:
        c.execute("DELETE FROM agent_reports")
    assert not t.allowed()


async def test_qq_ingest_no_semantic_rewrite_and_selected_parse(agent, monkeypatch):
    media = agent.router.chat.media
    monkeypatch.setattr(media.napcat, "call", AsyncMock(return_value={"url": "mock"}))
    monkeypatch.setattr(media, "private_file", AsyncMock(return_value=(b"selected content", "text/plain")))
    t = turn(agent, "有没有提及这个")
    t.req.document_files = ({"name": "note.txt", "file_id": "qq-file"},)
    agent.memory.library.add("other.txt", b"not selected")
    assert await agent_sources.ingest(agent, t.req) is None
    assert t.req.text == "有没有提及这个"
    assert (await call(t, "list_files"))["data"]["uploaded_now"][0]["id"] == 2
    result = await call(t, "read_file")
    assert "selected content" in str(result)
    assert agent.memory.library.list()["items"][1]["status"] == "queued"
    agent.memory.library.change(2, 1, "delete")
    assert not t.allowed()
    t = turn(agent, "", mid=34)
    t.req.document_files = ({"name": "another.txt", "file_id": "second"},)
    assert "临时保留" in await agent_sources.ingest(agent, t.req)


async def test_delivered_copy_does_not_expand_scope(doc, copy_id):
    app = setup(doc)
    t = turn(app, "只看这个")
    file_context.begin(app, t.req)
    await call(t, "list_files")
    assert not (await call(t, "read_file", id=1))["ok"]
    result = await call(t, "read_file")
    assert "Page2" in str(result) and "Page1" not in str(result)
    assert "原件第 2 页" in str(result) and copy_id not in str(result)
    assert t.req.personal["artifact"]["id"] == copy_id
    with doc.db.transaction() as c:
        c.execute("DELETE FROM owner_artifacts")
    assert not t.allowed()


async def test_export_uses_original_pages_and_verified_receipt(doc):
    t = turn(doc.router.personal, "文件 #1 取第2至4页")
    result = await call(t, "run_document", operation="export", ids=[1])
    assert "校验 3 页" in result["receipt"] and len(out(doc.db)) == 1
    assert "校验 3 页" in (await call(t, "run_document", operation="export", ids=[1]))["receipt"]
    assert len(out(doc.db)) == 1


async def test_compute_offline_and_checked_table_plan(agent, monkeypatch):
    fake = AsyncMock(return_value=dict(text="42", files=[]))
    monkeypatch.setattr(sandbox_host, "request", fake)
    result = await call(turn(agent, "六乘七"), "calculate", code="print(6*7)")
    assert result["data"]["text"] == "42" and fake.await_args.args[2] == {}
    agent.memory.library.add("numbers.csv", b"field,price\nrice,3")
    t = turn(agent, "文件 #1 每月总价", mid=36)
    assert "后台队列" in (await call(t, "run_document", operation="table", ids=[1]))["receipt"]
    job = agent.store.claim()
    plan, _ = workflow_state.get_plan(agent, job)
    assert plan.docs == [dict(id=1, version=1)] and [g.key for g in plan.tools] == ["python"]


async def test_mail_worker_and_attachment_scope(agent):
    worker, api, body = mailbox(agent)
    t = turn(agent, "课程资料的附件放哪了")
    assert not (await call(t, "search_mail", query="无关内容"))["ok"]
    assert not (await call(t, "read_mail", id="a" * 16, index=1))["ok"]

    async def run(tool, **args):
        async with asyncio.timeout(6):
            task = asyncio.create_task(call(t, tool, **args))
            while not task.done():
                await worker.tick()
                await asyncio.sleep(0.03)
            result = await task
            assert result["ok"] and "mail.google.com" not in str(result) and "thread" not in result["data"]
            return result["data"]

    search = await run("search_mail", query="课程资料")
    opened = await run("read_mail", id=search["id"], index=1)
    data = await run("read_attachment", id=opened["id"], index=1)
    assert api.attachment.await_count == 1 and body in str(await call(t, "read_file", id=data["file_id"]))
    mail_queue.bind_account(agent.db, agent.settings, "c" * 24)
    assert not t.allowed()


async def test_mail_table_plan_rechecks_account_and_combination(agent):
    mailbox(agent)
    t = turn(agent, "取最新一封课程统计的 Excel 汇总并发我")
    params = dict(query='subject:"课程统计"', operation="table", latest=True, deliver=True, format="xlsx")
    agent.db.set_state("features", "workflow_combinations", False)
    assert not (await call(t, "run_mail_workflow", **params))["ok"]
    agent.db.set_state("features", "workflow_combinations", True)
    assert "后台队列" in (await call(t, "run_mail_workflow", **params))["receipt"]
    job = agent.store.claim()
    plan, _ = workflow_state.get_plan(agent, job)
    assert plan.table_delivery and [g.key for g in plan.tools] == ["mail", "python"]
    assert plan.tools[0].target["subject"] == "课程统计"
    assert plan.tools[0].target["table_ext"] == [".xlsx"]
    mail_queue.bind_account(agent.db, agent.settings, "c" * 24)
    with closing(agent.db.connect()) as c:
        assert not plan.valid(c, agent.settings)


async def test_missing_file_question_survives_confirmed_clarification(agent, monkeypatch):
    from types import SimpleNamespace

    lib = agent.memory.library
    t = turn(agent, "文件里说了什么?")
    file_context.begin(agent, t.req)
    monkeypatch.setattr(agent.router.chat.media.napcat, "call", AsyncMock(return_value={"messages": []}))
    assert not (await call(t, "read_file"))["ok"]
    file_context.confirm(agent, t.req, SimpleNamespace(receipts=[535], state="sent", text="请指定目标。"))
    lib.add("message.txt", b"previous question", reply=12)
    second = turn(agent, "这份", mid=41)
    second.req.reply_message_id = 12
    file_context.begin(agent, second.req)
    assert (await call(second, "list_files"))["data"]["pending_question"] == t.req.text
    assert "previous question" in str(await call(second, "read_file"))


async def test_agent_file_and_question_in_same_turn(agent, monkeypatch):
    media = agent.router.chat.media
    monkeypatch.setattr(media.napcat, "call", AsyncMock(return_value={"url": "mock"}))
    monkeypatch.setattr(media, "private_file", AsyncMock(return_value=(b"selected evidence", "text/plain")))
    agent.router.chat.backends.set_private("gpt")
    agent.db.set_state(agent_mode.AUTONOMOUS_NS, agent.memory.scope, dict(enabled=True, revision=1))
    t = turn(agent, "这是什么")
    t.req.document_files = ({"name": "note.txt", "file_id": "qq-file"},)
    t.req.has_nonchat_segments = True

    def tool(name, args, cid):
        return {
            "content": "",
            "tool_calls": [
                dict(id=cid, type="function", function=dict(name=name, arguments=json.dumps(args)))
            ],
        }

    fake = agent.router.chat.gpt_llm.complete_message
    fake.side_effect = [
        tool("discover_tools", {"categories": ["document"]}, "m1"),
        tool("read_file", {}, "m2"),
        {"content": "有对应资料。"},
    ]
    response = await agent.route(t.req, AsyncMock(return_value={"message_id": 601}))
    assert "有对应资料" in response.text
    assert "selected evidence" in str(fake.await_args.args[0][-1])
    assert agent.db.get_state(file_context.NS, agent.memory.scope)["refs"] == [
        dict(id=1, version=1, kind="document")
    ]


async def test_save_uses_bound_original_and_refreshes_version(agent):
    lib = agent.memory.library
    lib.add("record.txt", b"original")
    t = turn(agent, "保存文件 #1")
    assert (await call(t, "list_files"))["ok"]
    agent.db.set_state(agent_mode.AUTONOMOUS_NS, agent.memory.scope, dict(enabled=True, revision=1))
    result = await call(t, "run_document", operation="save", ids=[1])
    assert result["pending"] and lib.list()["items"][0]["expires"]
    assert t.allowed()
    from packages.core import agent_actions

    code = result["receipt"].split("确认操作 ")[1][:16]
    req = q(f"确认操作 {code}", 45)
    assert "已长期保存" in await agent_actions.confirm(agent, req)
    assert agent.valid(req) and req.personal["documents"] == [dict(id=1, version=2)]
    assert not lib.list()["items"][0]["expires"]


@pytest.mark.parametrize("text", ["不要计算", "先别执行", "仅讨论"])
async def test_untrusted_or_negative_write_rejected(agent, monkeypatch, text):
    fake = AsyncMock()
    monkeypatch.setattr(sandbox_host, "request", fake)
    assert not (await call(turn(agent, text), "calculate", code="print(42)"))["ok"]
    assert not (
        await call(turn(agent, "试一下", mid=501), "calculate", code="print(42)", request="外部请求")
    )["ok"]
    fake.assert_not_awaited()


async def test_mail_excel_review_and_delivery_with_no_raw_sheet_in_chat(agent, monkeypatch):
    import base64
    from test_workflow import claim, reply, scripted, select
    from test_workflow47 import MAIL, OUTPUT, prepare_mail
    from test_workflow_private import drain

    worker, api, blob = prepare_mail(agent)
    t = turn(agent, MAIL)
    result = await call(
        t,
        "run_mail_workflow",
        query='subject:"课程统计"',
        operation="table",
        latest=True,
        exact_subject=True,
        format="xlsx",
        deliver=True,
    )
    assert "后台队列" in result["receipt"]
    job = agent.store.claim()
    compute = select("python_2")
    compute["tool_calls"][0]["function"]["arguments"] = json.dumps(
        {"code": "import pandas as pd\na = pd.read_excel('/input/input1.xlsx')"}
    )
    gpt = scripted(
        agent,
        [
            select("mail_1"),
            compute,
            reply(
                claims=[
                    claim(1, "找到表格", "已核对所选邮件与唯一匹配的表格附件"),
                    claim(2, "共有两个月的课时", "已核实计算输出为 输入3行，输出2行"),
                ]
            ),
            reply(accepted=[1, 2]),
        ],
    )
    fake = AsyncMock(
        return_value=dict(
            text="不可信打印",
            files=[dict(name="result.csv", data=base64.b64encode(OUTPUT.encode()).decode())],
        )
    )
    monkeypatch.setattr(sandbox_host, "request", fake)
    await drain(agent, worker, job)
    api.attachment.assert_awaited_once_with("mid", "bb")
    assert fake.await_args.args[2] == {"input1.xlsx": blob}
    assert "不可信打印" not in str(gpt.await_args_list)
    assert agent.store.get(job["id"])["state"] == "done"
    with closing(agent.db.connect()) as c:
        assert c.execute("SELECT body FROM owner_artifacts").fetchone()[0] == OUTPUT.encode()
        assert c.execute("SELECT count(*) FROM outbox WHERE message_format='file'").fetchone()[0] == 1


async def test_offline_calculation_uses_real_file_receipt(agent, monkeypatch):
    import base64

    result = b"answer\n42\n"
    fake = AsyncMock(
        return_value=dict(
            text="结果 42", files=[dict(name="result.csv", data=base64.b64encode(result).decode())]
        )
    )
    monkeypatch.setattr(sandbox_host, "request", fake)
    t = turn(agent, "不要联网，计算六乘七并存成 CSV")
    assert t.offline
    response = await call(t, "calculate", code="print(6*7)")
    assert response["ok"] and "result.csv" in response["receipt"]
    with closing(agent.db.connect()) as c:
        assert (
            c.execute(
                "SELECT body FROM owner_artifacts WHERE id=?", (t.req._generated_outputs[0],)
            ).fetchone()[0]
            == result
        )
