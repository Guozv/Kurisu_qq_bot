"""Exercise the real owner console against a temporary DB without a live bot."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta

import pytest

from apps.qqbot.personal import PersonalAgent
from packages.core.agent_metrics import ZONE
from packages.core.agent_store import JobStore
from packages.core.personal_delivery import install
from services.ddl_reminder import ReminderService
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
        agent = PersonalAgent(env.router)
        now = agent.goals.clock()
        agent.goals.clock = agent.store.clock = lambda: now
        ReminderService(env.s, env.db).create(env.s.owner_qq, "选课", now + 86400, [60])
        # Playwright's sync context already owns this thread's event loop.
        with ThreadPoolExecutor(max_workers=1) as worker:
            worker.submit(asyncio.run, agent.goal_once()).result(timeout=10)
        click("刷新")
        expect(app).to_contain_text("进入 48 小时窗口")
        expect(app.locator(".goal-stats")).to_contain_text("每小时")
        expect(app.locator(".goal-stats")).to_contain_text(
            datetime.fromtimestamp(now + 3600, ZONE).strftime("%Y-%m-%d %H:%M")
        )
        fit()
        with closing(env.db.connect()) as c:
            before = tuple(c.execute("SELECT * FROM agent_goals").fetchone())
        click("模拟下一轮")
        expect(dialog).to_contain_text("计划调用的工具")
        expect(dialog).to_contain_text("可能产生的通知")
        expect(dialog).to_contain_text("下次巡查")
        fit()
        click("关闭", dialog)
        with closing(env.db.connect()) as c:
            assert tuple(c.execute("SELECT * FROM agent_goals").fetchone()) == before
            assert not c.execute("SELECT 1 FROM outbox").fetchone()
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


@pytest.mark.parametrize("width", [375, 1360])
def test_goal_events_and_drafts(env, width):
    """Two local sources disagree, owner chooses a deadline and confirms a later amendment."""
    import json
    import time

    from packages.core import goal_events, mail_queue, site_reader
    from packages.core.private_hybrid import private_scope

    expect = pytest.importorskip("playwright.sync_api").expect
    ReminderService(env.s, env.db)
    install(env.s, env.db)
    mail_queue.bind_account(env.db, env.s, "a" * 24)
    store = JobStore(env.s, env.db)
    for job in ("已选调研", "独立调研"):
        store.create(dict(kind="research", title=job, query="高校选课"), epoch=0, mid=job)
    with closing(env.db.connect()) as c:
        linked = c.execute("SELECT id FROM agent_jobs WHERE title='已选调研'").fetchone()[0]
    school = "b" * 32
    env.db.set_state(
        site_reader.NS,
        private_scope(env.s),
        {school: {"account": school, "targets": ["notice", "grade"], "status": "active"}},
    )
    due = datetime.now(ZONE).replace(hour=17, minute=30, second=0, microsecond=0) + timedelta(days=5)

    def inject(changed=False):
        with env.db.transaction() as c:
            g = dict(c.execute("SELECT * FROM agent_goals").fetchone())
            g["spec"] = json.loads(g["spec"])
            assert g["spec"]["links"] == [{"id": linked, "version": 1}]
            items = []
            for i, src in enumerate(g["spec"]["sources"]):
                kind = src["kind"]
                if kind == "ddl" or (changed and kind != "site"):
                    continue
                delta = 2 if changed else int(kind == "gmail")
                day = (due + timedelta(days=delta)).strftime("%Y年%m月%d日 %H:%M")
                items.append(
                    dict(
                        key=kind + str(delta),
                        kind=kind,
                        source=i,
                        title="选课通知",
                        text="选课截止时间" + ("延期至" if changed else "为") + day,
                        at=time.time(),
                        url="https://hubs.hust.edu.cn/notice"
                        if kind == "site"
                        else "https://mail.google.com/mail/u/0/#all/abc",
                    )
                )
            goal_events.process(c, env.s, g, items, time.time())

    with console(env, width, "goals") as (_, app, dialog, fit, click, tab):
        click("新建目标")
        dialog.get_by_label("原始目标").fill("持续关注选课")
        dialog.get_by_label("个人 DDL").check()
        click("增加来源", dialog)
        dialog.get_by_label("来源类型").select_option("site")
        dialog.get_by_label("教务账号").select_option(school)
        columns = dialog.get_by_label("授权栏目")
        assert columns.locator("option").all_text_contents() == ["选择栏目", "教务通知"]
        columns.select_option("notice")
        click("增加来源", dialog)
        dialog.get_by_label("来源类型").last.select_option("gmail")
        dialog.get_by_label("Gmail 筛选条件").fill("subject:选课")
        dialog.get_by_text("关联已有独立任务（可选）", exact=True).click()
        expect(dialog.get_by_label("独立调研")).not_to_be_checked()
        dialog.get_by_label("已选调研").check()
        click("预览规则", dialog)
        expect(dialog).to_contain_text("保存后仍需确认启动")
        fit()
        click("保存并待确认", dialog)
        expect(app).to_contain_text("subject:选课")
        expect(app).to_contain_text("已选调研")
        expect(app).not_to_contain_text("独立调研")
        tab("待我确认")
        app.get_by_role("link", name="查看执行范围").click()
        click("确认启动")
        expect(app).to_contain_text("已排队")
        inject()
        tab("事件记录")
        expect(app).to_contain_text("存在分歧")
        expect(app.get_by_role("button", name="确认新增")).to_have_count(0)
        fit()
        evidence = app.locator(".goal-evidence").filter(has_text="教务系统")
        expect(evidence.get_by_role("link", name="查看原文")).to_have_attribute(
            "href", "https://hubs.hust.edu.cn/notice"
        )
        click("采纳此时间", evidence)
        expect(app.get_by_role("heading", name="私人 DDL 草稿")).to_be_visible()
        with closing(env.db.connect()) as c:
            assert not c.execute("SELECT 1 FROM ddl_reminders").fetchone()
        tab("待我确认")
        app.get_by_role("link", name="核对事件 · 1").click()
        click("确认新增")
        expect(app).to_contain_text("DDL #")
        inject(True)
        click("刷新")
        expect(app).to_contain_text("→")
        fit()
        click("确认修改")
        expect(app.get_by_role("heading", name="私人 DDL 草稿")).to_have_count(0)
        with closing(env.db.connect()) as c:
            rows = c.execute("SELECT due_at FROM ddl_reminders").fetchall()
            assert [r[0] for r in rows] == [(due + timedelta(days=2)).timestamp()]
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


@pytest.mark.parametrize("width", [375, 1360])
def test_goal_public_tool_preview_and_edit(env, width):
    expect = pytest.importorskip("playwright.sync_api").expect
    with console(env, width, "goals") as (_, app, dialog, fit, click, _):
        click("新建目标")
        dialog.get_by_label("原始目标").fill("关注公开仓库的文件变化")
        click("增加来源", dialog)
        dialog.get_by_label("来源类型").select_option("github")
        dialog.get_by_label("公开仓库").fill("sample/project")
        dialog.get_by_label("监控事件").select_option("file")
        dialog.get_by_label("仓库内文件路径").fill("docs/changelog.md")
        dialog.get_by_label("正文关键词").fill("features")
        click("增加来源", dialog)
        dialog.get_by_label("来源类型").last.select_option("web")
        dialog.get_by_label("公开网址").fill("https://example.org/news")
        click("预览规则", dialog)
        expect(dialog).to_contain_text("docs/changelog.md")
        expect(dialog).to_contain_text("https://example.org/news")
        fit()
        click("保存并待确认", dialog)
        expect(app).to_contain_text("docs/changelog.md")
        click("修改目标")
        expect(dialog.get_by_label("监控事件")).to_have_value("file")
        expect(dialog.get_by_label("仓库内文件路径")).to_have_value("docs/changelog.md")
        expect(dialog.get_by_label("正文关键词").first).to_have_value("features")
        dialog.get_by_label("监控事件").select_option("commit")
        click("预览规则", dialog)
        expect(dialog).to_contain_text("仓库提交")
        expect(dialog).not_to_contain_text("docs/changelog.md")
        fit()


@pytest.mark.parametrize("width", [375, 1360])
def test_goal_followups_and_run_details(env, monkeypatch, width):
    """Inspect a real goal round with a synthetic notification and no transport."""
    from unittest.mock import AsyncMock

    from packages.core import site_reader
    from packages.core.private_hybrid import private_scope
    from test_goal_tools import DDL, SITE

    expect = pytest.importorskip("playwright.sync_api").expect
    agent = PersonalAgent(env.router)
    ReminderService(env.s, env.db)
    school = SITE["account"]
    env.db.set_state(
        site_reader.NS,
        private_scope(env.s),
        {school: dict(account=school, targets=["notice"], status="active")},
    )
    due = (datetime.now(ZONE) + timedelta(days=1)).strftime("%Y-%m-%d %H:%M")
    page = dict(key="sample", title="选课通知", text=f"选课截止时间为 {due}。补选时间另行通知。")
    monkeypatch.setattr(site_reader, "collect", AsyncMock(return_value=[page]))
    spec = dict(objective="持续关注本学期选课与补选", sources=[SITE, DDL])
    goal = agent.goals.create(spec, "ui-followup")
    agent.goals.control(goal["id"], 1, "approve")
    asyncio.run(agent.goal_once())
    with console(env, width, "goals") as (_, app, _, fit, click, _):
        app.get_by_role("link", name="目标详情").click()
        panel = app.locator(".goal-tasks")
        expect(panel).to_contain_text("未完成 3 / 20 项")
        expect(panel).to_contain_text("跟进补选和时间变更")
        expect(panel).to_contain_text("高频巡查中")
        expect(panel).to_contain_text(due)
        expect(app).to_contain_text("本轮剩余预算")
        expect(app.locator(".goal-budget dd")).to_have_count(4)
        panel.get_by_text("核对草稿与证据 · 1 条", exact=True).click()
        expect(panel.locator(".goal-evidence")).to_contain_text("教务系统")
        expect(panel.get_by_role("button", name="确认新增")).to_be_visible()
        fit()
        click("忽略", panel)
        expect(panel).to_contain_text("未完成 2 / 20 项")
        click("查看执行过程")
        history = app.locator(".goal-history")
        expect(history).to_contain_text("工具 2 步")
        history.get_by_text("查看执行步骤 · 2 步", exact=True).click()
        expect(history.locator("ol li")).to_have_count(2)
        fit()
        click("暂停")
        expect(panel.locator(".goal-task .status-tag").filter(has_text="已暂停")).to_have_count(2)
        with closing(env.db.connect()) as c:
            assert not c.execute("SELECT 1 FROM ddl_reminders").fetchone()
