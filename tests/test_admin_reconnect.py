"""A lost HTTP response must not lead to two independent QQ delivery jobs."""
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from packages.core.admin_management import process
from test_admin_management import ORIGIN, PASSWORD, env
from test_workspace_shell import seed


@pytest.mark.parametrize("drop", ["submit", "poll"])
def test_restore_committed_job_after_reload(env, drop):
    pw = pytest.importorskip("playwright.sync_api")
    seed(env)
    send = env.router.tibo.backfill_today = AsyncMock(return_value={"state": "queued", "queued": 1, "groups": 1})
    submitted = []
    online = False
    with TestClient(env.app, base_url=ORIGIN) as c, pw.sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 375, "height": 812})
        page.set_default_timeout(12000)

        def respond(route):
            req = route.request
            assert req.url.startswith(ORIGIN + "/")
            job = req.url.startswith(ORIGIN + "/api/management/jobs")
            if job and req.method == "GET" and not online:
                route.abort()
                return
            headers = {k: v for k, v in req.headers.items() if k not in {"host", "content-length"}}
            response = c.request(req.method, req.url, headers=headers, content=req.post_data_buffer)
            if job and req.method == "POST":
                assert response.status_code == 200
                submitted.append(req.post_data_json["id"])
                if drop == "submit" and not online:
                    route.abort()
                    return
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route("**/*", respond)
        page.on("dialog", lambda dialog: dialog.accept())
        page.goto(ORIGIN)
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        page.locator(".home-metrics").wait_for()
        action = """async () => {
          try { return (await KurisuUI.job('ui.group.backfill',{group:'101'},
                                          {confirm:'确认补发？',refresh:false})).state; }
          catch(e) {return 'lost';}
        }"""
        assert page.evaluate(action) == "lost"
        assert len(submitted) == 1
        assert "ui.group.backfill" not in page.evaluate("JSON.stringify(sessionStorage)")
        page.locator("#workspace-pending").wait_for()
        # Run on a separate thread outside Playwright's synchronous event loop.
        c.portal.call(process, env.router)
        online = True
        page.reload()
        page.locator("#workspace-pending").wait_for()
        assert page.evaluate(action) == "done"
        assert submitted == [env.store.recent()[0]["id"]] and len(env.store.recent()) == 1
        send.assert_awaited_once_with(groups=[101])
        assert not page.locator("#workspace-pending").is_visible()
        browser.close()
