"""Exercise the built console through a real FastAPI session, never a live account."""

from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from services.admin_web.console import ConsolePolicy, DIST, MODULES
from services.admin_web.server import AdminConfig, create_app
from test_admin_management import env as env, HASH, ORIGIN, PASSWORD
from test_agent_console_browser import _seed


def console_app(env, *, write=False, default=False):
    modules = MODULES if write is True else frozenset(write or ())
    return create_app(
        env.s.data_dir,
        AdminConfig(ORIGIN, HASH),
        settings=env.s,
        backend=env.app.state.backend,
        console_policy=ConsolePolicy(modules, default),
    )


@contextmanager
def console_page(env, width=1360, write=False, *, default=False, height=844, sign_in=True, app=None):
    if not (DIST / "index.html").is_file():
        pytest.skip("Build frontend first (npm ci && npm run build)")
    pw = pytest.importorskip("playwright.sync_api")
    errors = []
    app = app or console_app(env, write=write, default=default)
    with TestClient(app, base_url=ORIGIN) as client, pw.sync_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium unavailable")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": height}, timezone_id="Asia/Shanghai")
        page.set_default_timeout(5500)
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on(
            "console",
            lambda msg: errors.append(msg.text[:220]) if "Content Security Policy" in msg.text else None,
        )

        def route(r):
            req = r.request
            if not req.url.startswith(ORIGIN + "/"):
                errors.append("Unexpected external resource")
                return r.abort()
            headers = {k: v for k, v in req.headers.items() if k not in {"host", "content-length"}}
            url = urlsplit(req.url)
            # Use browser cookie state even after a tab logs out or switches accounts.
            client.cookies.clear()
            res = client.request(
                req.method,
                url.path + ("?" + url.query if url.query else ""),
                headers=headers,
                content=req.post_data_buffer,
                follow_redirects=False,
            )
            r.fulfill(status=res.status_code, headers=dict(res.headers), body=res.content)

        page.route("**/*", route)
        try:
            page.goto(ORIGIN + ("/" if default else "/console/"))
            if sign_in:
                page.locator("#password").fill(PASSWORD)
                page.locator("#login-form button[type=submit]").click()
                page.locator('[aria-label="主导航"]:visible,[aria-label="移动导航"]:visible').first.wait_for()
            yield page
            assert not errors, errors[:3]
        finally:
            browser.close()


@pytest.mark.parametrize("width", [375, 390, 768, 1360, 1920])
def test_console_shell(env, width):
    pw = pytest.importorskip("playwright.sync_api")
    _seed(env)
    with console_page(env, width) as p:
        content = p.locator("main")
        pw.expect(content.get_by_role("heading", name="最近任务")).to_be_visible()
        pw.expect(content.get_by_role("link", name="群聊设置")).to_be_in_viewport()
        assert p.locator('nav:visible a[aria-current="page"]').count() == 1
        assert not p.evaluate(
            r"performance.getEntriesByType('resource').some(x => /assets\/(relay-|groups-|accounts-)/.test(x.name))"
        )
        assert p.get_by_text("只读预览", exact=True).is_visible()

        def fits():
            assert p.evaluate("document.documentElement.scrollWidth<=innerWidth"), p.url

        fits()
        p.keyboard.press("Control+k")
        search = p.get_by_role("dialog", name="全局搜索").get_by_role("textbox")
        search.fill("样例研究")
        p.get_by_role("option", name="样例研究报告", exact=False).wait_for()
        search.fill("三层记忆")
        p.get_by_role("option", name="三层记忆", exact=False).first.click()
        pick = p.get_by_role("dialog", name="选择群聊").get_by_role("textbox")
        pick.fill("101")
        pick.press("Enter")
        pw.expect(p).to_have_url(ORIGIN + "/console/#/groups/101/memories")
        content.get_by_role("heading", name="群管理", exact=True).wait_for()
        fits()
        p.evaluate("location.hash='#/groups/101/chat'")
        pw.expect(p.get_by_role("switch", name="允许主动接话")).to_be_in_viewport()
        pw.expect(p.get_by_role("switch", name="允许主动接话")).to_be_disabled()
        if width >= 1360:
            pw.expect(p.get_by_role("switch", name="允许自动配图")).to_be_in_viewport()
            pw.expect(p.locator('[aria-label="接话积极度"]')).to_be_in_viewport()
            p.get_by_role("button", name="收起侧栏").click()
            pw.expect(p.get_by_role("button", name="展开侧栏")).to_be_visible()
            p.get_by_role("button", name="展开侧栏").click()
        fits()
        p.locator("nav:visible").get_by_role("link", name="工作台", exact=True).first.click()
        content.get_by_role("heading", name="常用操作").wait_for()
        content.get_by_role("button", name="编辑", exact=True).click()
        d = p.get_by_role("dialog", name="编辑常用操作")
        d.get_by_role("button", name="全部任务", exact=True).click()
        d.get_by_role("button", name="素材库", exact=True).click()
        d.get_by_role("button", name="保存", exact=False).click()
        p.reload()
        content.get_by_role("link", name="素材库", exact=True).wait_for()
        fits()
        if width <= 900:
            p.get_by_role("button", name="更多", exact=True).click()
        else:
            p.get_by_role("button", name="管理员菜单").click()
        p.get_by_role("button", name="退出登录").click()
        p.locator("#login-form").wait_for()
        assert "样例研究报告" not in p.content() and "测试群" not in p.content()
        assert "测试群" not in p.evaluate("JSON.stringify(localStorage)")


def test_console_login_restores_old_route_and_classic_remains_available(env):
    _seed(env)
    with console_page(env, write=True, default=True, sign_in=False) as p:
        p.goto(ORIGIN + "/#global/agent/sites")
        p.locator("#password").fill(PASSWORD)
        p.locator("#login-form button[type=submit]").click()
        p.wait_for_url(ORIGIN + "/#/accounts/sites")
        assert p.url.endswith("/#/accounts/sites")
        p.goto(ORIGIN + "/classic/#group/101/settings")
        p.get_by_role("switch", name="允许本群主动接话").wait_for()
        assert p.get_by_text("测试群 101", exact=True).first.is_visible()
        assert not p.locator("#root").count()
        p.goto(ORIGIN + "/console/#/system/features")
        p.get_by_role("switch", name="链接自动概括", exact=True).wait_for()
