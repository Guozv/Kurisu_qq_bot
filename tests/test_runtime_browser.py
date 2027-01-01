from test_admin_management import env as env, ORIGIN, PASSWORD
from test_admin_workspace import directory
from test_interaction import request
from packages.core import chat_runtime
from packages.platform import usage
from fastapi.testclient import TestClient
from urllib.parse import urlsplit
import pytest
import time
from pathlib import Path


@pytest.mark.parametrize("width", [1360, 375])
def test_runtime_and_feedback_in_admin(env, width):
    playwright = pytest.importorskip("playwright.sync_api")
    sync_playwright, expect = playwright.sync_playwright, playwright.expect
    directory(env)
    with usage.measure(env.db, "tool", "read_private_context"):
        pass
    usage.flush(env.db)
    with env.db.transaction() as conn:
        conn.execute(
            "INSERT INTO chat_deliveries(id,scope,sender,incoming,created_at,state,body_total,receipts)"
            "VALUES('turn','800:group:101',201,'8',?,'sent',1,'[\"5555\"]')",
            (time.time() - 10,),
        )
        now = time.time()
        conn.execute(
            "INSERT INTO group_memory_candidates VALUES(800,101,?,0,'不可展示的主题','unmatched_quote',"
            "0,?,?,'[]','[]',0,1,?)", ("a" * 64, now+120, now+7200, now))
    req = request(8, "这句话没必要接", reply=5555)
    req.feedback = env.router.chat.interactions.feedback(req, "restrained")
    assert "审核" in req.feedback
    chat_runtime.event(env.db, 800, 101, "qwen_judge", "timeout", ms=4400, first_ms=210, usage=(72, 9))
    chat_runtime.event(env.db, 800, 102, "qwen_judge", "success", ms=1050, first_ms=10, usage=(55, 15))
    errors = []
    with TestClient(env.app, base_url=ORIGIN) as client, sync_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium is not installed")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 850})
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.set_default_timeout(5000)

        def respond(route):
            req = route.request
            path = urlsplit(req.url)
            assert path.hostname == "admin.example"
            headers = {k: v for k, v in req.headers.items() if k.lower() not in {"host", "content-length"}}
            response = client.request(
                req.method, path.path + "?" + path.query, content=req.post_data_buffer or b"", headers=headers
            )
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route("**/*", respond)
        page.goto(ORIGIN + "/#groups")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        page.locator(".group-card").filter(has_text="测试群 101").get_by_role(
            "link", name="管理这个群"
        ).click()
        page.get_by_role("link", name="互动与反馈", exact=True).click()
        row = page.locator("article").filter(has_text="收紧")
        row.get_by_text("批准").click()
        expect(row.get_by_text("已生效")).to_be_visible()
        assert env.router.chat.interactions.restrained(101)
        row.get_by_text("撤销").click()
        expect(row.get_by_text("已撤销")).to_be_visible()
        assert not env.router.chat.interactions.restrained(101)
        page.get_by_role("link", name="运行分析", exact=True).click()
        expect(page.get_by_text("4400 / 4400 ms").first).to_be_visible()
        expect(page.get_by_text("群记忆诊断", exact=True)).to_be_visible()
        toggle = page.get_by_role("switch", name="处理本群记忆")
        toggle.click()
        expect(toggle).to_have_attribute("aria-checked", "false")
        page.get_by_text("待修复明细", exact=False).click()
        expect(page.get_by_text("提前重试", exact=True)).to_be_disabled()
        toggle.click()
        expect(toggle).to_have_attribute("aria-checked", "true")
        page.get_by_text("待修复明细", exact=False).click()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        expect(page.get_by_text("不可展示的主题")).to_have_count(0)
        page.get_by_text("提前重试", exact=True).click()
        expect(page.get_by_text("已提前排队，等待后台处理。")).to_be_visible()
        page.get_by_text("全部授权群", exact=True).click()
        expect(page.get_by_text("1050 / 4400 ms").first).to_be_visible()
        page.get_by_text("30 天", exact=True).click()
        expect(page.get_by_text("最近 30 天", exact=False)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        switch = page.get_by_role("switch", name="接受并使用反馈")
        switch.click()
        expect(switch).to_have_attribute("aria-checked", "false")
        assert (
            chat_runtime.controls(env.db, 800, 101)["feedback"] is False
            and chat_runtime.controls(env.db, 800, 102)["feedback"] is True
        )
        page.get_by_text("接话判断 · 10 秒").click()
        field = page.get_by_label("接话判断超时秒数", exact=False)
        field.fill("4")
        field.locator("..").get_by_text("应用").click()
        expect(page.get_by_text("接话判断 · 4 秒")).to_be_visible()
        assert chat_runtime.controls(env.db, 800, 101)["judge_seconds"] == 4
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.evaluate("window.location.hash='#global/runtime'")
        feature = page.get_by_text("Agent 工具 · read_private_context", exact=True)
        expect(feature).to_be_visible()
        page.get_by_text("近 30 天", exact=True).click()
        expect(page.get_by_text("近 30 天", exact=True)).to_have_attribute("aria-pressed", "true")
        expect(feature).to_be_visible()
        field = page.get_by_label("私聊等待秒数")
        field.fill("28")
        field.locator("..").get_by_text("应用").click()
        expect(page.get_by_text("全局默认设置已更新。")).to_be_visible()
        assert chat_runtime.controls(env.db, 800)["private_delay"] == 28
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors
        browser.close()
