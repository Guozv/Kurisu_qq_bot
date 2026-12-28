"""Synthetic cross-tool runs with owner-bound file versions and an offline fake Gmail provider."""

import asyncio
import base64
import hashlib
import json
from contextlib import closing
from unittest.mock import AsyncMock
import pytest

from packages.core import mail_queue, personal_delivery, workflow_private
from packages.core.workflow_calculation import check_file
from scripts import sandbox_host
from services.gmail_notifier.reader import ReadWorker
from test_admin_management import env as env
from test_gmail import FakeAPI
from test_mail_reader import sample
from test_workflow import q, agent as agent, select, scripted, reply, start, claim


async def document(a, name, body, **kwargs):
    item = a.memory.library.add(name, body, **kwargs)
    assert await a.memory.library.tick()
    return item


def result(a, job):
    with closing(a.db.connect()) as c:
        artifact = c.execute(
            "select * from outbox where dedupe_key like 'personal:%' order by rowid desc"
        ).fetchone()
        assert artifact is not None, dict(a.store.get(job["id"]))
        data = personal_delivery.lookup(c, a.settings, artifact)
        return artifact, data["brief"] if data else ""


async def test_two_documents_exact_binding_and_deletion(agent):
    texts = ["第一份文档介绍的是锻炼需要一小时", "第二份文档介绍的是锻炼需要两小时"]
    for i, t in enumerate([*texts, "不得出现的第三份文档"]):
        await document(agent, f"d{i}.txt", t.encode())
    model = scripted(
        agent,
        [
            select("document_1", "document_2"),
            reply(claims=[claim(i + 1, t, t) for i, t in enumerate(texts)]),
            reply(accepted=[1, 2]),
        ],
    )
    req = q("比较文件 #1 和 #2 的锻炼要求")
    receipt = await agent.router.handle(req)
    assert "后台队列" in receipt
    job = agent.store.claim()
    await agent.run(job)
    artifact, answer = result(agent, job)
    assert "文件 #1" in answer and "文件 #2" in answer
    assert "不得出现的第三份" not in str(model.await_args_list)
    assert all(not call.kwargs["web_search"] for call in model.await_args_list)
    agent.memory.library.change(1, 1, "delete")
    assert not personal_delivery.allowed(agent.settings, agent.db, artifact)
    with closing(agent.db.connect()) as c:
        assert c.execute("select count(*) from workflow_inputs").fetchone()[0] == 0


async def test_cross_project_and_negated_orders_rejected(agent):
    p = agent.memory.project("create", name="项目甲")
    qid = agent.memory.project("create", name="项目乙")
    for pid in (p, qid):
        await document(agent, f"{pid}.txt", b"text", project=pid)
    assert "不同项目" in await agent.execute(q("比较文件 #1 和 #2"))
    for text in (
        "提醒我用 Python 计算文件 #1",
        "不要绘制文件 #1 的趋势图",
        "能不能对比文件 #1 和 #2",
        "如何处理文件 #1",
        "比较文件 #1 与 https://example.org/",
    ):
        assert workflow_private.route(agent, q(text)) is None
    assert not agent.store.claim()


def program(code):
    action = select("python_1")
    action["tool_calls"][0]["function"]["arguments"] = json.dumps({"code": code})
    return action


async def test_analysis_requires_verified_artifact(agent, monkeypatch):
    payload = b"category,count\na,2\nb,3\n"
    await document(agent, "source.csv", payload, reply=78)
    await document(agent, "unrelated.csv", b"private,hidden")
    summary = "已核实计算输出为 共有五个样本且分类总计正确"
    data = {
        "text": "共有五个样本且分类总计正确",
        "files": [{"name": "result.csv", "data": base64.b64encode(b"total\n5").decode()}],
    }
    service = AsyncMock(side_effect=[{"text": "处理完成", "files": []}, data])
    monkeypatch.setattr(sandbox_host, "request", service)
    code = "print(open('/input/input1.csv').read())"
    model = scripted(
        agent,
        [program(code), program(code), reply(claims=[claim(1, "共五个样本", summary)]), reply(accepted=[1])],
    )
    msg = q("用 Python 统计这个文件并生成 CSV", reply_message_id=78)
    assert "后台队列" in await agent.execute(msg)
    job = agent.store.claim()
    await agent.run(job)
    assert service.await_count == 2 and service.await_args.args[-1] == {"input1.csv": payload}
    row, text = result(agent, job)
    assert "result.csv" in text and ("工具与权限" in text or "/#global/agent/tools" in text)
    assert all(not args.kwargs["web_search"] for args in model.await_args_list)
    with closing(agent.db.connect()) as c:
        produced = c.execute("select name,body,docs from owner_artifacts").fetchall()
        assert len(produced) == 1 and produced[0]["body"] == b"total\n5"
        assert json.loads(produced[0]["docs"]) == [{"id": 1, "version": 1}]
        assert not c.execute("select * from workflow_outputs").fetchall()
    agent.memory.library.change(1, 1, "delete")
    assert not personal_delivery.allowed(agent.settings, agent.db, row)
    with closing(agent.db.connect()) as c:
        assert not c.execute("select 1 from owner_artifacts").fetchone()


