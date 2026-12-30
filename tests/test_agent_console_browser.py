"""Drive the local Agent console through its real admin login and ASGI routes only."""

import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from packages.core import ai_egress, agent_mode, personal_delivery
from packages.core.agent_metrics import Metrics, foreground_budget, measure, record_tool
from packages.core.agent_store import JobStore
from test_admin_management import ORIGIN, PASSWORD, env as env
from test_admin_workspace import directory


def _seed(env):
    directory(env)
    personal_delivery.install(env.s, env.db)
    store = JobStore(env.s, env.db)
    store.create({"kind": "research", "title": "样例研究报告", "query": "公开资料"}, epoch=0, mid="a")
    job = store.claim()
    store.checkpoint(job, "report", {"hidden": "步骤里的资料不进入任务列表"})
    store.finish(
        job,
        {
            "summary": "首屏结论",
            "body": "核验记录[1]\n" + "x" * 900 + "\n报告结束 <b>普通文字</b>",
            "sources": [
                {
                    "title": "第一份公开资料",
                    "url": "https://example.org/paper",
                    "checked": "2026-01-02 11:03",
                    "published": "2026-01-01",
                }
            ],
        },
    )
    metrics = Metrics(env.s, env.db)
    with metrics.track("agent"):
        measure("gpt", 170, first_ms=74, input_tokens=420, output_tokens=55)
    with metrics.track("direct"):
        measure("queue", 12.3)
        measure("sqlite_wait", 0.2)
        measure("sqlite_tx", 0.5)
        measure("sqlite_tx", 110.6)
        measure("tool", 23)
        measure("send", 18.5)
        req = SimpleNamespace(kind="private", bot_id=800, user_id=900, target_id=900)
        with foreground_budget() as budget:
            budget.used = 3
            record_tool(SimpleNamespace(metrics=metrics, settings=env.s), req, "discover_tools", 1, 7, "pending")

    metrics.timings.flush()


