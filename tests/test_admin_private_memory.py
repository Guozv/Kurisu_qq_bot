"""Exercise logged-in FastAPI and actual desktop/mobile management controls."""

from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from test_admin_management import ORIGIN, PASSWORD, client, login, env as env
from test_admin_workspace import directory

from packages.core.private_memory import PrivateMemory

API = "/api/workspace/agent/memory"


async def test_private_management_auth_ownership_and_optimistic_approval(env):
    memory = PrivateMemory(env.s, env.db)
    item = memory.record("create", text="仅主人可见的偏好")
    alt = PrivateMemory(env.s.model_copy(update={"owner_qq": 901}), env.db)
    other = alt.record("create", text="另一个账号私密")
    async with client(env) as c:
        assert (await c.get(API)).status_code == 401
        headers = await login(c)
        assert (await c.get(API)).headers["cache-control"] == "no-store"
        assert "另一个账号" not in (await c.get(API)).text
        assert "仅主人可见" not in (await c.get("/api/workspace/groups/101/memories")).text
        assert (await c.get(API + f"/{other}/history")).status_code == 404
        body = {"action": "forget", "item": other, "version": 1}
        assert (await c.post(API + "/records", json=body, headers=headers)).status_code == 404
        assert len(alt.view()["items"]) == 1
        cfg = memory.view()["settings"]
        edit = {"action": "edit", "item": item, "version": 1, "text": "最新的偏好"}
        assert (await c.post(API + "/records", json=edit)).status_code == 403
        assert (await c.post(API + "/records", json=edit, headers=headers)).status_code == 200
        assert (await c.post(API + "/records", json=edit, headers=headers)).status_code == 409
        history = (await c.get(API + f"/{item}/history")).json()["items"]
        assert history[0]["text"] == "仅主人可见的偏好"
        stale = {"action": "clear", "confirmed": True, "version": cfg["epoch"]}
        assert (await c.post(API + "/records", json=stale, headers=headers)).status_code == 409
        current = memory.view()["settings"]
        policy = {"changes": {"private_qwen": True}, "revision": current["revision"]}
        assert (await c.post(API + "/policy", json=policy, headers=headers)).status_code == 200
        assert (await c.post(API + "/policy", json=policy, headers=headers)).status_code == 409
        assert not alt.view()["settings"]["private_qwen"]
        assert (
            await c.post(API + "/records", json={**edit, "version": 2, "text": "密码 54321"}, headers=headers)
        ).status_code == 400


@pytest.mark.parametrize("width", [1360, 375])
def test_private_memory_browser(env, width):
    browser_api = pytest.importorskip("playwright.sync_api")
    expect = browser_api.expect
    directory(env)
    memory = PrivateMemory(env.s, env.db)
    errors = []
    with TestClient(env.app, base_url=ORIGIN) as local, browser_api.sync_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium is not installed")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 840})
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("dialog", lambda d: d.accept())
        page.set_default_timeout(5000)

        def respond(route):
            req = route.request
            path = urlsplit(req.url)
            assert path.hostname == "admin.example"
            headers = {k: v for k, v in req.headers.items() if k.lower() not in {"host", "content-length"}}
            res = local.request(
                req.method, path.path + "?" + path.query, content=req.post_data_buffer or b"", headers=headers
            )
            route.fulfill(status=res.status_code, headers=dict(res.headers), body=res.content)

        page.route("**/*", respond)
        page.goto(ORIGIN + "/#global/private-memory")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()

        def btn(title):
            return page.get_by_role("button", name=title, exact=True)

        expect(btn("新建项目")).to_be_visible()
        btn("新建项目").click()
        page.get_by_label("项目名称", exact=True).fill("工作站")
        page.get_by_label("匹配关键词", exact=False).fill("服务器，GPU")
        btn("确认创建").click()
        expect(page.locator("article").filter(has_text="工作站")).to_be_visible()
        btn("新增记忆").click()
        page.get_by_label("记忆内容").fill("我的工作站有高性能显卡")
        page.get_by_label("记忆归属").select_option(label="工作站")
        btn("确认保存").click()
        record = page.locator("article").filter(has_text="我的工作站")
        expect(record).to_be_visible()
        assert memory.view()["items"][0]["project"] == memory.view()["projects"][0]["id"]
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        record.get_by_text("更正", exact=True).click()
        page.get_by_label("记忆内容").fill("我更新了工作站的显卡")
        btn("确认保存").click()
        changed = page.locator("article").filter(has_text="我更新了工作站")
        expect(changed).to_be_visible()
        changed.get_by_text("历史", exact=True).click()
        expect(page.locator("dialog")).to_contain_text("高性能显卡")
        page.locator("dialog").get_by_text("关闭", exact=True).click()
        changed.get_by_text("忘记", exact=True).click()
        expect(changed).to_have_count(0)
        switch = page.get_by_role("switch", name="私人任务使用 Qwen")
        switch.click()
        expect(switch).to_have_attribute("aria-checked", "true")
        assert memory.view()["settings"]["private_qwen"]
        assert not errors
        browser.close()
