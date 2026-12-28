"""Exercise the real owner console and run read-only patrol checks on a temporary database."""

import asyncio
import threading
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from apps.qqbot.personal import PersonalAgent
from packages.core import patrol_dialogue
from packages.core.agent_metrics import ZONE
from packages.core.personal_delivery import install
from test_admin_management import ORIGIN, PASSWORD, env as env
from test_admin_workspace import directory


@contextmanager
def console(env, width, route, answer=None):
    pw = pytest.importorskip("playwright.sync_api")
    install(env.s, env.db)
    directory(env)
    errors = []
    base = "/api/workspace/agent/"
    with TestClient(env.app, base_url=ORIGIN) as client, pw.sync_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium not installed")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 830}, timezone_id="America/New_York")
        page.set_default_timeout(6000)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("dialog", lambda d: d.accept())

        def intercept(route):
            req = route.request
            url = urlsplit(req.url)
            assert url.hostname == "admin.example"
            if answer and url.path.startswith((base + "patrol", base + "jobs/")):
                if req.method == "POST":
                    assert req.headers.get("x-csrf-token")
                return route.fulfill(json=answer(url.path.removeprefix(base), req.post_data_json))
            headers = {k: v for k, v in req.headers.items() if k not in {"host", "content-length"}}
            r = client.request(
                req.method, url.path + "?" + url.query, content=req.post_data_buffer or b"", headers=headers
            )
            if url.path.startswith(base) and r.status_code >= 400:
                errors.append((url.path, r.status_code))
            route.fulfill(status=r.status_code, headers=dict(r.headers), body=r.content)

        page.route("**/*", intercept)
        page.goto(ORIGIN + "/#groups")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        page.locator(".group-card").first.wait_for()
        page.evaluate("location.hash='#global/agent/" + route + "'")
        app, dialog = page.locator(".agent-section"), page.locator("dialog[open]")

        def fit():
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            assert page.evaluate(
                "Array.from(document.querySelectorAll('dialog[open]')).every(d=>d.scrollWidth<=d.clientWidth)"
            )

        def click(title, within=app):
            within.get_by_role("button", name=title, exact=True).click()

        def tab(title):
            page.get_by_role("navigation", name="个人助手栏目").get_by_role(
                "link", name=title, exact=True
            ).click()

        yield page, app, dialog, fit, click, tab
        assert errors == []
        browser.close()


