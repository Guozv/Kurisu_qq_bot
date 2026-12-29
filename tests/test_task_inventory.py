"""Owner inventory is read-only, scoped and independent of the selected chat backend."""

from unittest.mock import AsyncMock

import pytest

from packages.core import goal_intent, patrol, task_inventory
from packages.core.chat import ConversationScope
from packages.core.personal_tools import CURRENT, get_tools
from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_goal_runner import owner as owner


def goal(app, mid="contest", **kwargs):
    spec = dict(goal_intent.contest_params(), fast_minutes=360)
    spec.update(kwargs)
    return app.goals.create(spec, mid)["id"]


def legacy(app, title="公告更新", **kwargs):
    spec = dict(kind="watch", title=title, minutes=30, query="公告")
    spec.update(kwargs)
    return app.store.create(spec, epoch=0, mid=title).split("#")[1][:10]


def watch(app, *, once=False):
    return patrol.save(
        app.store,
        dict(
            mode="remind",
            title="定时提醒",
            schedule=dict(once=app.now + 3600) if once else dict(times=["13:10"]),
            sources=[],
        ),
        "once" if once else "daily",
    ).split("#")[1][:10]


@pytest.mark.parametrize("backend", ["gpt", "deepseek"])
async def test_owner_sees_goals_patrols_and_legacy_jobs_without_tool_call(owner, backend):
    owner.router.chat.backends.set_private(backend)
    gid, tid, pid = goal(owner), legacy(owner), watch(owner)
    owner.goals.control(gid, 1, "approve")
    owner.store.control(pid, "approve", 1)
    once = watch(owner, once=True)
    single = legacy(owner, "公开研究", kind="research", minutes=0)
    rows = {row["id"]: row for row in task_inventory.items(owner, recurring=True)}
    assert set(rows) == {gid, tid, pid}
    assert rows[gid]["kind"] == "goal" and rows[gid]["state"] == "queued"
    assert rows[gid]["next_at"] == owner.now and rows[gid]["frequency"] == "每 360 分钟"
    assert rows[pid]["kind"] == "patrol" and rows[pid]["version"] == 2
    assert rows[tid]["state"] == "awaiting" and not rows[tid]["next_at"]
    result = await owner.route(q("任务列表"), AsyncMock(return_value={"message_id": 78}))
    assert result.text.count(gid) == 1
    assert all(v in result.text for v in (tid, pid, once, single, "比赛", "已排队", "待确认", "北京时间"))
    assert "2030-01-01 13:10" in result.text
    assert owner.store.get(tid)["state"] == "awaiting"
    owner.router.chat.gpt_llm.complete_message.assert_not_awaited()


def test_hidden_expired_and_unusable_slots(owner):
    gid = goal(owner)
    cancelled = goal(owner, "cancelled")
    owner.goals.control(cancelled, 1, "cancel")
    ending = goal(owner, "ending", ends=owner.now + 60)
    owner.goals.control(ending, 1, "approve")
    tid = legacy(owner)
    owner.store.control(tid, "approve", 1)
    owner.store.control(tid, "pause", 2)
    with owner.db.transaction() as c:
        c.execute("UPDATE agent_goals SET next_at=ends WHERE id=?", (ending,))
    rows = {row["id"]: row for row in task_inventory.items(owner)}
    assert set(rows) == {gid, ending, tid}
    assert rows[tid]["state"] == "paused"
    assert all(not r["next_at"] for r in rows.values())
    assert "到期前不再检查" in task_inventory.describe(rows[ending])
    owner.now += 86401
    rows = {row["id"]: row for row in task_inventory.items(owner)}
    assert set(rows) == {gid, tid}
    assert rows[gid]["state"] == "unavailable" and "过期" in rows[gid]["reason"]
    assert owner.goals.detail(gid)["state"] == "awaiting"


def test_revocation_unknown_and_owner_isolation(owner):
    gid = goal(owner)
    owner.goals.control(gid, 1, "approve")
    hidden = goal(owner, "other")
    inactive = legacy(owner)
    with owner.db.transaction() as c:
        c.execute("UPDATE agent_goals SET owner=998 WHERE id=?", (hidden,))
        c.execute("UPDATE agent_jobs SET project_id=404 WHERE id=?", (inactive,))
        c.execute("UPDATE agent_goals SET unknown=1 WHERE id=?", (gid,))
    (row,) = task_inventory.items(owner)
    assert row["id"] == gid and row["state"] == "unavailable" and "核对" in row["reason"]
    with owner.db.transaction() as c:
        c.execute("UPDATE agent_goals SET unknown=0 WHERE id=?", (gid,))
    owner.db.set_state("features", "websearch", False)
    (blocked,) = task_inventory.items(owner)
    assert blocked["state"] == "unavailable" and not blocked["next_at"]
    assert "授权" in blocked["reason"]


async def test_tool_and_qq_share_sanitized_metadata_and_require_live_grant(owner):
    gid = goal(owner, objective="比赛 https://example.org/private 组委会 work@example.org 群号 12345678")
    tid = legacy(owner)
    with owner.db.transaction() as c:
        c.execute("UPDATE agent_jobs SET title='密码 sentinel' WHERE id=?", (tid,))
        c.execute("UPDATE agent_goals SET reason='private details' WHERE id=?", (gid,))
    req = q("核对任务")
    req.personal = await owner.memory.prepare(req)
    chat = owner.router.chat
    scope = ConversationScope(800, "private", 900)
    allowed = True
    token = CURRENT.set(req)
    try:

        def tools(target=scope, message=req.message_id):
            return get_tools(chat, target, req.user_id, message, req.text, lambda: allowed)

        assert tools(ConversationScope(800, "group", 101)) is None and tools(message=120) is None
        tool = tools()
        result = await tool.call("list_agent_tasks", {}, "one")
        assert result["ok"] and result["data"] == task_inventory.items(owner)
        assert {r["id"] for r in result["data"]} == {gid, tid}
        text = str(result) + task_inventory.render(owner)
        assert all(v not in text for v in ("example.org", "12345678", "sentinel", "details", "sources"))
        assert "比赛" in text
        assert not (await tool.call("list_agent_tasks", {"id": gid}, "two"))["ok"]
        allowed = False
        assert not (await tool.call("list_agent_tasks", {}, "three"))["ok"]
    finally:
        CURRENT.reset(token)


def test_active_slots_and_legacy_permissions(owner):
    gid = goal(owner)
    owner.goals.control(gid, 1, "approve")
    owner.goals.claim()
    tid = legacy(owner)
    owner.store.control(tid, "approve", 1)
    pid = watch(owner)
    owner.store.control(pid, "approve", 1)
    rows = {r["id"]: r for r in task_inventory.items(owner)}
    assert rows[gid]["state"] == "running" and not rows[gid]["next_at"]
    assert rows[tid]["state"] == "queued" and rows[pid]["state"] == "queued"
    owner.db.set_state("features", "websearch", False)
    rows = {r["id"]: r for r in task_inventory.items(owner)}
    assert rows[tid]["state"] == "unavailable" and not rows[tid]["next_at"]
    assert rows[pid]["state"] == "queued"


def test_mail_and_group_selectors_never_appear_in_titles(owner):
    legacy(owner, "检查群 101 的公告")
    goal(owner, objective="每天巡查 Gmail: subject:敏感筛选条件")
    summary = task_inventory.render(owner)
    assert "公告" in summary and "Gmail" in summary
    assert "群 101" not in summary and "敏感筛选条件" not in summary