async def test_analysis_never_publishes_without_review(agent, monkeypatch):
    await document(agent, "source.csv", b"x,y\na,2")
    fake = AsyncMock(
        return_value={
            "text": "未能验证数值",
            "files": [{"name": "result.csv", "data": base64.b64encode(b"x,y\na,2").decode()}],
        }
    )
    monkeypatch.setattr(sandbox_host, "request", fake)
    job = await start(agent, "统计文件 #1 的行数并生成 CSV")
    scripted(agent, [program("print('/input/input1.csv')"), TimeoutError()])
    await agent.run(job)
    assert agent.store.get(job["id"])["state"] == "paused"
    with closing(agent.db.connect()) as c:
        assert not c.execute("select * from owner_artifacts").fetchone()
        assert c.execute("select * from workflow_outputs").fetchone()
    agent.memory.library.change(1, 1, "delete")
    with closing(agent.db.connect()) as c:
        assert not c.execute("select * from workflow_outputs").fetchone()


@pytest.mark.parametrize(
    "name,blob", [("x.png", b"bad"), ("x.xlsx", b"bad"), ("x.json", b"bad"), ("x.csv", b"\0")]
)
async def test_bad_file_rejected(name, blob):
    assert not await check_file(name, blob)


def mailbox(agent):
    digest = hashlib.sha256(b"owner@example.com").hexdigest()[:24]
    mail_queue.bind_account(agent.db, agent.settings, digest)
    api = FakeAPI()
    msg = sample()
    body = "原始附件中的课程考试计划在周末"
    msg["payload"]["parts"][1]["body"]["size"] = len(body.encode())
    api.search = AsyncMock(return_value=[{"id": "mid"}])
    api.metadata = AsyncMock(return_value=msg)
    api.message_data = {"mid": msg}
    api.attachment = AsyncMock(return_value={"data": base64.urlsafe_b64encode(body.encode()).decode()})
    worker = ReadWorker(agent.settings.model_copy(update={"bot_qq": 0}), agent.db, api)
    return worker, api, body


async def drain(a, w, j):
    async with asyncio.timeout(16):
        task = asyncio.create_task(a.run(j))
        try:
            while not task.done():
                await w.tick()
                await a.memory.library.tick()
                await asyncio.sleep(0.06)
            await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_mail_selected_attachment_only(agent):
    worker, api, body = mailbox(agent)
    query = "搜索邮件 from:faculty@example.org 并总结最新一封的附件"
    job = await start(agent, query)
    gpt = scripted(
        agent, [select("mail_1"), reply(claims=[claim(1, "课程考试安排在周末", body)]), reply(accepted=[1])]
    )
    await drain(agent, worker, job)
    assert api.search.await_count == 1 and api.search.await_args.args[0] == "from:faculty@example.org"
    api.attachment.assert_awaited_once()
    assert "faculty@example.org" not in str(gpt.await_args_list)
    assert "mail.google.com" not in str(gpt.await_args_list)
    assert all(not args.kwargs["web_search"] for args in gpt.await_args_list)
    row, text = result(agent, job)
    assert "周末" in text and "mail.google.com" in text
    agent.memory.library.change(1, 1, "delete")
    assert not personal_delivery.allowed(agent.settings, agent.db, row)


async def test_mail_multiple_asks_before_read(agent):
    worker, api, body = mailbox(agent)
    api.search.return_value = [{"id": "mid"}, {"id": "second"}]
    other = sample()
    other["id"] = "second"
    api.metadata.side_effect = [sample(), other]
    job = await start(agent, "搜索邮件“练习安排”并总结附件")
    scripted(agent, [select("mail_1")])
    await drain(agent, worker, job)
    assert agent.store.get(job["id"])["reason"] == "mail_many"
    assert not api.message_calls


async def test_mail_cancel_is_fenced_in_gmail_service(agent):
    worker, api, body = mailbox(agent)
    job = await start(agent, "搜索邮件“练习安排”并总结附件")
    scripted(agent, [select("mail_1")])

    async def invalidate(*a):
        agent.store.control(job["id"], "cancel", job["version"])
        return [{"id": "mid"}]

    api.search.side_effect = invalidate
    await drain(agent, worker, job)
    api.metadata.assert_not_awaited()
    assert not api.message_calls and agent.store.get(job["id"])["state"] == "cancelled"
