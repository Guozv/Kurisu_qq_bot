"""Synthetic private batches and first-party agent outcomes, without network access."""

import asyncio
from contextlib import closing
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from packages.core.agent_metrics import RUN, before_gpt
from packages.core.agent_research import Research
from packages.core.mail_evidence import source_drafts
from packages.core.private_hybrid import batch_stats, private_scope
from test_admin_management import env as env
from test_agent_engine import agent as agent
from test_private_memory import pm as pm, request
from test_research_team import job_for


def output(*texts):
    return json.dumps({"items": [{"index": i, "text": t} for i, t in enumerate(texts)]}, ensure_ascii=False)


async def test_batch_checks_excerpts_and_isolates_owners(pm):
    aux = pm.m.aux
    assert aux.offer("file", ["公开段落"], allowed=lambda: True) is None
    pm.m.configure({"private_qwen": True})
    assert aux.offer("judge", ["来信"], allowed=lambda: True) is None
    assert aux.offer("page", ["无凭据", "token=secret"], allowed=lambda: True) is None
    assert not pm.requests
    pm.outputs.append(output("游戏手柄", "美术设计"))
    batch = aux.offer("page", ["游戏手柄 owner@example.org", "美术设计"], allowed=lambda: True)
    assert not batch.ready()
    assert await batch.wait() == ["游戏手柄", "美术设计"]
    assert len(pm.requests) == 1 and "example.org" not in str(pm.requests)
    stats = batch_stats(pm.db, pm.s)
    assert stats == dict(attempts=1, completed=1, items=2, combined=1, cancelled=0, skipped=0)
    assert pm.m.view()["batch"] == stats
    other = pm.s.model_copy(update={"owner_qq": 901})
    assert not any(batch_stats(pm.db, other).values())
    pm.m.configure({"qwen_page": False})
    assert not batch.ready()
    await pm.hybrid.close()


@pytest.mark.parametrize(
    "bad",
    [
        output("错题"),
        output("与上一条混淆", "资料"),
        '{"items":[{"index":true,"text":"资料"}]}',
        output("助手杜撰了结论", "资料"),
        '{"items":[{"index":1,"text":"资料"},{"index":1,"text":"资料"}]}',
    ],
)
async def test_batch_untrusted_model_response_cannot_invent_or_move_quotes(pm, bad):
    pm.m.configure({"private_qwen": True})
    pm.outputs.append(bad)
    assert await pm.m.aux.offer("page", ["资料", "与上一条混淆"], allowed=lambda: True).wait() == []
    assert not pm.llm.complete.called
    assert batch_stats(pm.db, pm.s)["completed"] == 0
    await pm.hybrid.close()


@pytest.mark.parametrize("revocation", ["task", "mode", "scope", "allowed"])
async def test_queue_bounded_and_rechecks_waiters_before_dispatch(pm, revocation):
    pm.m.configure({"private_qwen": True})
    begin = asyncio.Event()
    release = asyncio.Event()
    valid = [True]

    async def held():
        begin.set()
        await release.wait()
        return output("原文")

    pm.outputs.append(held)
    first = pm.m.aux.offer("page", ["原文"], allowed=lambda: valid[0])
    await asyncio.wait_for(begin.wait(), 1)
    waiting = [pm.m.aux.offer("page", ["第二段"], allowed=lambda: valid[0]) for _ in range(10)]
    assert sum(h is not None for h in waiting) == 7
    if revocation == "task":
        pm.m.configure({"qwen_page": False})
        pm.m.configure({"qwen_page": True})
    if revocation == "mode":
        pm.db.set_state("personal_execution", private_scope(pm.s), dict(enabled=True, revision=2))
    if revocation == "scope":
        pm.s.owner_qq = 901
    if revocation == "allowed":
        valid[0] = False
    release.set()
    assert not any(await asyncio.gather(*(h.wait() for h in [first, *waiting] if h)))
    assert len(pm.requests) == 1 and not pm.llm.complete.called
    assert not pm.hybrid.active
    await pm.hybrid.close()


