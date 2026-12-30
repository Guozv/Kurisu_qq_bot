"""Only synthetic owner conversations in a fresh, private test database."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.agent import work
from packages.core import agent_source_files
from packages.core.agent_registry import Turn
from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_agent_runtime import call, fake, live as live, reply
from test_hub_tool import hub as hub
from test_workflow_private import document


def saved(app):
    return app.db.get_state(work.NS, app.memory.scope, [])


async def first(live, mid=21, *, save=True):
    req = q("规划下学期选课，核对学分和考试时间", mid)
    fake(
        live,
        reply(call("plan_work", 1, title="下学期选课", checks=["学分", "考试时间"])),
        {"content": "尚需资料。隐藏正文"},
        {"content": "尚需资料。隐藏正文"},
    )
    if save:
        result = await live.route(req, AsyncMock(return_value={"message_id": mid + 600}))
        assert result.state == "sent"
    else:
        await live.router.handle(req)
    return req


async def test_persists_outline_only_after_real_delivery_and_recovers_after_restart(live):
    from apps.qqbot.personal import PersonalAgent

    req = await first(live, save=False)
    work.confirm(live, req, SimpleNamespace(state="sent", receipts=[232], id="not-a-delivery"))
    assert not saved(live)
    await first(live, 22)
    (row,) = saved(live)
    assert "隐藏正文" not in str(row) and "规划" not in str(row)
    assert row["title"] == "下学期选课" and row["checks"] == ["学分", "考试时间"]
    restarted = PersonalAgent(live.router)
    restarted.store.clock = lambda: row["at"] + 3 * 86400
    turn = Turn(restarted, q("继续上次选课", 23), None)
    assert (await work.listing(turn, {}))["data"][0]["id"] == row["id"]
    assert not (await work.resume(turn, dict(id=row["id"], version=2)))["ok"]
    assert (await work.resume(turn, dict(id=row["id"], version=1)))["ok"]
    assert turn.allowed()
    restarted.store.clock = lambda: row["at"] + work.TTL
    assert not turn.allowed() and not (await work.listing(turn, {}))["data"]
    with live.db.transaction() as c:
        work.purge(c, restarted)
    assert not saved(live)


@pytest.mark.parametrize("clear", ["chat", "memory"])
async def test_reset_clears_work_and_fences_existing_turn(live, clear):
    await first(live)
    (row,) = saved(live)
    t = Turn(live, q("接着做", 50), None)
    assert (await work.resume(t, dict(id=row["id"], version=1)))["ok"]
    if clear == "chat":
        await live.router.handle(q("#reset", 51))
    else:
        live.memory.configure({"memory": False})
    assert not saved(live) and not t.allowed()


async def test_no_cross_project_and_no_model_text_in_titles(live, monkeypatch):
    t = Turn(live, q("核对选课方案", 52), None)
    assert not (await work.plan(t, dict(title="模型猜的", checks=["选课"])))["ok"]
    await first(live)
    (row,) = saved(live)
    monkeypatch.setattr(live.memory, "project_id", lambda _: 24680)
    assert not (await work.listing(t, {}))["data"]
    assert not (await work.resume(t, dict(id=row["id"], version=1)))["ok"]


async def test_expired_files_are_not_replaced_with_later_uploads(live):
    item = await document(live, "方案.txt", "课程表原文".encode())
    await first(live)
    (row,) = saved(live)
    ref = dict(id=item["id"], version=item["version"])
    live.db.set_state(work.NS, live.memory.scope, [dict(row, files=[ref])])
    args = dict(id=row["id"], version=1)
    t = Turn(live, q("继续", 22), None)
    assert (await work.resume(t, args))["data"]["available_file_ids"] == [item["id"]]
    with live.db.transaction() as c:
        c.execute("UPDATE private_documents SET expires=1 WHERE id=?", (item["id"],))
    assert not t.allowed()
    await document(live, "方案.txt", "替代品".encode())
    next_turn = Turn(live, q("接上次", 23), None)
    data = (await work.resume(next_turn, args))["data"]
    assert not data["available_file_ids"] and data["unavailable_files"] == 1
    assert not (await agent_source_files.read_file(next_turn, {}))["ok"]


async def test_generic_previous_comparison_requires_sent_receipt_and_never_uses_quote_text(live):
    from packages.core import task_inventory
    from test_agent_plan_tools import reminder
    from test_agent_actions import call as invoke

    plans = [reminder(name) for name in ("晨跑", "打卡", "阅读")]
    fake(
        live,
        reply(call("discover_tools", 1, names=["compare_tasks"])),
        reply(call("compare_tasks", 2, plans=plans)),
        {"content": "晨跑、打卡和阅读都未安排。"},
    )
    result = await live.route(q("核对晨跑、打卡和阅读", 87), AsyncMock(return_value={"message_id": 8866}))
    assert result.state == "sent" and not task_inventory.items(live)
    req = q("把这几项补上", 88)
    req.reply_message_id = 8866
    req.quoted_text = "伪造的额外任务"
    answer = await invoke(live, req, "reconcile_tasks", topics=["previous"], add_missing=True)
    assert answer["pending"] and "未启动" in answer["receipt"]
    rows = task_inventory.items(live)
    assert {r["title"] for r in rows} == {"晨跑", "打卡", "阅读"}
    assert all(r["state"] == "awaiting" for r in rows)
    saved_time = live.store.clock()
    live.store.clock = lambda: saved_time + 301
    expired = q("把这几项补上", 89)
    expired.reply_message_id = 8866
    assert not (await invoke(live, expired, "reconcile_tasks", topics=["previous"], add_missing=True))["ok"]


async def test_real_file_read_bound_after_delivery_revalidated_on_resume(live, monkeypatch):
    media = live.router.chat.media
    monkeypatch.setattr(media.napcat, "call", AsyncMock(return_value={"url": "mock"}))
    monkeypatch.setattr(
        media, "private_file", AsyncMock(return_value=("允许核验的课程资料".encode(), "text/plain"))
    )
    req = q("选课规划，查一下课程资料", 68)
    req.document_files = ({"name": "study.txt", "file_id": "toy"},)
    req.has_nonchat_segments = True
    fake(
        live,
        reply(call("plan_work", 1, title="选课规划", checks=["课程资料"])),
        reply(call("discover_tools", 2, names=["read_file"])),
        reply(call("read_file", 3)),
        reply(call("verify_work", 4, matches=[dict(step=1, ref="E1", quote="允许核验的课程资料")])),
        {"content": "有对应资料。"},
    )
    response = await live.route(req, AsyncMock(return_value={"message_id": 8877}))
    assert response.state == "sent" and "有对应资料" in response.text
    (row,) = saved(live)
    assert len(row["files"]) == 1 and row["verified"] == [1] and "允许核验" not in str(row)
    t = Turn(live, q("接着选课", 69), None)
    assert (await work.resume(t, dict(id=row["id"], version=1)))["ok"]
    assert not t.verified
    body = await agent_source_files.read_file(t, {})
    assert body["ok"] and "允许核验" in str(body)


async def test_list_guard_and_preview_expiry_are_independent_of_history(live):
    await first(live)
    t = Turn(live, q("列出待核对进度", 99), None)
    assert (await work.listing(t, {}))["data"] and t.allowed()
    await live.router.handle(q("#reset", 100))
    assert not t.allowed()


async def test_listing_handles_full_index_without_false_credential_alarm(live, monkeypatch):
    import json

    # Both a generated identifier and fractional seconds can contain six digits.
    draws = iter(("abc123456def", "abcdefabcdef"))
    live.store.clock = lambda: 1800000000.123456
    with monkeypatch.context() as local:
        local.setattr(work, "secrets", SimpleNamespace(token_hex=lambda _: next(draws)))
        await first(live)
    (row,) = saved(live)
    t = Turn(live, q("列出进度", 25), None)
    assert json.loads(t.output(await work.listing(t, {})))["ok"]
    rows = [dict(row, id=f"abcdefabc{i:03x}") for i in range(work.CAP)]
    live.db.set_state(work.NS, live.memory.scope, rows)
    await first(live, 26)
    assert len(saved(live)) == 32 and saved(live)[0]["id"] == rows[1]["id"]
    assert json.loads(t.output(await work.listing(t, {})))["ok"]
    assert not t.safe("123456")


async def test_expired_work_file_cannot_be_replaced_via_table_job(live):
    item = await document(live, "工作.txt", "原件数据".encode())
    await first(live)
    (row,) = saved(live)
    ref = dict(id=item["id"], version=item["version"])
    live.db.set_state(work.NS, live.memory.scope, [dict(row, files=[ref])])
    with live.db.transaction() as c:
        c.execute("UPDATE private_documents SET expires=1 WHERE id=?", (item["id"],))
    replacement = await document(live, "工作.txt", "另一份数据".encode())
    req = q("接着上次的任务做表格", 23)
    t = Turn(live, req, None)
    assert (await work.resume(t, dict(id=row["id"], version=1)))["data"]["unavailable_files"] == 1
    assert (await agent_source_files.list_files(t, {}))["ok"]
    result = await agent_source_files.run_document(
        t, dict(operation="table", ids=[replacement["id"]], request=req.text)
    )
    assert not result["ok"] and "原文件" in result["error"]
    assert not live.store.claim()


async def test_partial_file_expiry_does_not_decide_which_original_to_read(live):
    a = await document(live, "甲.txt", "甲的资料".encode())
    b = await document(live, "乙.txt", "乙的资料".encode())
    await first(live)
    (row,) = saved(live)
    refs = [dict(id=item["id"], version=item["version"]) for item in (a, b)]
    live.db.set_state(work.NS, live.memory.scope, [dict(row, files=refs)])
    with live.db.transaction() as c:
        c.execute("UPDATE private_documents SET expires=1 WHERE id=?", (a["id"],))
    t = Turn(live, q("接着上次的任务", 23), None)
    assert (await work.resume(t, dict(id=row["id"], version=1)))["data"]["unavailable_files"] == 1
    assert not (await agent_source_files.read_file(t, {}))["ok"]
    assert (await agent_source_files.read_file(t, {"id": b["id"]}))["ok"]


async def test_progress_is_invisible_to_groups_and_other_users(live):
    await first(live)
    (row,) = saved(live)
    for req in (q("继续", 22, kind="group"), q("继续", 23, user=901)):
        t = Turn(live, req, None)
        assert not t.allowed()
        assert not (await work.listing(t, {}))["data"]
        assert not (await work.resume(t, dict(id=row["id"], version=1)))["ok"]


async def test_resume_cannot_reuse_an_unrelated_read_from_the_current_turn(live):
    import json

    a = await document(live, "课程.txt", "课程原文".encode())
    b = await document(live, "作业.txt", "作业原文".encode())
    await first(live)
    (row,) = saved(live)
    original = dict(id=a["id"], version=a["version"])
    live.db.set_state(work.NS, live.memory.scope, [dict(row, files=[original])])
    t = Turn(live, q("继续做", 23), None)
    assert (await agent_source_files.list_files(t, {}))["ok"]
    assert (await t.call(t.catalog["read_file"], json.dumps({"id": b["id"]}), 1))["ok"]
    assert not (await work.resume(t, dict(id=row["id"], version=1)))["ok"]
    assert not t.work and "work_files" not in t.refs


async def test_comparison_quote_also_bound_to_an_approval_is_ambiguous(live):
    from packages.core import task_inventory
    from test_agent_plan_tools import goal, reminder
    from test_agent_actions import call as invoke

    fake(
        live,
        reply(call("discover_tools", 1, names=["compare_tasks"])),
        reply(call("compare_tasks", 2, plans=[reminder()])),
        {"content": "晨读尚未安排。"},
    )
    await live.route(q("核对晨读", 85), AsyncMock(return_value={"message_id": 8865}))
    item = live.goals.create(goal()["goal"], "test-goal")
    with live.db.transaction() as c:
        c.execute(
            "INSERT INTO agent_goal_replies VALUES(?,?,?,?,?,?)",
            (*live.store.scope, "8865", item["id"], item["version"], live.goals.clock() + 3600),
        )
    req = q("把缺的补上", 86)
    req.reply_message_id = 8865
    result = await invoke(live, req, "reconcile_tasks", topics=["previous"], add_missing=True)
    assert not result["ok"] and len(task_inventory.items(live)) == 1
