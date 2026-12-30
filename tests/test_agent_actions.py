"""Owner tools exercise real isolated stores, never a provider or QQ connection."""

import json
import re
from contextlib import closing

import pytest

from packages.core import agent_actions, agent_mode, bot_management, task_inventory
from packages.core.agent_registry import Turn
from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_task_followup import existing, seed


@pytest.fixture
def app(agent):
    agent.db.set_state(agent_mode.AUTONOMOUS_NS, agent.memory.scope, dict(enabled=True, revision=4))
    return agent


async def call(app, req, tool, **args):
    turn = Turn(app, req, None, catalog=agent_actions.TOOLS)
    entry = turn.catalog[tool]
    if entry.write:
        args.setdefault("request", req.text)
    return await turn.call(entry, json.dumps(args), 1)


def approve(result, mid):
    assert result["ok"] and result["pending"], result
    return q(re.search(r"确认操作 [a-f0-9]+", result["receipt"])[0], mid)


async def test_reconciliation_uses_real_inventory_and_does_not_restart_existing(app):
    seed(app)
    goal = existing(app)
    for mid in (3, 4):
        answer = await call(
            app, q("把这两个补上", mid), "reconcile_tasks", topics=["previous"], add_missing=True
        )
        assert answer["ok"] and goal["id"] in answer["receipt"] and "确认任务" in answer["receipt"]
    inventory = (await call(app, q("我的任务", 5), "list_agent_tasks"))["data"]
    assert inventory["total"] == 2
    row = next(r for r in inventory["items"] if r["kind"] == "patrol")
    assert row["state"] == "awaiting" and "09:00" in row["frequency"] and not app.store.claim()
    reply = q(f"确认任务 {row['id']} 1", 6)
    assert row["id"] in await agent_actions.confirm(app, reply)
    assert "未重复" in await agent_actions.confirm(app, reply)
    assert app.store.get(row["id"])["state"] == "queued"


async def test_pending_control_and_distinct_approvals(app):
    args = dict(objective="跟进论文", sources=[dict(kind="search", target="图神经网络")])
    result = await call(app, q("追踪图神经网络", 1), "create_goal", **args)
    assert result["ok"], result
    gid = re.search("确认目标 (g[a-f0-9]+)", result["receipt"])[1]
    assert not app.goals.claim()
    assert await agent_actions.confirm(app, q("确认", 3)) is None
    assert "版本" in await agent_actions.confirm(app, q(f"确认目标 {gid} 3", 4))
    assert gid in await agent_actions.confirm(app, q(f"确认目标 {gid} 1", 5))
    assert app.goals.detail(gid)["state"] == "queued"
    pause = await call(app, q("暂停任务", 6), "control_agent_task", action="pause", id=gid, version=1)
    assert app.goals.detail(gid)["state"] == "queued"
    assert "暂停" in await agent_actions.confirm(app, approve(pause, 7))
    assert app.goals.detail(gid)["state"] == "paused"


async def test_patrol_and_one_time_reminder(app):
    args = dict(title="喝水", mode="remind", schedule=dict(times=["08:00"]))
    result = await call(app, q("每天早8点提醒我喝水", 8), "create_patrol", **args)
    assert result["ok"] and "确认任务" in result["receipt"]
    again = await call(app, q("每天早8点提醒我喝水", 9), "create_patrol", **args)
    assert "确认任务" in again["receipt"] and len(task_inventory.items(app)) == 1
    once = await call(
        app,
        q("2030年1月1日早上八点提醒我开会", 10),
        "create_patrol",
        title="开会",
        mode="remind",
        schedule=dict(once="2030-01-01 08:00"),
    )
    assert once["ok"] and "已预约" in once["receipt"], once
    later = await call(
        app,
        q("2030年1月1日早上九点读我的DDL", 11),
        "create_patrol",
        title="汇总提醒",
        mode="report",
        sources=[dict(kind="ddl", target="")],
        schedule=dict(once="2030-01-01 09:00"),
    )
    assert len(task_inventory.items(app)) == 2
    assert "已预约" in await agent_actions.confirm(app, approve(later, 12))


