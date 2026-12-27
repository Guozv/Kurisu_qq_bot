"""Real admin sessions on a local ASGI server. Chromium never connects to a network."""

import asyncio
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from packages.core import personal_delivery as delivery
from packages.core.mail_queue import MailQueue, capture
from packages.core.personal_briefing import ZONE
from test_admin_management import env as env, ORIGIN, PASSWORD
from test_admin_workspace import directory


@pytest.mark.parametrize("width", [1360, 375])
def test_mail_and_digest_navigation(env, width):
    pw = pytest.importorskip("playwright.sync_api")
    delivery.install(env.s, env.db)
    directory(env)
    queue = MailQueue(env.s, env.db)
    env.db.set_state("features", "gmail", True)
    env.db.set_state("features", "ddl", True)
    with env.db.transaction() as conn:
        capture(
            conn,
            env.s,
            "unit",
            "44",
            "sender@example.org",
            "日期确认",
            time.time(),
            "新日期已确认\n" + "x" * 800 + "\n全文末尾",
        )
    due = datetime.fromtimestamp(time.time() + 86400, ZONE).strftime("%Y-%m-%d %H:%M")
    result = {"summary": "确认提交日期", "drafts": [dict(title="交实验报告", due=due)]}
    assert asyncio.run(queue.tick(AsyncMock(return_value=result))) == "ready"
    errors = []
    with TestClient(env.app, base_url=ORIGIN) as client, pw.sync_playwright() as p:
        assert client.get("/api/workspace/agent/mail").status_code == 401
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium is not installed")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 830})
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        page.set_default_timeout(6500)

        def respond(route):
            req = route.request
            url = urlsplit(req.url)
            assert url.hostname == "admin.example"
            headers = {k: v for k, v in req.headers.items() if k.lower() not in {"host", "content-length"}}
            response = client.request(
                req.method, url.path + "?" + url.query, content=req.post_data_buffer or b"", headers=headers
            )
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route("**/*", respond)
        page.goto(ORIGIN + "/#groups")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        page.locator(".group-card").first.wait_for()
        assert (
            client.post("/api/workspace/agent/digest/settings", json={"briefing": False}).status_code == 403
        )
        page.evaluate("window.location.hash='#global/mail'")
        page.get_by_role("button", name="查看全文").click()
        pw.expect(page.locator("dialog")).to_contain_text("全文末尾")
        assert page.evaluate(
            "document.querySelector('dialog').scrollWidth<=document.querySelector('dialog').clientWidth"
        )
        page.get_by_role("button", name="关闭", exact=True).click()
        page.on("dialog", lambda dialog: dialog.accept())
        page.get_by_role("button", name="创建提醒").click()
        page.get_by_text("没有待确认的邮件事项。", exact=True).wait_for()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        from packages.core.mail_reader import Queue

        service = Queue(env.s, env.db)
        page.get_by_label("关键词或 Gmail 搜索条件").fill("讲座")
        page.get_by_role("button", name="搜索邮件", exact=True).click()
        pw.expect(page.locator("dialog").last).to_contain_text("等待查询")
        job = service.claim()
        result = {
            "sender": "a@example.org",
            "subject": "公开讲座安排",
            "stamp": time.time(),
            "mid": "56",
            "thread": "56",
        }
        assert service.finish(job, {"items": [result]})
        page.get_by_role("button", name="阅读邮件").click()
        pw.expect(page.locator("dialog").last).to_contain_text("等待查询")
        assert service.finish(
            service.claim(),
            dict(
                result,
                text="只读搜索结果正文",
                truncated=False,
                url="https://mail.google.com/mail/u/0/#all/56",
                files=[dict(name="材料.pdf", size=100, part="1")],
            ),
        )
        pw.expect(page.locator("dialog").last).to_contain_text("只读搜索结果正文")
        assert page.evaluate(
            "Array.from(document.querySelectorAll('dialog')).every(d=>d.scrollWidth<=d.clientWidth)"
        )
        page.get_by_role("button", name="临时导入附件").click()
        pw.expect(page.locator("dialog").last).to_contain_text("等待查询")
        imported = service.claim()
        assert imported["kind"] == "attachment"
        assert service.finish(imported, {"id": 123, "name": "材料.pdf"})
        pw.expect(page.locator("dialog").last).to_contain_text("已临时导入")
        for _ in range(3):
            page.locator("dialog").last.get_by_role("button", name="关闭", exact=True).click()
        page.evaluate("window.location.hash='#global/briefing'")
        flag = page.get_by_role("switch", name="每日早报")
        flag.click()
        pw.expect(flag).to_have_attribute("aria-checked", "false")
        assert not env.db.get_state("personal_delivery", "800:900")["briefing"]
        evening = page.get_by_role("switch", name="发送晚报")
        evening.click()
        pw.expect(evening).to_have_attribute("aria-checked", "false")
        page.get_by_label("每日主动消息上限", exact=False).fill("2")
        page.get_by_role("button", name="保存上限").click()
        pw.expect(page.get_by_text("操作成功。").first).to_be_visible()
        pw.expect(page.get_by_label("每日主动消息上限", exact=False)).to_have_value("2")
        assert env.db.get_state("personal_delivery", "800:900")["daily_limit"] == 2
        assert not env.db.get_state("personal_delivery", "800:900")["evening"]
        pw.expect(page.get_by_text("个人动态", exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert errors == []
        browser.close()
