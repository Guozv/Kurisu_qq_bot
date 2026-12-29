"""Account controls via the real HTTP stack. Never launch the installed protocol or external providers."""

from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from packages.core.personal_delivery import install
from test_admin_management import env as env, ORIGIN, PASSWORD
from test_admin_workspace import directory


@pytest.mark.parametrize("width", [375, 1360])
def test_accounts_and_device_layout(env, width):
    pw = pytest.importorskip("playwright.sync_api")
    install(env.s, env.db)
    directory(env)
    errors = []
    with TestClient(env.app, base_url=ORIGIN) as c, pw.sync_playwright() as runtime:
        if not Path(runtime.chromium.executable_path).is_file():
            pytest.skip("Chromium unavailable")
        browser = runtime.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 812})
        page.set_default_timeout(5000)
        page.on("pageerror", lambda e: errors.append(str(e)))

        def handle(route):
            r = route.request
            assert r.url.startswith(ORIGIN + "/")
            c.cookies.clear()
            res = c.request(
                r.method,
                r.url,
                headers={k: v for k, v in r.all_headers().items() if k.lower() not in ("host", "content-length")},
                content=r.post_data_buffer,
            )
            out=dict(res.headers)
            if res.headers.get_list("set-cookie"):
                out["set-cookie"]="\n".join(res.headers.get_list("set-cookie"))
            route.fulfill(status=res.status_code, headers=out, body=res.content)

        page.route("**/*", handle)
        page.goto(ORIGIN + "/#global/connections")
        page.locator("#password").fill(PASSWORD)
        page.locator("#remember").check()
        page.locator("#login-button").click()
        target = page.locator("#workspace-content")
        pw.expect(target.get_by_role("button", name="在本机登录", exact=True)).to_have_count(3)
        pw.expect(target).to_contain_text("华科 HUB")
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.wait_for_load_state("networkidle")
        assert {z["name"] for z in page.context.cookies()} >= {"__Host-kurisu_admin","__Host-kurisu_device"}
        env.app.state.sessions.entries.clear()
        page.reload()
        pw.expect(target).to_contain_text("本机登录助手")
        env.app.state.sessions.entries.clear()
        assert page.evaluate("async()=> (await request('/api/status')).ok")
        page.evaluate("location.hash='#global/devices'")
        pw.expect(target).to_contain_text("当前设备已记住登录")
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.on("dialog", lambda d: d.accept())
        target.get_by_role("button", name="退出本机", exact=True).click()
        pw.expect(page.locator("#login-view")).to_be_visible()
        assert not errors
        browser.close()
