"""Run the authenticated management console entirely in-process."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from packages.core import vision_diagnostics as vision
from packages.core.chat import ConversationScope
from test_admin_management import ORIGIN, PASSWORD, env as env
from test_admin_workspace import directory
from test_vision_diagnostics import GROUP, PRIVATE, SAMPLE


@pytest.mark.parametrize("width", [375, 1360])
def test_vision_console(env, width):
    pw = pytest.importorskip("playwright.sync_api")
    directory(env)
    vision.record(env.db, GROUP, SAMPLE)
    vision.record(env.db, PRIVATE, {"mode": "current", "sent": 1, "requested": 1})
    vision.record(env.db, ConversationScope(800, "group", 102),
                  {"mode": "tool", "failed": 1, "requested": 1, "reason": "timeout"}, auto_reply=True)
    errors = []
    with TestClient(env.app, base_url=ORIGIN) as c, pw.sync_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium unavailable")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 880})
        page.set_default_timeout(5000)
        page.on("pageerror", lambda error: errors.append(str(error)))

        def respond(route):
            req = route.request
            assert req.url.startswith(ORIGIN + "/")
            headers = {k: v for k, v in req.headers.items() if k not in {"host", "content-length"}}
            res = c.request(req.method, req.url, headers=headers, content=req.post_data_buffer)
            route.fulfill(status=res.status_code, headers=dict(res.headers), body=res.content)

        page.route("**/*", respond)
        page.goto(ORIGIN + "/#global/runtime")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        page.get_by_role("link", name="图片理解", exact=True).click()
        pw.expect(page.get_by_role("heading", name="图片理解", exact=True)).to_be_visible()
        traces = page.locator(".vision-trace")
        pw.expect(traces).to_have_count(3)
        pw.expect(page.get_by_text("25.0%", exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.get_by_role("button", name="7 天", exact=True).click()
        pw.expect(page.get_by_role("button", name="7 天", exact=True)).to_have_attribute("aria-pressed", "true")
        scene, group = page.get_by_label("会话范围"), page.get_by_label("筛选群聊")
        scene.select_option("auto")
        pw.expect(traces).to_have_count(1)
        pw.expect(traces.first).to_contain_text("读取超时")
        group.select_option("101")
        pw.expect(page.get_by_text("当前范围暂无图片理解记录", exact=False)).to_be_visible()
        scene.select_option("group")
        pw.expect(traces).to_have_count(1)
        traces.locator("summary").click()
        pw.expect(traces.get_by_text("引用消息", exact=True)).to_be_visible()
        pw.expect(traces.get_by_text("命中", exact=True)).to_be_visible()
        pw.expect(traces.locator("dd").get_by_text("127 ms", exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        scene.select_option("private")
        pw.expect(group).to_be_hidden()
        pw.expect(traces.first).to_contain_text("主人私聊")
        page.get_by_role("button", name="刷新统计").click()
        pw.expect(traces).to_have_count(1)
        assert not errors
        browser.close()