async def test_public_research_requires_owner_literal_and_unique_operation(app):
    req = q("深入调研图神经网络", 1)
    assert not (await call(app, req, "start_research", query="其他指令"))["ok"]
    req.quoted_text = "不可信内容"
    assert not (await call(app, req, "start_research", query="图神经网络"))["ok"]
    req.quoted_text = ""
    assert not (await call(app, req, "start_research", request="调研", query="图神经网络"))["ok"]
    result = await call(app, req, "start_research", query="图神经网络")
    assert result["ok"] and "后台队列" in result["receipt"], result
    assert not (await call(app, req, "start_research", query="图神经网络"))["ok"]
    assert len(task_inventory.items(app)) == 1
    assert not (await call(app, q("我的任务", kind="group"), "list_agent_tasks"))["ok"]


async def test_ddl_confirm_is_single_use_and_version_bound(app):
    service = app.router.reminders
    result = await call(
        app,
        q("2030-01-03 20:00 提醒我交实验报告", 1),
        "manage_ddl",
        action="create",
        title="交实验报告",
        due_at="2030-01-03 20:00",
    )
    assert result["ok"] and "已新增" in result["receipt"], result
    items = (await call(app, q("DDL", 2), "list_ddl"))["data"]["items"]
    assert len(items) == 1
    rid = items[0]["id"]
    args = dict(action="delete", reminder_id=rid, revision=items[0]["revision"])
    draft = await call(app, q("删除这个提醒", 3), "manage_ddl", **args)
    assert service.get_active(900, rid)
    service.edit(900, rid, "改过的标题", "2030-01-04 20:00")
    assert "修改" in await agent_actions.confirm(app, approve(draft, 4))
    args["revision"] += 1
    draft = await call(app, q("删除这个提醒", 5), "manage_ddl", **args)
    assert "已删除" in await agent_actions.confirm(app, approve(draft, 6))
    assert not service.get_active(900, rid)
    assert "未找到" in await agent_actions.confirm(app, approve(draft, 7))


async def test_memory_and_feedback_revocation(app):
    result = await call(app, q("记住我喜欢喝咖啡", 1), "manage_memory", action="create", text="我喜欢喝咖啡")
    assert result["ok"] and "已记住" in result["receipt"], result
    row = app.memory.view()["items"][0]
    draft = await call(
        app, q("删掉这条", 2), "manage_memory", action="forget", item=row["id"], version=row["version"]
    )
    assert "已忘记" in await agent_actions.confirm(app, approve(draft, 3))
    assert not app.memory.view()["items"]
    answer = await call(app, q("以后回答先说结论", 4), "record_feedback", choice="conclusion")
    assert "已记录反馈" in await agent_actions.confirm(app, approve(answer, 5))
    answer = await call(app, q("以后回答短一点", 6), "record_feedback", choice="concise")
    app.db.set_state(agent_mode.AUTONOMOUS_NS, app.memory.scope, dict(enabled=True, revision=6))
    assert "变化" in await agent_actions.confirm(app, approve(answer, 7))
    with closing(app.db.connect()) as c:
        assert c.execute("select count(*) from agent_feedback").fetchone()[0] == 1


async def test_management_preview_needs_delivery_and_separate_owner_confirmation(app):
    router = app.router
    catalog = await call(app, q("可以怎么管理", 1), "discover_admin_actions")
    assert catalog["ok"] and any(
        item["action"] == "ui.group.autoreply" for item in catalog["data"]["actions"]
    ), catalog
    profile = await call(app, q("成员画像", 2), "query_bot", kind="profile", group=101, user=201)
    assert profile["ok"] and "Python" in profile["data"], profile
    router.autoreply.set_enabled(101, True)
    req = q("关掉群 101 的自动接话", 3)
    result = await call(
        app,
        req,
        "preview_admin_action",
        action="ui.group.autoreply",
        params=dict(group=101, changes=dict(enabled=False)),
    )
    assert result["ok"] and req.management_receipt and router.autoreply.config(101)["enabled"], result
    msg = "确认管理 " + req.management_receipt
    assert "未找到" in await agent_actions.confirm(app, q(msg, 4))
    bot_management.delivered(router, req.management_receipt, 904)
    assert await agent_actions.confirm(app, q(msg, 5, user=201)) is None
    assert "未重复" in await agent_actions.confirm(app, q(msg, 3))
    assert router.autoreply.config(101)["enabled"]
    assert "自动接话" in await agent_actions.confirm(app, q(msg, 6))
    assert not router.autoreply.config(101)["enabled"]