@pytest.mark.parametrize("width", [375, 1360])
def test_agent_owner_dashboard(env, width, monkeypatch):
    pw = pytest.importorskip("playwright.sync_api")
    _seed(env)
    problems, approvals = [], []
    with TestClient(env.app, base_url=ORIGIN) as client, pw.sync_playwright() as p:
        base = "/api/workspace/agent/"
        for suffix in ("overview", "reports/fake", "jobs/fake", "metrics"):
            assert client.get(base + suffix).status_code == 401
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium not installed")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 840})
        page.set_default_timeout(6500)
        page.on("pageerror", lambda exc: problems.append(str(exc)))

        def respond(route):
            req = route.request
            url = urlsplit(req.url)
            assert url.hostname == "admin.example"
            headers = {k: v for k, v in req.headers.items() if k.lower() not in {"host", "content-length"}}
            response = client.request(
                req.method, url.path + "?" + url.query, content=req.post_data_buffer or b"", headers=headers
            )
            if url.path.startswith(base) and not response.is_success:
                problems.append((url.path, response.status_code))
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        def approve(dialog):
            assert dialog.type == "confirm"
            approvals.append(dialog.message)
            dialog.accept()

        def button(title, within=page):
            return within.get_by_role("button", name=title, exact=True)

        def tab(title):
            nav = page.get_by_role("navigation", name="个人助手栏目")
            nav.get_by_role("link", name=title, exact=True).click()
            pw.expect(nav.locator('[aria-current="page"]')).to_have_text(title)

        def fits():
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth"), page.url
            assert page.evaluate(
                "Array.from(document.querySelectorAll('dialog[open]')).every(d=>d.scrollWidth<=d.clientWidth)"
            ), page.url

        page.route("**/*", respond)
        page.on("dialog", approve)
        page.goto(ORIGIN + "/#groups")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        page.locator(".group-card").first.wait_for()
        assert client.post(base + "config", json={"enabled": False}).status_code == 403
        page.evaluate("location.hash='#global/agent'")
        app = page.locator(".agent-section")
        dialog = page.locator("dialog[open]")
        pw.expect(app.locator(".agent-tile").filter(has_text="已完成").locator("strong")).to_have_text("1")
        button("暂停后台任务", app).click()
        button("启用后台任务", app).wait_for()
        pw.expect(button("新建任务", app)).to_be_disabled()
        button("启用后台任务", app).click()
        button("暂停后台任务", app).wait_for()
        fits()

        tab("任务中心")
        button("查看步骤", app).click()
        pw.expect(dialog).to_contain_text("核验并生成报告")
        pw.expect(dialog).not_to_contain_text("步骤里的资料不进入任务列表")
        button("关闭", dialog).click()
        button("新建任务", app).click()
        dialog.get_by_label("任务类型").select_option("github")
        dialog.get_by_label("任务目标").fill("跟踪测试项目")
        dialog.locator('[name="repo"]').fill("sample/public-project")
        dialog.get_by_label("检查方式").select_option("daily")
        dialog.get_by_label("北京时间").fill("12:33")
        fits()
        button("创建任务", dialog).click()
        row = app.locator("article").filter(has_text="跟踪测试项目")
        pw.expect(row).to_contain_text("待确认")
        pw.expect(row).to_contain_text("12:33")
        with closing(env.db.connect()) as c:
            assert tuple(
                c.execute("SELECT state,version FROM agent_jobs WHERE kind='github'").fetchone()
            ) == (
                "awaiting",
                1,
            )

        tab("待我确认")
        button("确认启动", row).click()
        pw.expect(app).to_contain_text("暂无待确认的个人任务")
        assert len(approvals) == 1 and "12:33" in approvals[0] and "sample/public-project" in approvals[0]
        tab("定时与监控")
        pw.expect(row).to_contain_text("已排队")
        button("暂停", row).click()
        pw.expect(row).to_contain_text("已暂停")
        button("恢复", row).click()
        pw.expect(row).to_contain_text("已排队")
        button("补充要求", row).click()
        dialog.get_by_label("北京时间").fill("13:17")
        button("保存新版本", dialog).click()
        pw.expect(row).to_contain_text("13:17")
        pw.expect(row).to_contain_text("待确认")
        fits()
        button("取消任务", row).click()
        pw.expect(row).to_contain_text("已取消")
        assert "跟踪测试项目" in approvals[-1]

        tab("研究报告")
        button("阅读全文", app).click()
        pw.expect(dialog).to_contain_text("首屏结论")
        pw.expect(dialog).to_contain_text("报告结束 <b>普通文字</b>")
        pw.expect(dialog).to_contain_text("核验 2026-01-02 11:03")
        source = dialog.get_by_role("link", name="第一份公开资料")
        pw.expect(source).to_have_attribute("href", "https://example.org/paper")
        assert {"noreferrer", "noopener"} <= set(source.get_attribute("rel").split())
        fits()
        button("关闭", dialog).click()
        button("删除", app).click()
        pw.expect(app).to_contain_text("还没有研究报告")
        assert "私人记忆" in approvals[-1]
        with closing(env.db.connect()) as c:
            for table in ("agent_reports", "agent_steps", "personal_packages"):
                assert not c.execute(f"SELECT 1 FROM {table}").fetchone()
            assert not c.execute("SELECT 1 FROM outbox WHERE status='pending'").fetchone()

        tab("模型用量")
        pw.expect(app).to_contain_text("420 / 55")
        mode = app.get_by_role("switch", name="启用 v5.3 自主模式")
        pw.expect(mode).to_have_attribute("aria-checked", "false")
        mode.click()
        pw.expect(mode).to_have_attribute("aria-checked", "true")
        assert agent_mode.autonomous(env.s, env.db)
        app.locator("summary").filter(has_text="GPT 3 / 12 次").click()
        pw.expect(app).to_contain_text("discover_tools")
        pw.expect(app).to_contain_text("待确认 · 7 ms")
        for field in ("per_run", "team_limit"):
            control = app.locator(f'input[name="{field}"]')
            pw.expect(control).to_have_value("12")
            pw.expect(control).to_have_attribute("max", "12")
            pw.expect(control).to_have_attribute("min", "1")
        fits()
        mode.click()
        pw.expect(mode).to_have_attribute("aria-checked", "false")
        assert not agent_mode.autonomous(env.s, env.db)
        button("30 天", app).click()
        pw.expect(app.locator("button.button-primary").filter(has_text="30 天")).to_be_visible()
        app.get_by_label("每日提醒阈值").fill("12")
        app.get_by_label("后台请求硬上限").fill("30")
        button("保存额度设置", app).click()
        pw.expect(page.get_by_text("额度设置已保存。", exact=True)).to_be_visible()
        assert env.db.get_state("agent_limits", "800:900") == {"warn": 12, "limit": 30}
        fits()
        tab("性能分析")
        pw.expect(app).to_contain_text("会话排队")
        pw.expect(app).to_contain_text("12.3 / 12.3 / 12.3 ms")
        chart = app.locator(".agent-timings")
        pw.expect(chart.locator("progress")).to_have_count(6)
        pw.expect(chart).to_contain_text("170 ms")
        pw.expect(chart).to_contain_text("≥100 ms 1 次")
        transaction = chart.locator(".agent-timing").filter(has_text="数据库写事务")
        pw.expect(transaction).to_contain_text("110.6 ms")
        chart.get_by_label("耗时分位").select_option("p50")
        pw.expect(transaction).to_contain_text("0.5 ms")
        chart.get_by_label("对比来源").select_option("direct")
        pw.expect(chart.locator("progress")).to_have_count(5)
        pw.expect(chart).not_to_contain_text("170 ms")
        button("30 天", app).click()
        pw.expect(chart.locator("progress")).to_have_count(6)
        fits()
        tab("通知中心")
        pw.expect(app).to_contain_text("QQ 投递与核对")
        fits()
        tab("网络健康")
        pw.expect(app).to_contain_text("GPT 分业务表现")
        button("近 7 天", app).click()
        pw.expect(app).to_contain_text("沿用原有网络")
        pw.expect(button("重启专线", app)).to_have_count(0)
        fits()

        state = ai_egress.status(env.db)
        state.update(
            mode="dedicated",
            verified=True,
            healthy=True,
            updated_at=time.time(),
            requests=10,
            successes=9,
            reused=6,
            tcp_ms=11.9,
            tls_ms=39,
            first_ms=320,
        )
        commands = []

        def control(db, action):
            commands.append(action)
            state.update(paused=action == "pause", pending="test" if action == "test" else "")
            return state

        monkeypatch.setattr(ai_egress, "status", lambda db: state)
        monkeypatch.setattr(ai_egress, "command", control)
        button("刷新状态", app).click()
        for label in ("来源已核对", "连接正常", "90.0%", "6 次", "12 ms", "39 ms", "320 ms"):
            pw.expect(app).to_contain_text(label)
        button("暂停请求", app).click()
        pw.expect(app).to_contain_text("已暂停")
        pw.expect(button("测试连接", app)).to_be_disabled()
        pw.expect(button("重启专线", app)).to_be_disabled()
        button("恢复请求", app).click()
        button("重启专线", app).click()
        assert "重启" in approvals[-1]
        button("测试连接", app).click()
        pw.expect(app).to_contain_text("正在处理")
        pw.expect(button("重启专线", app)).to_be_disabled()
        pw.expect(button("暂停请求", app)).to_be_enabled()
        assert commands == ["pause", "resume", "restart", "test"]
        if width == 375:
            state.update(pending="", updated_at=time.time() - 700)
            pw.expect(app).to_contain_text("待复检", timeout=8500)
            pw.expect(button("重启专线", app)).to_be_enabled()
            assert commands.count("test") == 1
        fits()
        tab("任务中心")
        pw.expect(app).to_contain_text("专用线路中断时不会切换出口")
        pw.expect(app.get_by_role("switch", name="备用出口")).to_have_count(0)
        assert problems == []
        browser.close()