@pytest.mark.parametrize("width", [375, 1360])
def test_patrol_console(env, width):
    pw = pytest.importorskip("playwright.sync_api")
    jobs, calls = [], []
    start = datetime.now(ZONE) + timedelta(minutes=10)
    times = [(start + timedelta(hours=i)).timestamp() for i in range(5)]
    template = {
        "title": "关注课表",
        "mode": "watch",
        "condition": "仅调课",
        "immediate": False,
        "sources": [{"kind": "site", "account": "school", "target": "timetable"}],
        "schedule": {"minutes": 30, "once": 0, "times": [], "weekdays": [], "monthdays": [], "until": 0},
    }

    def answer(path, body):
        calls.append((path, body))
        if path == "patrol":
            return {
                "jobs": jobs,
                "accounts": [
                    {
                        "id": "school",
                        "name": "测试账号",
                        "status": "active",
                        "targets": ["timetable", "grade"],
                    }
                ],
            }
        if path in {"patrol/trial", "patrol/query"}:
            return {
                "answer": "<i>仅供测试</i>",
                "sources": [
                    {"title": "课程更新", "url": "https://example.org/notice"},
                    {"title": "未知协议", "url": "javascript:alert(123)"},
                ],
            }
        if path == "patrol/preview":
            return {
                "spec": body.get("spec", template),
                "description": "变更通知",
                "times": times,
                "estimate": "上限六次",
            }
        if path == "patrol/save":
            spec = body["spec"]
            jobs[:] = [
                dict(
                    id="abc1234567",
                    version=1,
                    state="awaiting",
                    spec=spec,
                    title=spec["title"],
                    times=times,
                    description="自动任务",
                    history=[],
                    next_at=times[0],
                )
            ]
            return {"receipt": "待确认", "id": jobs[0]["id"]}
        assert path == "jobs/abc1234567"
        jobs[0]["state"] = "queued"
        jobs[0]["version"] += 1
        if body["action"] == "run_now":
            jobs[0]["history"] = [
                dict(at=times[0], status="发现变化", detail="已调整课程", delivery="已合并")
            ]
        return {"receipt": "操作完成"}

    with console(env, width, "query", answer) as (_, app, dialog, fit, click, tab):
        app.get_by_label("想了解什么？").fill("查一下选课公告")
        click("查询网页")
        pw.expect(app).to_contain_text("<i>仅供测试</i>")
        pw.expect(app).not_to_contain_text("未知协议")
        click("追问这篇")
        pw.expect(app.locator('[name="urls"]')).to_have_value("https://example.org/notice")
        click("转为巡查")
        pw.expect(dialog.locator('[name="target"]')).to_have_value("https://example.org/notice")
        dialog.get_by_label("重复方式").select_option("weekly")
        click("选择工作日", dialog)
        click("增加时刻", dialog)
        dialog.locator("input[type=time]").last.fill("17:30")
        click("增加来源", dialog)
        dialog.get_by_label("来源类型").last.select_option("health")
        end = start.replace(year=start.year + 2, month=1, day=5, hour=14, minute=20, second=0, microsecond=0)
        dialog.locator("[name=until]").fill(end.strftime("%Y-%m-%dT%H:%M"))
        fit()
        click("试运行", dialog)
        pw.expect(dialog).to_contain_text("仅供测试")
        assert not jobs
        click("预览规则", dialog)
        pw.expect(dialog).to_contain_text("上限六次")
        pw.expect(dialog.locator(".patrol-times li")).to_have_count(5)
        pw.expect(dialog.locator(".patrol-times li").first).to_have_text(start.strftime("%Y-%m-%d %H:%M"))
        fit()
        click("保存并待确认", dialog)
        app.get_by_text("待确认", exact=True).wait_for()
        spec = jobs[0]["spec"]
        assert spec["schedule"]["weekdays"] == list(range(5))
        assert spec["schedule"]["times"] == ["08:00", "17:30"]
        assert spec["schedule"]["until"] == end.timestamp()
        assert [s["kind"] for s in spec["sources"]] == ["web", "health"]
        click("确认启动")
        click("立即检查")
        pw.expect(app).to_contain_text("已调整课程")
        fit()
        tab("通知中心")
        pw.expect(app).to_contain_text("已合并")
        tab("执行记录")
        pw.expect(app).to_contain_text("发现变化")
        tab("定时任务")
        pw.expect(app.locator(".patrol-date")).to_have_count(7)
        fit()
        app.get_by_label("用一句话创建任务").fill("关注我的课表")
        click("生成规则")
        pw.expect(dialog.get_by_label("网站账号")).to_have_value("school")
        pw.expect(dialog.get_by_label("已授权栏目")).to_have_value("timetable")
        pw.expect(dialog.get_by_label("已授权栏目").locator("option")).to_have_count(3)
        dialog.get_by_label("任务类型").select_option("remind")
        dialog.get_by_label("重复方式").select_option("monthly")
        dialog.get_by_label("31 日", exact=True).check()
        click("预览规则", dialog)
        pw.expect(dialog).to_contain_text("上限六次")
        assert calls[-1][1]["spec"]["sources"] == []
        assert calls[-1][1]["spec"]["schedule"]["monthdays"] == [1, 31]


@pytest.mark.parametrize("width", [375, 1360])
def test_schedule_trial_and_lifecycle(env, width):
    """Exercise both the browser and server control path, including the qqbot request queue."""
    pw = pytest.importorskip("playwright.sync_api")
    owner = PersonalAgent(env.router)
    finished = threading.Event()

    def worker():
        async def respond():
            while not finished.is_set():
                await patrol_dialogue.console(owner)
                await asyncio.sleep(0.05)

        asyncio.run(respond())

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    try:
        with console(env, width, "patrol") as (page, app, dialog, fit, click, tab):
            text = "每天 9 点和 17 点提醒我喝水"
            app.get_by_label("用一句话创建任务").fill(text)
            click("生成规则")
            pw.expect(dialog.get_by_label("任务类型")).to_have_value("remind")
            assert dialog.locator("input[type=time]").evaluate_all("rows=>rows.map(i=>i.value)") == [
                "09:00",
                "17:00",
            ]
            click("试运行", dialog)
            pw.expect(dialog.locator(".agent-body")).to_have_text(text)
            with closing(env.db.connect()) as c:
                assert not c.execute("select 1 from agent_jobs").fetchone()
                assert not c.execute("select 1 from outbox").fetchone()
                assert not c.execute("select 1 from patrol_requests").fetchone()
            click("预览规则", dialog)
            pw.expect(dialog.locator(".patrol-times li")).to_have_count(5)
            click("保存并待确认", dialog)
            click("确认启动")
            click("暂停")
            click("恢复")
            click("修改")
            dialog.locator("[name=title]").fill("修改条件后的任务")
            click("预览规则", dialog)
            click("保存新版本", dialog)
            pw.expect(app).to_contain_text("修改条件后的任务")
            tab("今日概览")
            pw.expect(app).to_contain_text("修改条件后的任务")
            tab("待我确认")
            app.get_by_role("link", name="查看与管理").click()
            click("确认启动")
            click("立即检查")
            pw.expect(page.get_by_text("已安排立即检查。", exact=True)).to_be_visible()
            click("取消任务")
            pw.expect(app).to_contain_text("已取消")
            fit()
    finally:
        finished.set()
        thread.join(3)