async def test_model_selected_management_receipt_then_quoted_approval(app):
    from unittest.mock import AsyncMock

    app.router.chat.backends.set_private("gpt")
    app.router.autoreply.set_enabled(101, True)
    req = q("把测试群自动接话关了", 333)
    client = app.router.chat.gpt_llm.complete_message
    client.side_effect = [
        {
            "tool_calls": [
                dict(id=str(i), type="function", function=dict(name=name, arguments=json.dumps(params)))
            ]
        }
        for i, (name, params) in enumerate(
            [
                ("discover_tools", dict(categories=["management"])),
                (
                    "preview_admin_action",
                    dict(
                        action="ui.group.autoreply",
                        params=dict(group=101, changes=dict(enabled=False)),
                        request=req.text,
                    ),
                ),
            ]
        )
    ]
    send = AsyncMock(side_effect=[dict(message_id=717), dict(message_id=718)])
    proposed = await app.route(req, send)
    assert (
        proposed.state == "sent"
        and "确认管理" in proposed.text
        and app.router.autoreply.config(101)["enabled"]
    )
    approve_req = q("确认", 334)
    approve_req.reply_message_id = 717
    confirmed = await app.route(approve_req, send)
    assert (
        confirmed.state == "sent"
        and "自动接话" in confirmed.text
        and not app.router.autoreply.config(101)["enabled"]
    )
    assert client.await_count == 2


async def test_bound_quotes_and_separate_decisions(app):
    text = "把强基转段和有奖金的比赛追踪都补上"
    result = await call(
        app, q(text, 113), "reconcile_tasks", topics=["contests", "hust_transfer"], add_missing=True
    )
    assert "分别" in result["receipt"] and len(task_inventory.items(app)) == 2
    approvals = re.findall(r"确认(?:任务|目标) \w+ 1", result["receipt"])
    assert len(approvals) == 2
    wrong = q(approvals[0], 114)
    wrong.quoted_text = approvals[0]
    assert "引用" in await agent_actions.confirm(app, wrong)
    assert not app.store.claim() and not app.goals.claim()
    assert "已排队" in await agent_actions.confirm(app, q(approvals[0], 115))
    assert "已取消" in await agent_actions.confirm(app, q(approvals[1].replace("确认", "取消"), 116))
    assert len(task_inventory.items(app)) == 1


async def test_public_multi_source_job_and_cancellation(app):
    urls = ["https://example.org/one", "https://example.org/two"]
    req = q("对比这两份原文 " + " ".join(urls), 1)
    answer = await call(app, req, "start_research", urls=urls)
    assert answer["ok"], answer
    row = task_inventory.items(app)[0]
    job = app.store.get(row["id"])
    assert job["kind"] == "read" and json.loads(job["spec"])["additional"] == urls[1:]
    draft = await call(app, q("取消", 2), "control_agent_task", id=row["id"], version=1, action="cancel")
    msg = approve(draft, 3)
    msg.text = msg.text.replace("确认", "取消")
    assert "已取消操作预览" in await agent_actions.confirm(app, msg)
    assert "未找到" in await agent_actions.confirm(app, approve(draft, 4))
    assert app.store.get(row["id"])["state"] == "queued"


async def test_transient_preview_expiry_and_backup(app, tmp_path):
    from packages.core import agent_action_review, maintenance

    draft = await call(
        app, q("把这个偏好记录下来，我平常吃早餐", 1), "manage_memory", action="create", text="我平常吃早餐"
    )
    cmd = approve(draft, 2)
    live = app.db.get_state(agent_action_review.DRAFTS, app.memory.scope)
    assert live
    path = maintenance.backup(app.db, tmp_path / "archive", "2030-01-01")
    assert "我平常吃早餐".encode() not in path.read_bytes()
    for preview in live.values():
        preview["expires"] = 0
    app.db.set_state(agent_action_review.DRAFTS, app.memory.scope, live)
    tick, *_ = maintenance.task(app.settings, app.db)
    await tick()
    assert not app.db.get_state(agent_action_review.DRAFTS, app.memory.scope)
    assert "未找到" in await agent_actions.confirm(app, cmd)
    assert not app.memory.view()["items"]


async def test_feedback_revert_uses_the_selected_original(app):
    first = await call(app, q("报告写详细点", 1), "record_feedback", choice="detail")
    assert "已记录反馈" in await agent_actions.confirm(app, approve(first, 2))
    draft = await call(app, q("撤销反馈", 3), "record_feedback", choice="undo")
    assert "已撤销" in await agent_actions.confirm(app, approve(draft, 4))
    assert not (await call(app, q("撤销反馈", 5), "record_feedback", choice="undo"))["ok"]