async def test_downstream_unavailable_does_not_retry_deepseek(pm):
    pm.m.configure({"private_qwen": True})
    pm.outputs.append(httpx.Response(530))
    assert await pm.m.aux.offer("page", ["资料"], allowed=lambda: True).wait() == []
    assert batch_stats(pm.db, pm.s)["attempts"] == 1
    assert not pm.llm.complete.called
    await pm.hybrid.close()


async def test_memory_worker_batches_same_project_only_and_promotion_is_local(pm):
    pm.m.configure({"private_qwen": True})
    pm.m.project("create", name="Alpha")
    pm.m.project("create", name="Bravo")
    for i, text in enumerate(
        ("Alpha 我喜欢黑咖啡，加冰", "Bravo 我喜欢牛奶", "Alpha 我喜欢黑咖啡，每周两杯")
    ):
        req = request(text, mid=i + 1)
        pm.m.confirmed(req, await pm.m.prepare(req))
        pm.now[0] += 1
    pm.outputs.extend([output("我喜欢黑咖啡", "我喜欢黑咖啡"), output("我喜欢牛奶")])
    await pm.m.tick()
    latest = pm.m.view()
    assert len(pm.requests) == 1 and "Bravo" not in str(pm.requests)
    assert latest["learning_queue"] == 1
    assert latest["items"][0]["text"] == "我喜欢黑咖啡"
    assert latest["items"][0]["status"] == "active" and latest["items"][0]["evidence"] == 2
    await pm.m.tick()
    assert len(pm.requests) == 2 and "Alpha" not in str(pm.requests[1])
    assert pm.m.view()["items"][0]["status"] == "candidate"
    assert pm.m.view()["batch"]["combined"] == 1
    await pm.hybrid.close()


async def test_research_ignores_blocked_aux_and_reviewer_gets_every_source(agent, pm):
    job = job_for(agent)
    pm.m.configure({"private_qwen": True})
    agent.memory.aux = pm.m.aux
    started = asyncio.Event()

    async def delayed():
        started.set()
        await asyncio.Event().wait()

    pm.outputs.append(delayed)
    first = "测量结果表明视频渲染的功耗为三十瓦。"
    second = "此结果不适用于其他设备。"
    documents = [
        dict(url="https://a.example.org", title="A", date="", text=first + "技术细节" * 700),
        dict(url="https://b.example.org", title="B", date="", text=second + "其他细节" * 700),
    ]

    async def response(messages, **kw):
        await before_gpt()
        if "claims" in messages[0]["content"]:
            await asyncio.wait_for(started.wait(), 0.5)
            return {
                "content": json.dumps(
                    dict(claims=[dict(kind="事实", text="功耗三十瓦", source=1, quote=first)])
                )
            }
        assert "反例" in messages[0]["content"] and second in messages[1]["content"]
        return {"content": '{"accepted":[1]}'}

    agent.router.chat.gpt_llm.complete_message.side_effect = response
    research = Research(agent, job)
    research.collect = AsyncMock(return_value=documents)
    with agent.metrics.track("agent"):
        token = RUN.set(job)
        try:
            result, _ = await asyncio.wait_for(research.run(), 2)
            # Cancellation and its done callback execute in separate loop turns.
            async with asyncio.timeout(1):
                while pm.m.aux._batches:
                    await asyncio.sleep(0)
        finally:
            RUN.reset(token)
    assert "三十瓦" in result["body"] and len(pm.requests) == 1
    assert len(pm.m.aux._batches) == 0 and not pm.hybrid.active
    assert agent.metrics.summary()["requests"] == 2
    assert not pm.llm.complete.called
    await pm.hybrid.close()


