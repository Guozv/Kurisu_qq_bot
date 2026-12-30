"""Operator home, shortcut search and deep links using only disposable local services."""

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from packages.core.agent_store import JobStore
from packages.core.personal_delivery import install
from packages.core.private_hybrid import private_scope
from test_admin_management import env as env, client, login, ORIGIN, PASSWORD
from test_admin_workspace import directory

BASE = "/api/workspace/"


def seed(e):
    directory(e)
    install(e.s, e.db)
    jobs = JobStore(e.s, e.db)
    jobs.create({"kind": "research", "title": "专题报告", "query": "sensitive-input"}, epoch=0, mid="demo")
    e.db.set_state("site_reader_accounts", private_scope(e.s), {"mock-private": {"status": "expired"}})
    e.db.set_state("ai_egress", "policy", {"verified": True})
    e.db.set_state("ai_egress", "health", {"ok": True, "at": time.time()})


async def test_home_and_search_owner_scope(env):
    seed(env)
    async with client(env) as c:
        assert (await c.get(BASE + "home")).status_code == 401
        hdr = await login(c)
        info = await c.get(BASE + "home")
        data = info.json()
        assert data["owner"] and data["expired"] == 1 and data["network"] == "healthy"
        assert "sensitive-input" not in info.text and "mock-private" not in info.text
        endpoint = BASE + "find-tasks"
        assert (await c.post(endpoint, json={"query": "专题"})).status_code == 403
        assert (await c.post(endpoint, json={"query": ""}, headers=hdr)).status_code == 422
        for q in ("专题", "#" + data["jobs"][0]["id"]):
            rows = (await c.post(endpoint, json={"query": q}, headers=hdr)).json()["items"]
            assert rows == data["jobs"]
        env.db.set_state("personal_delivery", "active", {"bot": 800, "owner": 901})
        assert not (await c.get(BASE + "home")).json()["jobs"]
        assert not (await c.post(endpoint, json={"query": "专题"}, headers=hdr)).json()["items"]


@pytest.mark.parametrize("width", [375, 390, 768, 1360, 1920])
def test_operator_shell(env, width):
    pw = pytest.importorskip("playwright.sync_api")
    seed(env)
    with env.db.transaction() as conn:
        conn.execute("INSERT OR IGNORE INTO cs_subscriptions VALUES(101,'team',17,?)", (time.time(),))
    errors = []
    with TestClient(env.app, base_url=ORIGIN) as c, pw.sync_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium unavailable")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 812})
        page.set_default_timeout(6000)
        page.on("pageerror", lambda error: errors.append(str(error)))

        def respond(r):
            req = r.request
            assert req.url.startswith(ORIGIN + "/")
            headers = {k: v for k, v in req.headers.items() if k not in {"host", "content-length"}}
            res = c.request(req.method, req.url, headers=headers, content=req.post_data_buffer)
            r.fulfill(status=res.status_code, headers=dict(res.headers), body=res.content)

        page.route("**/*", respond)
        page.goto(ORIGIN)
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()

        def fit(current, needle):
            pw.expect(page.locator(".console-tabs [aria-current]")).to_have_count(1)
            pw.expect(page.locator(".console-tabs [aria-current]")).to_have_text(current)
            pw.expect(needle).to_be_in_viewport()
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")

        page.locator(".home-metrics").wait_for()
        initial = page.evaluate("[...document.scripts].map(s=>new URL(s.src).pathname)")
        assert len(initial) <= 6 and "/static/sections.js" in initial
        assert "/static/workspace-agent.js" not in initial
        assert "/static/workspace-groups.js" not in initial
        fit("首页", page.get_by_role("link", name="群聊设置"))
        page.keyboard.press("Control+k")
        search = page.locator(".jump-dialog input")
        search.fill("专题")
        page.locator(".jump-result").filter(has_text="专题报告").wait_for()
        search.fill("102")
        page.locator(".jump-result").filter(has_text="测试群 102").click()
        switch = page.get_by_role("switch", name="允许本群主动接话")
        switch.wait_for()
        fit("群管理", switch)
        assert page.locator('script[src^="/static/workspace-groups.js"]').count() == 1
        assert page.locator('script[src^="/static/quiz.js"]').count() == 0
        assert page.url.endswith("#group/102/settings")
        page.get_by_role("button", name="切换群", exact=True).click()
        search.fill("101")
        search.press("Enter")
        pw.expect(page.locator("#workspace-heading h1")).to_have_text("测试群 101")
        assert page.locator('script[src^="/static/workspace-groups.js"]').count() == 1
        page.locator('[data-workspace-nav="groups"]').click()
        page.get_by_role("searchbox", name="搜索群名或群号").fill("102")
        pw.expect(page.locator(".group-card:visible")).to_have_count(1)
        pw.expect(page.locator(".group-card:visible")).to_contain_text("测试群 102")
        # No previous visit to a global tab should be needed for the schedule button.
        assert not page.evaluate("!!window.KurisuGlobalWorkspace")
        page.evaluate("location.hash='#group/101/subscriptions'")
        view = page.get_by_role("button", name="查看本群赛程")
        pw.expect(view).to_be_enabled()
        page.evaluate("KurisuGlobalWorkspace.queryResult = args => {window.previewArgs = args}")
        view.click()
        assert page.evaluate("window.previewArgs") == {"group": "101", "kind": "hltv_schedule"}
        page.evaluate("location.hash='#overview'")
        page.locator("#console-overview").wait_for()
        fit("系统设置", page.locator("#connection-status"))
        page.locator("#logout").click()
        page.locator("#login-view").wait_for()
        assert "测试群" not in page.content() and "专题报告" not in page.content()
        assert not errors
        browser.close()
