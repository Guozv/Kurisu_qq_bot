"""Exercise the real owner console against a temporary DB without a live bot."""

from contextlib import closing
from datetime import datetime, timedelta

import pytest

from packages.core.agent_metrics import ZONE
from packages.core.agent_store import JobStore
from packages.core.goal_store import Goals
from packages.core.personal_delivery import install
from test_admin_management import ORIGIN, client, env as env, login
from test_patrol_ui import console

ROOT = "/api/workspace/agent/goals"


async def test_goal_console_guard(env):
    install(env.s, env.db)
    async with client(env) as c:
        assert (await c.get(ROOT)).status_code == 401
        headers = await login(c)
        state = (await c.get(ROOT)).json()
        body = {"enabled": False, "revision": state["revision"]}
        for h in [{"Origin": ORIGIN}, {**headers, "Origin": "https://other.example"}]:
            assert (await c.post(ROOT + "/toggle", json=body, headers=h)).status_code == 403
        assert (await c.get(ROOT)).json()["enabled"] is True
        for k, v in [("enabled", 1), ("revision", False), ("owner", 777)]:
            assert (await c.post(ROOT + "/toggle", json={**body, k: v}, headers=headers)).status_code == 422
        assert (await c.post(ROOT + "/toggle", json=body, headers=headers)).status_code == 200
        assert (await c.get(ROOT)).json()["enabled"] is False
        assert (await c.post(ROOT + "/toggle", json=body, headers=headers)).status_code >= 400
        env.s.owner_qq = 777
        assert (await c.get(ROOT)).status_code == 403
        assert (await c.post(ROOT + "/toggle", json=body, headers=headers)).status_code == 403


@pytest.mark.parametrize("width", [375, 1360])
def test_goal_lifecycle(env, width):
    expect = pytest.importorskip("playwright.sync_api").expect
    title = "持续关注选课 <b>测试</b>"
    end = (datetime.now(ZONE) + timedelta(days=10)).replace(hour=21, minute=35)
    with console(env, width, "goals") as (page, app, dialog, fit, click, tab):
        click("新建目标")
        dialog.get_by_label("原始目标").fill(title)
        start = datetime.fromisoformat(dialog.locator("[name=starts]").input_value())
        stop = datetime.fromisoformat(dialog.locator("[name=ends]").input_value())
        assert stop - start == timedelta(days=30)
        assert abs((start.replace(tzinfo=ZONE) - datetime.now(ZONE)).total_seconds()) < 120
        dialog.get_by_label("个人 DDL").check()
        click("预览规则", dialog)
        expect(dialog).to_contain_text("48 小时")
        dialog.locator("[name=ends]").fill(end.strftime("%Y-%m-%dT%H:%M"))
        expect(dialog.get_by_role("button", name="保存并待确认")).to_be_hidden()
        click("预览规则", dialog)
        expect(dialog).to_contain_text(end.strftime("%Y-%m-%d %H:%M"))
        fit()
        with closing(env.db.connect()) as c:
            assert not c.execute("SELECT 1 FROM agent_goals").fetchone()
        click("保存并待确认", dialog)
        expect(app).to_contain_text(title)
        expect(app).to_contain_text(end.strftime("%Y-%m-%d %H:%M"))
        fit()
        click("确认启动")
        click("立即检查")
        expect(page.get_by_text("已安排立即检查。", exact=True)).to_be_visible()
        click("暂停")
        click("恢复")
        expect(app.get_by_role("button", name="立即检查")).to_be_visible()
        app.get_by_role("link", name="目标详情").click()
        expect(app).to_contain_text("执行过程")
        expect(app).to_contain_text("下次巡查（北京）")
        expect(app).to_contain_text("调整原因")
        expect(app.locator(".goal-stats")).to_contain_text("每 6 小时")
        service = Goals(env.s, env.db, JobStore(env.s, env.db))
        claimed = service.claim()
        now = service.clock()
        with env.db.transaction() as c:
            service.finish(c, claimed, now, [now + 86400], "核实到明天的截止事项")
        click("刷新")
        expect(app).to_contain_text("进入 48 小时窗口")
        expect(app.locator(".goal-stats")).to_contain_text("每小时")
        expect(app.locator(".goal-stats")).to_contain_text(
            datetime.fromtimestamp(now + 3600, ZONE).strftime("%Y-%m-%d %H:%M")
        )
        fit()
        click("修改目标")
        dialog.get_by_label("完成条件").fill("持续追踪至学期结束")
        click("预览规则", dialog)
        click("保存新版本", dialog)
        expect(app).to_contain_text("持续追踪至学期结束")
        click("确认启动")
        click("取消目标")
        expect(app).to_contain_text("已取消")
        fit()
        tab("长期目标")
        expect(app).to_contain_text("已取消")
        with closing(env.db.connect()) as c:
            assert not c.execute("SELECT 1 FROM outbox").fetchone()


async def test_goal_console_requires_current_reviewed_version(env):
    install(env.s, env.db)
    async with client(env) as c:
        headers = await login(c)

        async def post(path, body):
            return await c.post(ROOT + path, json=body, headers=headers)

        spec = dict(objective="定期跟进私人日程", sources=[dict(kind="ddl", target="")])
        assert (await post("/preview", {"spec": dict(spec, fast_minutes=1)})).status_code == 422
        body = {"spec": spec, "request_id": "local-test-save"}
        goal = (await post("/save", body)).json()
        assert goal["state"] == "awaiting"
        assert (await post("/save", body)).json()["id"] == goal["id"]
        assert len((await c.get(ROOT)).json()["goals"]) == 1
        previous = {"id": goal["id"], "version": goal["version"]}
        changed = await post(
            "/save", {**previous, "request_id": "local-edit-save", "spec": dict(spec, normal_minutes=180)}
        )
        assert changed.json()["version"] > previous["version"]
        for wrong in [previous, dict(previous, version=True), dict(previous, version=None)]:
            assert (await post("/control", {**wrong, "action": "approve"})).status_code == 422
        current = (await c.get(ROOT + "/" + goal["id"])).json()
        assert current["state"] == "awaiting"
        assert current["spec"]["normal_minutes"] == 180
        assert current["spec"]["sources"] == spec["sources"]