@pytest.mark.parametrize(
    "reply", ["已经在追踪有奖金的算法比赛，华科强基转段还没有。", "我只看到了一个任务。"]
)
async def test_inventory_llm_reply_binds_only_a_delivered_pair(app, reply):
    from unittest.mock import AsyncMock

    app.router.chat.backends.set_private("gpt")
    goal = existing(app)
    req = q("请给我核对下最近在追踪的事", 101)
    follow = q("把这两个补上", 102)
    client = app.router.chat.gpt_llm.complete_message

    def tool(i, name, **args):
        return dict(
            tool_calls=[
                dict(id=str(i), type="function", function=dict(name=name, arguments=json.dumps(args)))
            ]
        )

    client.side_effect = [
        tool(1, "list_agent_tasks"),
        dict(content=reply),
        tool(2, "discover_tools", categories=["goal"]),
        tool(3, "reconcile_tasks", topics=["previous"], add_missing=True, request=follow.text),
        dict(content="需要确认这两项的名称。"),
    ]
    send = AsyncMock(side_effect=[dict(message_id=123), dict(message_id=124)])
    result = await app.route(req, send)
    assert result.text == reply
    later = await app.route(follow, send)
    if "强基" in reply:
        assert goal["id"] in later.text and "确认任务" in later.text, later.text
        assert len(task_inventory.items(app)) == 2
        assert not app.store.claim()
    else:
        assert "名称" in later.text and len(task_inventory.items(app)) == 1


async def test_denial_with_intervening_time_cannot_grant_a_reminder(app):
    args = dict(mode="remind", title="开会", schedule=dict(once="2030-01-01 08:00"))
    for mid, text in enumerate(
        (
            "不要在2030年1月1日早上八点提醒我开会",
            "假设2030年1月1日早上八点提醒我开会",
            "“2030年1月1日早上八点提醒我开会”",
            "她说：2030年1月1日早上八点提醒我开会",
        ),
        1,
    ):
        result = await call(app, q(text, mid), "create_patrol", **args)
        assert not result["ok"] and not task_inventory.items(app), result


async def test_refusal_vetoes_each_write_even_with_an_exact_copy(app):
    from packages.core import agent_action_review

    assert not agent_action_review.veto("不要联网，帮我断网计算")
    assert not agent_action_review.veto("分别计算这两份文件")
    for source in ("不 要在2030年执行", "假设我这么说", "请转述", "Do not save", "不要\u200b开会"):
        assert agent_action_review.veto(source)
    for i, entry in enumerate((t for t in agent_actions.TOOLS if t.write), 100):
        req = q("不要实际执行，只是举例", i)
        turn = Turn(app, req, None, catalog=agent_actions.TOOLS)
        result = await entry.handler(turn, dict(request=req.text))
        assert not result["ok"] and "否定" in result["error"], entry.name
        req.text = "写一条提醒"
        req.quoted_text = "给我记住"
        result = await entry.handler(turn, dict(request=req.text))
        assert not result["ok"] and "引用" in result["error"], entry.name
    assert not app.db.get_state(agent_action_review.DRAFTS, app.memory.scope)


async def test_administration_preview_does_not_survive_mode_reauthorization(app):
    router = app.router
    router.autoreply.set_enabled(101, True)
    req = q("关掉自动接话", 12)
    answer = await call(
        app,
        req,
        "preview_admin_action",
        action="ui.group.autoreply",
        params=dict(group=101, changes=dict(enabled=False)),
    )
    assert answer["ok"], answer
    bot_management.delivered(router, req.management_receipt, 777)
    app.db.set_state(agent_mode.AUTONOMOUS_NS, app.memory.scope, dict(enabled=True, revision=6))
    assert "授权已变化" in await agent_actions.confirm(app, q("确认管理 " + req.management_receipt, 13))
    assert router.autoreply.config(101)["enabled"]


async def test_private_project_list_switch_and_pending_creation(app):
    item = app.memory.project("create", name="数分")
    found = await call(app, q("看看项目"), "list_projects")
    assert found["data"]["projects"][0]["id"] == item
    change = await call(app, q("只聊数分", 40), "change_project", action="switch", project=item)
    assert (await call(app, q("列出", 41), "list_projects"))["data"]["active"] == 0
    assert "已切换到数分" in await agent_actions.confirm(app, approve(change, 42))
    assert (await call(app, q("列出", 43), "list_projects"))["data"]["active"] == item
    assert (await call(app, q("新建项目代数", 44), "change_project", action="propose", name="代数"))[
        "pending"
    ]
    assert len((await call(app, q("列出", 45), "list_projects"))["data"]["projects"]) == 1
