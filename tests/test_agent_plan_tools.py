"""Task composition through the real owner registry, no network or QQ calls."""

from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_agent_actions import app as app, call, approve

from packages.core import agent_actions, patrol_schedule, task_inventory


def reminder(name="晨读", hour="07:00"):
    return dict(patrol=dict(title=name, mode="remind", schedule=dict(times=[hour])))


def goal():
    return dict(
        goal=dict(objective="追踪编译器进度", sources=[dict(kind="web", target="https://example.org/news")])
    )


async def test_compare_and_reconcile_arbitrary_batch(app):
    plans = [reminder(), goal(), reminder("拉伸", "19:30")]

    async def compare(mid):
        result = await call(app, q("检查计划是否已有", mid), "compare_tasks", plans=plans)
        return [d["status"] for d in result["data"]]

    assert await compare(1) == ["missing"] * 3
    assert not task_inventory.items(app)
    for mid in (2, 3):
        result = await call(app, q("把这三项补上", mid), "reconcile_tasks", plans=plans, add_missing=True)
        assert result["pending"] and "未启动" in result["receipt"]
        assert len(task_inventory.items(app)) == 3
        assert all(row["state"] == "awaiting" for row in task_inventory.items(app))
    assert not app.goals.claim() and not app.store.claim()
    assert await compare(4) == ["existing"] * 3
    plans[0] = reminder(hour="06:30")
    assert await compare(5) == ["conflict", "existing", "existing"]
    answer = await call(app, q("补上任务", 6), "reconcile_tasks", plans=plans, add_missing=True)
    assert "同名" in answer["receipt"] and len(task_inventory.items(app)) == 3


async def test_all_plans_validated_before_creating_any_drafts(app):
    for mid, plans in enumerate(
        (
            [reminder(), reminder(hour="21:00")],
            [
                reminder(),
                dict(patrol=dict(title="单次", mode="remind", schedule=dict(once="2030-01-01 10:00"))),
            ],
            [reminder(), dict(goal=dict(objective="遗漏来源"))],
        ),
        1,
    ):
        result = await call(app, q("补建", mid), "reconcile_tasks", plans=plans, add_missing=True)
        assert not result["ok"] and not task_inventory.items(app)
    req = q("把这些补上", 10)
    req.reply_message_id = 132
    assert not (
        await call(app, req, "reconcile_tasks", plans=[reminder()], topics=["previous"], add_missing=True)
    )["ok"]
    assert not task_inventory.items(app)


async def test_revision_needs_two_distinct_confirmations_and_fences_stale_version(app):
    await call(app, q("每天提醒我晨读", 1), "create_patrol", **reminder()["patrol"])
    (row,) = task_inventory.items(app)
    identifier = row["id"]
    await agent_actions.confirm(app, q(f"确认任务 {identifier} 1", 2))
    old = app.store.get(identifier)
    drafts = [
        await call(
            app,
            q("改到八点", mid),
            "revise_agent_task",
            id=identifier,
            version=old["version"],
            plan=reminder(hour="08:00"),
        )
        for mid in (3, 4)
    ]
    assert app.store.get(identifier) == old
    result = await agent_actions.confirm(app, approve(drafts[0], 5))
    assert "08:00" in result and "确认任务" in result
    assert app.store.get(identifier)["state"] == "awaiting"
    assert "变化" in await agent_actions.confirm(app, approve(drafts[1], 6))
    assert "已排队" in await agent_actions.confirm(app, q(f"确认任务 {identifier} 3", 7))


async def test_revise_goal_preserves_identity_and_waits(app):
    await call(app, q("追踪编译器进度", 1), "create_goal", **goal()["goal"])
    (row,) = task_inventory.items(app)
    changed = goal()
    changed["goal"]["normal_minutes"] = 120
    preview = await call(
        app, q("改为每两小时", 2), "revise_agent_task", id=row["id"], version=1, plan=changed
    )
    answer = await agent_actions.confirm(app, approve(preview, 3))
    assert "确认目标" in answer and "120" in answer
    (new,) = task_inventory.items(app)
    assert new["id"] == row["id"] and new["version"] == 2 and new["state"] == "awaiting"


async def test_repeated_reconciliation_recovers_versioned_approval_without_duplication(app):
    plans = [reminder(), goal()]
    await call(app, q("补上任务", 11), "reconcile_tasks", plans=plans, add_missing=True)
    inventory = task_inventory.items(app)

    end = next(row["ends"] for row in inventory if row["kind"] == "goal")
    now = app.goals.clock()
    app.goals.clock = lambda: now + 3600
    result = await call(app, q("再核对一下，缺的补上", 12), "reconcile_tasks", plans=plans, add_missing=True)
    assert result["pending"] and patrol_schedule.stamp(end) in result["receipt"]
    for row in inventory:
        verb = "确认目标" if row["kind"] == "goal" else "确认任务"
        assert f"{verb} {row['id']} {row['version']}" in result["receipt"]
    assert len(task_inventory.items(app)) == 2 and not app.goals.claim() and not app.store.claim()


async def test_expired_approval_is_a_conflict_without_blocking_other_plans(app):
    plans = [reminder()]
    await call(app, q("加上晨读", 31), "reconcile_tasks", plans=plans, add_missing=True)
    now = app.store.clock()
    app.store.clock = lambda: now + 86401
    result = await call(
        app, q("再补上这两项", 32), "reconcile_tasks", plans=plans + [reminder("跑步")], add_missing=True
    )
    assert result["ok"] and "不可用" in result["receipt"]
    assert result["receipt"].count("确认任务") == 1
    assert len(task_inventory.items(app)) == 2