@pytest.mark.parametrize("noise", [True, False])
async def test_single_monitor_noise_requires_gpt_decision(agent, noise):
    store = agent.store
    store.create(
        dict(kind="watch", title="监控更新", url="https://example.org", minutes=5), epoch=0, mid="notice"
    )
    with closing(agent.db.connect()) as c:
        tid = c.execute("SELECT id FROM agent_jobs").fetchone()[0]
    store.control(tid, "approve", 1)
    job = store.claim()
    job["baseline"] = "old-version"
    agent.memory.aux.complete = AsyncMock(return_value="SKIP")
    client = agent.router.chat.gpt_llm
    client.complete_message.return_value = {
        "content": '{"noise":true}' if noise else '{"summary":"更新","body":"新增功能 [1]"}'
    }
    research = Research(agent, job)
    research.collect = AsyncMock(
        return_value=[dict(title="服务更新", date="", text="新增功能文本", url="https://example.org/")]
    )
    report, _ = await research.run()
    assert bool(report) is not noise
    client.complete_message.assert_awaited_once()
    assert "新增功能文本" in client.complete_message.await_args.args[0][1]["content"]
    agent.memory.aux.complete.assert_not_awaited()


async def test_mail_gpt_unavailable_keeps_raw_only_and_does_not_request_aux(agent):
    client = agent.router.chat.gpt_llm
    client.configured = False
    agent.memory.aux.offer = lambda *a, **k: pytest.fail("no external calls")
    assert await agent.process_mail("请于明天会议前提交", False) == {}
    client.configured = True
    assert await agent.process_mail("请于明天会议前提交\n密码=private", False) == {}
    client.complete_message.assert_not_awaited()


def test_mail_source_quotes_are_restored_or_dropped():
    original = "提交作业的日期是 2031-03-04 14:00。"
    text = "邮件时间（北京时间）2031-01-01 13:00\n主题 通知\n" + original
    dd = dict(title="请提交作业", due="2031-03-04 14:00")
    drafts = [
        dict(**dd, evidence=e)
        for e in ["提交作业的日期是 2031年03月04日 14:00。", "另一个作业明天 14:00 截止", "2031-01-01 13:00"]
    ]
    assert source_drafts(drafts, text) == [{**dd, "evidence": original}]


async def test_memory_empty_extract_cannot_suppress_owner_statement(pm):
    pm.m.configure({"private_qwen": True})
    msg = request("我喜欢热咖啡")
    pm.m.confirmed(msg, await pm.m.prepare(msg))
    pm.outputs.append(output(""))
    await pm.m.tick()
    assert [(item["text"], item["status"]) for item in pm.m.view()["items"]] == [
        ("我喜欢热咖啡", "candidate")
    ]
    await pm.hybrid.close()


async def test_memory_inflight_revoke_invalidates_whole_batch(pm):
    pm.m.configure({"private_qwen": True})
    for i, s in enumerate(("我喜欢热咖啡", "我喜欢红茶")):
        msg = request(s, mid=i + 1)
        pm.m.confirmed(msg, await pm.m.prepare(msg))
        pm.now[0] += 1

    async def cancel():
        pm.m.configure({"learning": False})
        return output("我喜欢热咖啡", "我喜欢红茶")

    pm.outputs.append(cancel)
    await pm.m.tick()
    assert not pm.m.view()["total"] and not pm.m.view()["learning_queue"]
    assert pm.m.view()["batch"]["cancelled"] == 1
    assert not pm.llm.complete.called
    await pm.hybrid.close()


async def test_memory_batch_failure_backoff_without_skipping_or_resending(pm):
    pm.m.configure({"private_qwen": True})
    for i, text in enumerate(["我喜欢茶", "我喜欢咖啡"]):
        req = request(text, mid=i + 1)
        pm.m.confirmed(req, await pm.m.prepare(req))
        pm.now[0] += 1
    pm.outputs.extend([httpx.Response(530), output("我喜欢茶", "我喜欢咖啡")])
    await pm.m.tick()
    assert pm.m.view()["learning_queue"] == 2
    pm.now[0] += 100
    await pm.m.tick()
    assert len(pm.requests) == 1
    pm.now[0] += 25
    await pm.m.tick()
    assert len(pm.requests) == 2 and not pm.llm.complete.called
    assert pm.m.view()["total"] == 2
    await pm.hybrid.close()


