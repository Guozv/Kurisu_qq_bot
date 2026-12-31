"""Actual browser and local API verification with synthetic profiles and no QQ traffic."""

import asyncio
import io
import json
import re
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
from packages.core.admin_workspace import workspace
from apps.qqbot.router import Request
from packages.core.config import Settings
from packages.core.db import Database
from services.admin_web.auth import password_hash
from services.admin_web.server import AdminConfig, create_app


def test_profiles_and_graphical_management_on_desktop_and_mobile(tmp_path, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    origin = "https://admin.example"
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        bot_qq=800,
        owner_qq=900,
        allowed_groups="101,102",
        hybrid_enabled=True,
        local_llm_base_url="https://local.example/v1",
        local_llm_model="Qwen-offline",
        local_llm_api_key="synthetic-browser-only",
        websearch_auto=False,
    )
    db = Database(settings.database_path)
    router = Router(settings, db, llm=SimpleNamespace(configured=False))
    router.hybrid.flush()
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
    cache = workspace(router)
    router.group_context_archive.memory_store.upsert_memories(101, [
        {"topic": "团建安排", "category": "decision", "summary": "周末约好去郊游。", "speakers": [201, 202]},
        {"topic": "相机交流", "category": "discussion", "summary": "交流了镜头参数。", "speakers": [202]},
    ])
    with db.transaction() as conn:
        segments = [{"text": "讨论了出发时间。", "speakers": [201, 202], "start_at": time.time()-90, "end_at": time.time()-60}]
        conn.execute("INSERT INTO group_context_archives(bot,gid,segments_json,summary) VALUES(800,101,?,?)",
                     (json.dumps(segments), "大家在商量周末活动。"))
    cache.cached(
        "groups",
        [
            {"id": "101", "name": "测试群", "member_count": 2},
            {"id": "102", "name": "另一个群", "member_count": 1},
            {"id": "103", "name": "未授权的群", "member_count": 1},
        ],
    )
    cache.cached(
        "members:101",
        [
            {"id": "201", "name": "测试群友", "nickname": "测试群友", "card": "", "role": "member"},
            {"id": "202", "name": "另一位成员", "role": "member"},
        ],
    )
    model_state = {
        "connected": True,
        "plan": "plus",
        "model": "synthetic-a",
        "models": {"synthetic-a": "测试模型 A", "synthetic-b": "测试模型 B"},
    }
    router.chat.gpt_llm = SimpleNamespace(
        model="",
        login=SimpleNamespace(
            status=lambda: model_state, select=lambda value: model_state.update(model=value)
        ),
    )
    asyncio.run(
        __import__("packages.core.admin_workspace", fromlist=["refresh_directory"]).refresh_directory(
            router, "models"
        )
    )
    cache.cached(
        "events",
        [
            {
                "id": "12",
                "name": "合成测试赛事",
                "url": "https://www.hltv.org/events/12/synthetic",
                "start_at": time.time() + 86400,
            }
        ],
    )
    router.image_search.reply = AsyncMock(return_value="合成的网页查询预览")
    router.tibo.backfill_today = AsyncMock(return_value={"state": "queued", "queued": 0, "groups": 1})
    job_id = router.bili.submit(
        Request(800, 201, "group", 101, "", message_id="synthetic-browser-task"), "BV1xx411c7mD"
    )
    transport = AsyncMock(side_effect=AssertionError("Browser verification must never send real QQ messages"))
    monkeypatch.setattr("packages.core.napcat.NapCatClient.call", transport)
    from packages.core.gemini_mail import GeminiMail
    from test_gemini_mail import mail

    asyncio.run(
        GeminiMail(settings, db, None).capture(mail("browsermail", "完整通知正文" * 1000 + "末尾验证"))
    )
    executor = ThreadPoolExecutor(max_workers=1)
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
            hold_group = [False]
            delayed = []
            dialog_choice = ["accept"]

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
                if (
                    request.method == "POST"
                    and url.path == "/api/management/jobs"
                    and response.status_code == 200
                ):
                    executor.submit(lambda: asyncio.run(process(router))).result(timeout=15)
                if hold_group[0] and url.path == "/api/workspace/groups/101":
                    delayed.append((route, response))
                    return
                route.fulfill(
                    status=response.status_code, headers=dict(response.headers), body=response.content
                )

            context.route("**/*", intercept)
            page = context.new_page()
            page.set_default_timeout(10000)
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("dialog", lambda dialog: getattr(dialog, dialog_choice[0])())
            page.goto(origin + "/#groups")
            page.locator("#password").fill("synthetic-ui-password")
            page.locator("#login-form button").click()
            page.locator(".group-card").filter(has_text="测试群").get_by_role(
                "link", name="管理这个群"
            ).click()
            page.get_by_role("switch", name="允许本群主动接话").wait_for()
            page.get_by_text("近期群图读取统计", exact=True).click()
            playwright.expect(page.get_by_text("工具成功率", exact=True)).to_be_visible()
            page.get_by_role("button", name="混合模式", exact=True).click()
            learning = page.get_by_role("switch", name="动态画像学习", exact=True)
            playwright.expect(learning).to_have_attribute("aria-checked", "false")
            learning.click()
            playwright.expect(learning).to_have_attribute("aria-checked", "true")
            assert cache.group(102)["hybrid"]["mode"] == "original"
            assert "synthetic-browser-only" not in page.content()
            original = cache.group(102)["autoreply"]
            toggle = page.get_by_role("switch", name="允许本群主动接话")
            wanted = toggle.get_attribute("aria-checked") != "true"
            toggle.click()
            playwright.expect(toggle).to_have_attribute("aria-checked", str(wanted).lower())
            assert cache.group(102)["autoreply"] == original
            page.locator(".setting-row").filter(has_text="接话积极度").get_by_role(
                "button", name="低", exact=True
            ).click()
            playwright.expect(
                page.locator(".setting-row")
                .filter(has_text="接话积极度")
                .get_by_role("button", name="低", exact=True)
            ).to_have_attribute("aria-pressed", "true")
            memory_shots = Path("/tmp/kurisu-workspace-browser")
            memory_shots.mkdir(exist_ok=True)
            page.get_by_role("link", name="三层记忆", exact=True).click()
            playwright.expect(page.locator(".memory-short")).to_contain_text("大家在商量周末活动")
            playwright.expect(page.locator(".memory-long")).to_contain_text("相机交流")
            page.get_by_role("searchbox", name="搜索昵称、名片、别名或 QQ 号").fill("小测试")
            playwright.expect(page.locator(".memory-person")).to_have_count(1)
            page.locator(".memory-person").click()
            playwright.expect(page.locator(".memory-profiles")).to_contain_text("喜欢 Python")
            playwright.expect(page.locator(".memory-short")).to_contain_text("讨论了出发时间")
            playwright.expect(page.locator(".memory-short")).not_to_contain_text("大家在商量")
            playwright.expect(page.locator(".memory-long")).to_contain_text("团建安排")
            playwright.expect(page.locator(".memory-long")).not_to_contain_text("相机交流")
            page.screenshot(path=str(memory_shots / "member-memories-desktop.png"), full_page=True)
            page.get_by_label("筛选记忆类别", exact=True).select_option("meme")
            playwright.expect(page.locator(".memory-long")).to_contain_text("没有匹配的长期记忆")
            page.get_by_role("link", name="返回本群记忆", exact=True).click()
            playwright.expect(page.locator(".memory-person")).to_have_count(2)
            page.get_by_role("link", name="成员与画像", exact=True).click()
            page.locator(".entity-row").filter(has_text="测试群友").get_by_role("link", name="查看三层记忆").click()
            playwright.expect(page.locator(".memory-profiles")).to_contain_text("喜欢 Python")
            page.get_by_role("link", name="成员与画像", exact=True).click()
            page.locator(".entity-row").filter(has_text="测试群友").get_by_role(
                "link", name="查看／编辑画像"
            ).click()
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
            assert_readable(page, [".profile-bio", ".fact-label", ".fact-evidence", ".control-form textarea"])
            dialog_choice[0] = "dismiss"
            page.get_by_role("link", name="订阅与推送", exact=True).click()
            playwright.expect(page.locator("#profiles-detail [name=bio]")).to_have_value(
                "正在网页里编辑的内容"
            )
            playwright.expect(page).to_have_url(re.compile(r"#group/101/member/201$"))
            dialog_choice[0] = "accept"
            page.get_by_role("link", name="订阅与推送", exact=True).click()
            page.get_by_label("本群 Tibo 公告板块").select_option("reset")
            page.get_by_role("switch", name="向本群推送 Tibo 公告").click()
            playwright.expect(page.get_by_role("switch", name="向本群推送 Tibo 公告")).to_have_attribute(
                "aria-checked", "true"
            )
            assert cache.subscriptions(101)["tibo_section"] == "reset"
            page.get_by_role("button", name="只给本群补发今天公告").click()
            playwright.expect(page.locator("#workspace-notice")).to_contain_text("本群")
            page.get_by_role("button", name="从近期赛事选择").click()
            page.get_by_label("合成测试赛事", exact=False).check()
            page.get_by_role("button", name="关注已选赛事").click()
            playwright.expect(page.locator(".entity-row").filter(has_text="合成测试赛事")).to_be_visible()
            router.tibo.backfill_today.assert_awaited_once_with(groups=[101])
            assert cache.subscriptions(102)["cs"] == []
            page.get_by_role("link", name="本群任务", exact=True).click()
            page.get_by_role("button", name="取消任务", exact=True).click()
            playwright.expect(page.locator(".status-tag")).to_contain_text("已取消")
            assert router.bili.get(job_id)["state"] == "cancelled"
            page.get_by_role("link", name="系统设置", exact=True).click()
            page.get_by_role("link", name="模型与私聊", exact=True).click()
            page.get_by_role("button", name="全部停用", exact=True).click()
            master = page.get_by_role("switch", name="全局允许分流", exact=True)
            playwright.expect(master).to_have_attribute("aria-checked", "false")
            assert cache.group(101)["hybrid"]["mode"] == "hybrid"
            master.click()
            playwright.expect(master).to_have_attribute("aria-checked", "true")
            page.get_by_label('私聊与明确提问',exact=True).select_option('max')
            page.get_by_role('button',name='保存推理设置',exact=True).click()
            playwright.expect(page.get_by_label('私聊与明确提问',exact=True)).to_have_value('max')
            playwright.expect(page.get_by_label('主动接话',exact=True)).to_have_value('high')
            assert db.get_state('gpt_reasoning',str(settings.bot_qq))['seconds']==300

            page.locator(".entity-row").filter(has_text="测试模型 B").get_by_role(
                "button", name="使用这个模型"
            ).click()
            playwright.expect(page.locator(".entity-row").filter(has_text="测试模型 B")).to_contain_text(
                "正在使用"
            )
            assert model_state["model"] == "synthetic-b"
            page.get_by_role("link", name="个人助手", exact=True).click()
            page.get_by_role("link", name="私人提醒", exact=True).click()
            page.get_by_role("button", name="新增提醒", exact=True).click()
            page.get_by_label("提醒内容", exact=True).fill("网页创建的提醒")
            page.get_by_label("截止时间（北京时间）", exact=True).fill("2035-01-02T09:30")
            page.get_by_role("button", name="保存提醒", exact=True).click()
            playwright.expect(page.locator(".entity-row")).to_contain_text("网页创建的提醒")
            page.get_by_role("button", name="标记完成", exact=True).click()
            playwright.expect(page.locator(".status-tag")).to_contain_text("已完成")
            page.get_by_role("link", name="系统设置", exact=True).click()
            page.get_by_role("link", name="查询工具", exact=True).click()
            page.get_by_label("要查询的内容", exact=True).select_option("image_search")
            page.get_by_label("图片关键词", exact=True).fill("合成测试")
            page.get_by_role("button", name="在网页查询", exact=True).click()
            playwright.expect(page.locator(".workspace-preview")).to_contain_text("合成的网页查询预览")
            transport.assert_not_awaited()
            page.get_by_role("link", name="共享表情库", exact=True).click()
            page.get_by_role("button", name="上传新图片", exact=True).click()
            image = io.BytesIO()
            Image.new("RGB", (48, 48), "green").save(image, format="PNG")
            page.locator(".workspace-dialog [name=image]").set_input_files(
                {"name": "test.png", "mimeType": "image/png", "buffer": image.getvalue()}
            )
            page.get_by_label("图片名称", exact=True).fill("测试图片")
            page.get_by_role("button", name="保存图片", exact=True).click()
            page.locator(".sticker-tile img").wait_for()
            page.get_by_role("button", name="只看需检查", exact=True).click()
            playwright.expect(page.locator(".sticker-gallery")).to_contain_text("没有匹配的图片")
            page.get_by_role("button", name="查看全部图片", exact=True).click()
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
            with router.stickers.db.transaction() as conn:
                digest = conn.execute("SELECT digest FROM sticker_assets WHERE id=?", (stored["id"],)).fetchone()[0]
                router.stickers.notes.generated(conn, digest, {"usable": False, "image_kind": "screenshot"})
            page.get_by_role("button", name="只看需检查", exact=True).click()
            playwright.expect(page.locator(".sticker-tile")).to_contain_text("疑似屏幕截图")
            playwright.expect(page.locator(".sticker-tile")).to_contain_text("已停止自动发送")
            page.get_by_role("button", name="查看全部图片", exact=True).click()
            page.get_by_role("button", name="补全缺失说明", exact=True).click()
            playwright.expect(page.locator(".sticker-message")).to_contain_text("已安排")
            artifacts = Path("/tmp/kurisu-workspace-browser")
            artifacts.mkdir(exist_ok=True)
            page.get_by_role("link", name="个人助手", exact=True).click()
            page.get_by_role("link", name="Gemini 邮件转发", exact=True).click()
            page.get_by_role("button", name="选用此发件人", exact=True).click()
            playwright.expect(page.get_by_label("Gemini 发件邮箱（可从样例选择）", exact=True)).to_have_value(
                "alice@example.com"
            )
            page.get_by_label("Gemini 转发开关", exact=True).select_option("true")
            page.get_by_role("button", name="保存规则", exact=True).click()
            playwright.expect(page.locator("#workspace-notice")).to_contain_text("规则已保存")
            page.get_by_role("button", name="全文预览", exact=True).click()
            playwright.expect(page.locator(".workspace-dialog .preview-text")).to_contain_text("末尾验证")
            page.locator(".workspace-dialog").get_by_role("button", name="关闭", exact=True).click()
            page.get_by_role("button", name="补发到我的 QQ", exact=True).click()
            playwright.expect(page.locator("#workspace-notice")).to_contain_text("已处理补发")
            page.get_by_role("link", name="系统设置", exact=True).click()
            page.get_by_role("link", name="共享表情库", exact=True).click()
            page.set_viewport_size({"width": 390, "height": 844})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.get_by_role("button", name="查看／编辑说明", exact=True).click()
            page.locator(".sticker-dialog").wait_for(state="visible")
            assert page.evaluate(
                "document.querySelector('.sticker-dialog').scrollWidth <= document.querySelector('.sticker-dialog').clientWidth"
            )
            assert_readable(page, [".sticker-dialog", ".sticker-dialog textarea", ".sticker-dialog small"])
            page.screenshot(path=str(artifacts / "sticker-notes-mobile.png"), full_page=True)
            page.locator(".sticker-dialog").get_by_role("button", name="关闭", exact=True).click()
            page.get_by_label("全局管理项目", exact=True).select_option("activity")
            page.locator(".job-result").first.wait_for()
            for scheme in ("light", "dark"):
                page.emulate_media(color_scheme=scheme)
                assert page.evaluate("getComputedStyle(document.documentElement).colorScheme") == "dark"
                assert_readable(
                    page,
                    [".job-result", ".directory-state", ".entity-main p", ".button", ".workspace-menu a"],
                )
            page.screenshot(path=str(artifacts / "activity-mobile.png"), full_page=True)
            page.get_by_role("link", name="群管理", exact=True).click()
            page.locator(".group-card").filter(has_text="测试群").get_by_role(
                "link", name="管理这个群"
            ).click()
            page.get_by_role("switch", name="允许本群主动接话").wait_for()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.locator(".image-stats summary").click()
            page.locator(".image-metrics").wait_for()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.locator(".hybrid-stats summary").click()
            page.locator(".hybrid-metrics").wait_for()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.screenshot(path=str(artifacts / "group-mobile.png"), full_page=True)
            page.get_by_role("link", name="三层记忆", exact=True).click()
            page.locator(".memory-person").filter(has_text="测试群友").click()
            playwright.expect(page.locator(".memory-profiles")).to_contain_text("喜欢使用 Vim")
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.screenshot(path=str(artifacts / "member-memories-mobile.png"), full_page=True)
            page.get_by_role("link", name="聊天与配图", exact=True).click()
            page.get_by_role("button", name="原模式", exact=True).click()
            playwright.expect(page.get_by_role("button", name="原模式", exact=True)).to_have_attribute(
                "aria-pressed", "true"
            )
            page.set_viewport_size({"width": 1360, "height": 960})
            assert_readable(
                page, [".setting-row p", ".scope-notice", ".switch-button", ".segmented button", ".button"]
            )
            page.screenshot(path=str(artifacts / "group-desktop.png"), full_page=True)
            page.locator('.workspace-menu a[href="#group/102/settings"]').click()
            playwright.expect(page.locator("#workspace-heading h1")).to_have_text("另一个群")
            hold_group[0] = True
            page.locator('.workspace-menu a[href="#group/101/settings"]').click()
            for _ in range(40):
                if delayed:
                    break
                page.wait_for_timeout(50)
            assert delayed
            page.locator('.workspace-menu a[href="#group/102/settings"]').click()
            playwright.expect(page.locator("#workspace-heading h1")).to_have_text("另一个群")
            hold_group[0] = False
            for route, response in delayed:
                route.fulfill(
                    status=response.status_code, headers=dict(response.headers), body=response.content
                )
            page.wait_for_timeout(200)
            playwright.expect(page.locator("#workspace-heading h1")).to_have_text("另一个群")
            assert page.url.endswith("#group/102/settings")
            page.locator("#logout").click()
            page.locator("#login-view").wait_for(state="visible")
            assert not page.locator("#profiles-detail").inner_text()
            assert not page.locator("#workspace-content").inner_text()
            assert not errors, errors
            transport.assert_not_awaited()
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        executor.shutdown(wait=True)


def assert_readable(page, selectors):
    ratios = page.evaluate(
        r"""selectors => {
      const rgb = color => (color.match(/[\d.]+/g) || []).map(Number);
      const lum = color => color.slice(0, 3).map(v => { v /= 255; return v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; }).reduce((sum, n, i) => sum + n * [.2126, .7152, .0722][i], 0);
      const contrast = (a, b) => (Math.max(lum(a), lum(b)) + .05) / (Math.min(lum(a), lum(b)) + .05);
      return selectors.flatMap(selector => [...document.querySelectorAll(selector)].filter(e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden').map(e => {
        let bg, current = e;
        while (current) { const c = rgb(getComputedStyle(current).backgroundColor); if (c.length === 3 || c[3] === 1) { bg = c; break; } current = current.parentElement; }
        return {selector, text: (e.innerText || e.value || '').slice(0, 35), ratio: contrast(rgb(getComputedStyle(e).color), bg || [20, 23, 28])};
      }));
    }""",
        selectors,
    )
    assert ratios and all(r["ratio"] >= 4.5 for r in ratios), [r for r in ratios if r["ratio"] < 4.5]
