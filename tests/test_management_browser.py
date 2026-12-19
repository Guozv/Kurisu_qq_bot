"""Actual browser and local API verification with synthetic profiles and no QQ traffic."""

import asyncio
import io
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
import requests
import uvicorn
from PIL import Image

from apps.qqbot.router import Router
from packages.core.admin_management import process
from packages.core.config import Settings
from packages.core.db import Database
from services.admin_web.auth import password_hash
from services.admin_web.server import AdminConfig, create_app


def test_profiles_and_graphical_management_on_desktop_and_mobile(tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    origin = "https://admin.example"
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        bot_qq=800,
        owner_qq=900,
        allowed_groups="101,102",
        websearch_auto=False,
    )
    db = Database(settings.database_path)
    router = Router(settings, db, llm=SimpleNamespace(configured=False))
    router.chat.profiles.import_bundle(
        {
            "groups": {
                "101": {
                    "enabled": True,
                    "group_name": "测试群",
                    "members": [
                        {"user_id": 201, "nickname": "测试群友", "bio": "喜欢 Python", "aliases": ["小测试"]},
                        {"user_id": 202, "nickname": "另一位成员", "bio": "爱好摄影"},
                    ],
                }
            }
        }
    )
    backend = SimpleNamespace(
        db=db,
        status=AsyncMock(
            return_value={
                "ready": True,
                "status": "online",
                "reason": "online",
                "bot_qq": 800,
                "updated_at": time.time(),
                "supervisor": {"status": "online"},
                "incidents": [],
                "features": {},
            }
        ),
    )
    app = create_app(
        tmp_path,
        AdminConfig(origin, password_hash("synthetic-ui-password")),
        settings=settings,
        backend=backend,
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.03)
        assert server.started
        with playwright.sync_playwright() as p:
            if not Path(p.chromium.executable_path).exists():
                pytest.skip("Chromium is not installed")
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            context = browser.new_context(viewport={"width": 1360, "height": 960})
            errors = []

            def intercept(route):
                request = route.request
                url = urlsplit(request.url)
                if url.hostname != "admin.example":
                    route.abort()
                    return
                headers = {
                    k: v for k, v in request.headers.items() if k.lower() not in {"host", "content-length"}
                }
                headers["Host"] = "admin.example"
                with requests.Session() as session:
                    session.trust_env = False
                    response = session.request(
                        request.method,
                        f"http://127.0.0.1:{port}" + url.path + ("?" + url.query if url.query else ""),
                        headers=headers,
                        data=request.post_data_buffer,
                        timeout=15,
                    )
                route.fulfill(
                    status=response.status_code, headers=dict(response.headers), body=response.content
                )

            context.route("**/*", intercept)
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(origin + "/#profiles")
            page.locator("#password").fill("synthetic-ui-password")
            page.locator("#login-form button").click()
            page.locator("#console-profiles").wait_for(state="visible")
            page.locator(".member-button").filter(has_text="测试群友").click()
            page.locator("#profiles-detail [name=bio]").fill("喜欢 Rust，也用 Python。")
            page.get_by_role("button", name="保存人工底稿", exact=True).click()
            playwright.expect(page.locator("#profiles-message")).to_contain_text("已保存")
            assert router.chat.profiles.member(101, 201)["bio"] == "喜欢 Rust，也用 Python。"
            page.get_by_role("button", name="新增一条信息").click()
            page.locator(".fact-editor [name=topic]").fill("editor")
            page.locator(".fact-editor [name=text]").fill("喜欢使用 Vim。")
            page.get_by_role("button", name="保存信息", exact=True).click()
            playwright.expect(page.locator(".profile-bio")).to_contain_text("喜欢使用 Vim")
            page.locator("#profiles-detail [name=bio]").fill("正在网页里编辑的内容")
            router.chat.profiles.set_bio(101, 201, "另一处已经保存")
            page.get_by_role("button", name="保存人工底稿", exact=True).click()
            playwright.expect(page.locator("#profiles-error")).to_contain_text("别处更新")
            assert page.locator("#profiles-detail [name=bio]").input_value() == "正在网页里编辑的内容"
            page.on("dialog", lambda dialog: dialog.accept())
            page.locator("#profiles-refresh").click()
            page.wait_for_timeout(250)
            page.locator("[data-console-tab=functions]").click()
            page.locator("#management-actions .action-card").first.wait_for()
            assert page.locator(".feature-toggle").count() >= 20
            card = page.locator(".action-card").filter(has=page.locator("summary", has_text="添加允许群"))
            card.locator("summary").click()
            card.locator("[name=group]").fill("103")
            card.get_by_role("button", name="执行", exact=True).click()
            playwright.expect(page.locator("#management-jobs")).to_contain_text("等待处理")
            with ThreadPoolExecutor(max_workers=1) as worker:
                worker.submit(lambda: asyncio.run(process(router))).result(timeout=10)
            page.locator("#management-jobs-refresh").click()
            playwright.expect(page.locator("#management-jobs")).to_contain_text("已更新群允许名单")
            assert 103 in router.groups
            page.get_by_role("button", name="表情与工具", exact=True).click()
            upload = page.locator(".action-card").filter(has=page.locator("summary", has_text="上传表情图片"))
            upload.locator("summary").click()
            image = io.BytesIO()
            Image.new("RGB", (48, 48), "green").save(image, format="PNG")
            upload.locator("[name=image]").set_input_files(
                {"name": "test.png", "mimeType": "image/png", "buffer": image.getvalue()}
            )
            upload.locator("[name=name]").fill("测试图片")
            upload.get_by_role("button", name="执行", exact=True).click()
            page.wait_for_timeout(300)
            with ThreadPoolExecutor(max_workers=1) as worker:
                worker.submit(lambda: asyncio.run(process(router))).result(timeout=10)
            page.locator("#management-jobs-refresh").click()
            playwright.expect(page.locator("#management-jobs")).to_contain_text("表情已保存")
            page.locator("#management-refresh").click()
            page.locator(".sticker-tile img").wait_for()
            page.get_by_role("button", name="查看／编辑说明", exact=True).click()
            page.locator(".sticker-dialog [name=meaning]").fill("主人备注：用于朋友完成任务后的真心庆祝。")
            page.get_by_role("button", name="保存说明", exact=True).click()
            playwright.expect(page.locator(".sticker-summary")).to_contain_text("真心庆祝")
            page.get_by_role("button", name="查看／编辑说明", exact=True).click()
            page.locator(".sticker-dialog [name=meaning]").fill("网页里正在修改的使用含义。")
            stored = router.stickers.notes.list()["items"][0]
            router.stickers.notes.save(
                stored["id"],
                {**stored["manual"], "style": "另一处保存的克制语气"},
                False,
                stored["revision"],
                "browser-concurrent-note",
            )
            page.get_by_role("button", name="保存说明", exact=True).click()
            playwright.expect(page.locator(".sticker-edit-status")).to_contain_text("已更新")
            assert (
                page.locator(".sticker-dialog [name=meaning]").input_value() == "网页里正在修改的使用含义。"
            )
            page.get_by_role("button", name="加载最新版本，保留编辑", exact=True).click()
            playwright.expect(page.locator(".sticker-edit-status")).to_contain_text("已加载最新版本")
            page.get_by_role("button", name="保存说明", exact=True).click()
            playwright.expect(page.locator(".sticker-summary")).to_contain_text("网页里正在修改")
            updated = router.stickers.notes.detail(stored["id"])
            assert updated["manual"]["style"] == "另一处保存的克制语气" and not updated["auto_enabled"]
            page.get_by_role("button", name="补全缺失说明", exact=True).click()
            playwright.expect(page.locator(".sticker-message")).to_contain_text("已安排")
            page.set_viewport_size({"width": 390, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), page.evaluate(
                "[...document.querySelectorAll('body *')].filter(e=>e.getBoundingClientRect().right>innerWidth+1).slice(0,20).map(e=>[e.tagName,e.id,e.className,e.getBoundingClientRect().width])"
            )
            page.get_by_role("button", name="查看／编辑说明", exact=True).click()
            page.locator(".sticker-dialog").wait_for(state="visible")
            assert page.evaluate(
                "document.querySelector('.sticker-dialog').scrollWidth <= document.querySelector('.sticker-dialog').clientWidth"
            )
            artifacts = Path("/tmp/kurisu-management-browser")
            artifacts.mkdir(exist_ok=True)
            page.screenshot(path=str(artifacts / "sticker-notes-mobile.png"), full_page=True)
            page.locator(".sticker-dialog").get_by_role("button", name="关闭", exact=True).click()
            page.locator("[data-console-tab=profiles]").click()
            page.locator(".member-button").filter(has_text="测试群友").click()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            artifacts = Path("/tmp/kurisu-management-browser")
            artifacts.mkdir(exist_ok=True)
            page.screenshot(path=str(artifacts / "profiles-mobile.png"), full_page=True)
            page.set_viewport_size({"width": 1360, "height": 960})
            page.locator("[data-console-tab=functions]").click()
            page.get_by_role("button", name="聊天与模型", exact=True).click()
            page.screenshot(path=str(artifacts / "functions-desktop.png"), full_page=True)
            page.locator("#logout").click()
            page.locator("#login-view").wait_for(state="visible")
            assert not page.locator("#profiles-detail").inner_text()
            assert not errors, errors
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