async def test_bulk_mail_unready_hints_do_not_hold_gpt_or_rewrite_source(agent, pm):
    pm.m.configure({"private_qwen": True})
    agent.memory.aux = pm.m.aux
    entered = asyncio.Event()
    pending = asyncio.Event()

    async def slow():
        entered.set()
        await pending.wait()
        return "{}"

    pm.outputs.append(slow)
    text = (
        "邮件时间（北京时间）2031-01-01 10:00\n主题 通知\n" + ("课程资料" * 350 + "明天 14:00 截止。\n") * 12
    )
    client = agent.router.chat.gpt_llm
    client.complete_message.return_value = {"content": json.dumps({"summary": "课程通知", "drafts": []})}
    async with agent.metrics.bg_slots:
        async with agent.metrics.bg_slots:
            job = asyncio.create_task(agent.process_mail(text, True))
            await asyncio.wait_for(entered.wait(), 2)
        assert await asyncio.wait_for(job, 2) == {"summary": "课程通知", "drafts": []}
    assert not pending.is_set()
    client.complete_message.assert_awaited_once()
    assert "14:00" in client.complete_message.await_args.args[0][1]["content"]
    async with asyncio.timeout(1):
        while pm.m.aux._batches:
            await asyncio.sleep(0)
    assert not pm.hybrid.active and not pm.llm.complete.called
    await pm.hybrid.close()


async def test_duplicate_batch_review_never_reuses_an_unapproved_hint(agent, pm):
    job = job_for(agent)
    pm.m.configure({"private_qwen": True})
    agent.memory.aux = pm.m.aux
    fact = "接口速度变快十个百分点。"
    condition = "只统计核心操作,不含网络开销。"
    documents = [
        dict(url="https://a.example.org", title="A", date="", text=fact + "技术附录" * 700),
        dict(url="https://b.example.org", title="B", date="", text=condition + "附加材料" * 700),
    ]
    pm.outputs.append(output(fact, condition))

    async def reply(messages, **kwargs):
        if "claims" in messages[0]["content"]:
            async with asyncio.timeout(1):
                while pm.m.aux._batches:
                    await asyncio.sleep(0)
            assert batch_stats(pm.db, pm.s)["completed"] == 1
            pm.m.configure({"qwen_page": False})
            return {
                "content": json.dumps({"claims": [dict(kind="事实", quote=fact, text="速度提升", source=1)]})
            }
        assert "hint_offset" not in messages[1]["content"]
        assert condition in messages[1]["content"]
        return {"content": '{"accepted":[1]}'}

    agent.router.chat.gpt_llm.complete_message.side_effect = reply
    r = Research(agent, job)
    r.collect = AsyncMock(return_value=documents)
    assert "速度提升" in (await r.run())[0]["body"]
    await pm.hybrid.close()


async def test_gpt_cannot_inject_unverified_deadline_or_hidden_dates(agent):
    due = "2032-01-01 12:00"
    quote = "2032年01月01日 12:00 截止。"
    text = "邮件时间（北京时间）2031-12-28 14:00\n主题 课程通知\n" + quote
    client = agent.router.chat.gpt_llm
    client.complete_message.return_value = {
        "content": json.dumps(
            dict(
                summary="简要提示",
                drafts=[
                    dict(title="课程报名", project="课程", due=due, evidence=quote),
                    dict(title="伪造事项", due=due, evidence="课程作业已更改至明天截止"),
                    dict(title="登录验证码 123456", due=due, evidence=quote),
                ],
            )
        )
    }
    result = await agent.process_mail(text, False)
    assert result == {
        "summary": "简要提示",
        "drafts": [dict(title="课程报名", project="课程", due=due, evidence=quote)],
    }
    assert not source_drafts(result["drafts"], text, ["仅有主题"])
