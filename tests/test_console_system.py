"""Exercise the built system pages with synthetic SQLite state, no live services."""

import asyncio
import io
import json
import socket
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from packages.core import personal_delivery
from packages.core.admin_management import process
from packages.core.napcat import NapCatClient
from test_admin_management import ORIGIN, PASSWORD
from test_admin_management import env as env
from test_admin_workspace import directory
from test_console_ui import console_app, console_page

POSTERS = "/console/api/workspace/top20-posters"
JOBS = "/console/api/management/jobs"


def png(size, color):
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, "PNG")
    return output.getvalue()


@pytest.fixture
def system(env, tmp_path, monkeypatch):
    assert env.s.data_dir.resolve() == tmp_path.resolve()
    monkeypatch.setattr(env.s, "chatgpt_search_dir", tmp_path)

    def offline(*args, **kwargs):
        if args and getattr(args[0], "family", None) == socket.AF_UNIX:
            raise FileNotFoundError("No local agent service")
        raise AssertionError("Unexpected network request")

    monkeypatch.setattr(socket, "create_connection", offline)
    monkeypatch.setattr(socket.socket, "connect", offline)
    transport = AsyncMock(side_effect=AssertionError("Unexpected QQ action"))
    monkeypatch.setattr(NapCatClient, "call", transport)
    personal_delivery.install(env.s, env.db)
    env.workspace = directory(env)
    env.workspace.cached(
        "models",
        {
            "connected": True,
            "selected": "local-test",
            "models": [{"id": "local-test", "name": "离线目录模型"}],
        },
    )
    env.db.set_state("features", "cs", True)
    env.db.set_state("features", "bili", True)
    env.db.set_state("features", "imagesearch", True)
    env.db.set_state(
        "hybrid", "800:runtime", {"available": True, "configured": True, "model": "本地分流样例"}
    )
    env.db.set_state(
        "aidaily",
        "800:900",
        {"day": "2026-10-20", "brief": "离线日报摘要", "forward": {"nodes": [{"text": "离线详细条目"}]}},
    )
    yield env
    transport.assert_not_awaited()
    with closing(env.db.connect()) as db:
        assert db.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM top20_sends").fetchone()[0] == 0


def seed_poster(e):
    e.router.cs.top20.subscribe(101)
    info = dict(year=2026, rank=20, player="Offline", layout="left65", alias="测试", comment="离线短评")
    with e.db.transaction() as db:
        db.execute("INSERT INTO cs_top20_entries VALUES(2026,20,1,'Offline','','',0,'',0)")
        db.execute(
            "INSERT INTO top20_cards(year,rank,state,version,original,art,fan,info) VALUES(2026,20,'preview',4,?,?,?,?)",
            (png((1200, 1350), "navy"), png((512, 512), "gold"), png((512, 512), "green"), json.dumps(info)),
        )


def visit(page, path):
    page.goto(ORIGIN + "/console/#/system/" + path)


def login(client):
    r = client.post("/console/api/login", json={"password": PASSWORD}, headers={"Origin": ORIGIN})
    assert r.status_code == 200
    return {"Origin": ORIGIN, "X-CSRF-Token": r.json()["csrf_token"]}


def run_job(e, page, action, click):
    with page.expect_response(lambda r: r.url.endswith(JOBS) and r.request.method == "POST") as response:
        click()
    assert response.value.status == 200
    body = response.value.request.post_data_json
    assert body["action"] == action
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(asyncio.run, process(e.router)).result(timeout=6)
    result = e.store.job(body["id"])
    assert result["state"] == "done", result
    return body


def test_poster_broadcast_validates_exact_current_subscribers_and_module(system):
    seed_poster(system)
    payload = dict(
        operation_id=str(uuid.uuid4()),
        group=101,
        year=2026,
        rank=20,
        version=4,
        action="broadcast",
        kind="fan",
    )
    with TestClient(console_app(system, write={"groups"}), base_url=ORIGIN) as client:
        headers = login(client)
        assert client.get(POSTERS + "?group=101").json()["broadcast_groups"] == [101]
        assert (
            client.post(POSTERS, json=dict(payload, expected_groups=[101]), headers=headers).status_code
            == 403
        )
    with TestClient(console_app(system, write={"system"}), base_url=ORIGIN) as client:
        headers = login(client)
        assert client.get(POSTERS + "?group=103").status_code == 403
        expected = client.get(POSTERS + "?group=101").json()["broadcast_groups"]
        assert expected == [101]
        assert client.post(POSTERS, json=dict(payload, expected_groups=expected)).status_code == 403
        # Same count, different recipient. A count comparison alone cannot protect this operation.
        system.router.cs.top20.unsubscribe(101)
        system.router.cs.top20.subscribe(102)
        assert client.get(POSTERS + "?group=101").json()["broadcast_groups"] == [102]
        for body in (payload, dict(payload, expected_groups=expected)):
            response = client.post(POSTERS, json=body, headers=headers)
            assert response.status_code == 409
            assert "订阅群已变化" in response.json()["detail"]
        stale = client.post(POSTERS, json=dict(payload, expected_groups=[102], version=3), headers=headers)
        assert stale.status_code == 409 and "海报已更新" in stale.json()["detail"]


@pytest.mark.parametrize("width", [390, 1360])
def test_system_read_only_navigation_and_layout(system, width):
    expect = pytest.importorskip("playwright.sync_api").expect
    seed_poster(system)
    system.store.submit("system-offline-job", "feature", {"feature": "chat", "enabled": False})
    with console_page(system, width) as page:
        writes = []
        page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
        main = page.locator("main")
        for target, label in [
            ("features", "总开关影响全部群"),
            ("models", "任务路由"),
            ("models/providers", "Qoder CN"),
            ("models/usage", "模型调用"),
            ("models/chat", "离线目录模型"),
            ("models/hybrid", "本地分流样例"),
            ("models/reasoning", "GPT 推理策略"),
            ("models/reasoning/private", "跟随全局默认值"),
            ("models/reasoning/review", "日常纠错"),
            ("permissions", "主人权限"),
            ("tools", "选择工具"),
            ("tools/daily", "离线日报摘要"),
            ("tools/downloads", "下载任务 · 主人私聊"),
            ("tools/posters?group=101", "HLTV Top 20 与偷谱榜"),
            ("activity", "最近操作"),
        ]:
            visit(page, target)
            expect(main.get_by_text(label).first).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth"), target
            if target == "features":
                main.get_by_label("筛选全局功能").fill("群聊竞猜")
                expect(main.get_by_role("switch", name="群聊竞猜")).to_be_disabled()
            elif target == "models":
                expect(main.get_by_label("搜索任务或型号")).to_be_visible()
                main.get_by_label("搜索任务或型号").fill("Tibo")
                expect(main.get_by_text("动态初筛", exact=True).first).to_be_visible()
            elif target == "models/usage":
                expect(main.get_by_role("heading", name="当前限额")).to_be_visible()
                expect(main.get_by_text("健康诊断").first).to_be_visible()
                expect(main.get_by_role("button", name="保存限额")).to_have_count(0)
            elif target == "models/chat":
                expect(main.get_by_role("button", name="刷新模型")).to_be_disabled()
                expect(main.get_by_role("combobox", name="全局默认")).to_be_disabled()
            elif target == "models/hybrid":
                expect(main.get_by_role("button", name="测试推理")).to_be_disabled()
                main.get_by_role("button", name="累计").click()
                expect(main.get_by_role("button", name="累计")).to_have_attribute("aria-pressed", "true")
            elif target.startswith("models/reasoning") and not target.endswith("review"):
                expect(main.get_by_role("button", name="保存推理设置")).to_be_disabled()
            elif target == "permissions":
                expect(main.get_by_role("button", name="添加全局限制")).to_be_disabled()
                expect(main.get_by_role("switch", name="自然语言管理")).to_be_disabled()
            elif target == "tools":
                main.get_by_label("搜索查询工具").fill("战队排名")
                main.get_by_role("button", name="战队排名").click()
                expect(main.get_by_role("spinbutton", name="显示数量")).to_have_value("10")
                expect(main.get_by_role("button", name="在网页查询")).to_be_disabled()
            elif target == "tools/daily":
                main.get_by_text("查看详细日报").click()
                expect(main.get_by_text("离线详细条目")).to_be_visible()
                expect(main.get_by_role("button", name="立即检查")).to_be_disabled()
                expect(main.get_by_role("button", name="补发给主人")).to_be_disabled()
            elif target == "tools/downloads":
                expect(main.get_by_role("button", name="新建下载任务")).to_be_disabled()
            elif target.startswith("tools/posters"):
                expect(main.get_by_alt_text("偷谱榜")).to_be_visible()
                expect(main.get_by_role("button", name="推送给 1 个订阅群")).to_be_disabled()
                main.get_by_text("手动合成偷谱榜海报").click()
                expect(main.get_by_label("底图文件")).to_be_disabled()
                assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            elif target == "activity":
                main.get_by_role("combobox", name="筛选操作状态").select_option("queued")
                main.get_by_role("row").filter(has_text="全局开关").get_by_role("button").click()
                expect(page.get_by_text("system-offline-job", exact=True)).to_be_visible()
        assert writes == []
        assert len(system.store.recent()) == 1
        assert system.store.job("system-offline-job")["state"] == "queued"


def test_system_features_models_and_permissions(system):
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(system, write={"system"}) as page:
        visit(page, "features")
        quiz = page.get_by_role("switch", name="群聊竞猜")
        expect(quiz).to_be_enabled()
        active = quiz.get_attribute("aria-checked") == "true"
        dialogs = []

        def accept(d):
            dialogs.append(d.message)
            d.accept()

        page.once("dialog", lambda d: d.dismiss())
        quiz.click()
        expect(quiz).to_be_enabled()
        assert not system.store.recent()
        page.on("dialog", accept)
        feature = run_job(system, page, "feature", quiz.click)
        assert feature["params"] == dict(feature="quiz", enabled=not active)
        assert feature["confirmed"] and "群聊竞猜" in dialogs[-1]
        expect(quiz).to_have_attribute("aria-checked", str(not active).lower())

        visit(page, "models/chat")
        private = page.get_by_role("combobox", name="主人私聊")
        backend = run_job(system, page, "ui.model.backend", lambda: private.select_option("gpt"))
        assert backend["params"] == dict(scope="private", backend="gpt")
        expect(private).to_be_enabled()
        expect(private).to_have_value("gpt")
        assert system.workspace.global_view()["backend"]["default"] == "deepseek"

        visit(page, "models/hybrid")
        switch = page.get_by_role("switch", name="允许群聊分流")
        expect(switch).to_have_attribute("aria-checked", "true")
        body = run_job(system, page, "ui.hybrid.enabled", switch.click)
        assert body["params"] == {"enabled": False}
        expect(switch).to_have_attribute("aria-checked", "false")
        assert not system.db.get_state("hybrid", "800")["enabled"]

        visit(page, "permissions")
        manage = page.get_by_role("switch", name="自然语言管理")
        expect(manage).to_have_attribute("aria-checked", "true")
        manage.click()
        expect(manage).to_have_attribute("aria-checked", "false")
        assert system.db.get_state("bot_controls", "revision") == 1
        page.get_by_role("button", name="添加全局限制").click()
        dialog = page.get_by_role("dialog", name="添加全局回复限制")
        dialog.get_by_role("combobox", name="选择群聊").select_option("101")
        expect(dialog.get_by_role("button", name="刷新成员")).to_be_disabled()
        dialog.get_by_role("searchbox").fill("201")
        expect(dialog.get_by_role("button", name="限制回复")).to_have_count(1)
        add = run_job(system, page, "ui.blacklist.add", dialog.get_by_role("button", name="限制回复").click)
        assert add["params"] == dict(group="101", user="201")
        expect(dialog).to_have_count(0)
        expect(page.get_by_text("所有群 · 201", exact=True)).to_be_visible()
        remove = run_job(
            system, page, "ui.blacklist.remove", page.get_by_role("button", name="解除限制").click
        )
        assert remove["params"] == dict(group="0", user="201")
        expect(page.get_by_text("没有被限制的成员")).to_be_visible()
        assert not system.workspace.global_view()["blacklist"]


def test_reasoning_settings_have_independent_scopes(system):
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(system, write={"system"}) as page:
        prompts = []

        def confirm(dialog):
            prompts.append(dialog.message)
            dialog.accept()

        page.on("dialog", confirm)
        visit(page, "models/reasoning")
        mode = page.get_by_role("combobox", name="推理模式")
        save = page.get_by_role("button", name="保存推理设置")
        mode.select_option("fixed")
        page.get_by_role("combobox", name="固定推理档位").select_option("high")
        page.get_by_role("spinbutton", name="总等待上限（秒）").fill("155")
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/reasoning/default")
        ) as response:
            save.click()
        assert response.value.status == 200 and "全局默认" in prompts[-1]
        expect(save).to_be_enabled()
        global_config = system.db.get_state("gpt_tiering", "800")
        assert global_config["mode"] == "fixed" and global_config["seconds"] == 155
        page.get_by_role("link", name="主人私聊", exact=True).click()
        expect(page.get_by_role("button", name="跟随全局默认值")).to_be_visible()
        expect(mode).to_have_value("fixed")
        mode.select_option("smart")
        page.get_by_role("combobox", name="普通闲聊").select_option("low")
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/reasoning/private")
        ) as response:
            save.click()
        assert response.value.status == 200 and "主人私聊" in prompts[-1]
        expect(save).to_be_enabled()
        owner = system.db.get_state("gpt_tiering", "800:private:900")
        assert owner["mode"] == "smart" and owner["automatic"] == owner["casual"] == "low"
        assert system.db.get_state("gpt_tiering", "800") == global_config
        visit(page, "models/reasoning")
        expect(mode).to_have_value("fixed")
        page.goto(ORIGIN + "/console/#/groups/101/advanced/reasoning")
        expect(page.get_by_role("button", name="切换群聊")).to_be_visible()
        expect(mode).to_have_value("fixed")
        expect(save).to_be_disabled()
        assert system.db.get_state("gpt_tiering", "800:group:101") is None


def test_query_preview_download_and_activity_are_private(system, monkeypatch):
    expect = pytest.importorskip("playwright.sync_api").expect
    preview = AsyncMock(return_value="仅供预览的离线查询结果")
    monkeypatch.setattr(system.router.image_search, "reply", preview)
    with console_page(system, write={"system"}) as page:
        visit(page, "tools")
        page.get_by_role("button", name="搜索图片", exact=True).click()
        page.get_by_label("图片关键词").fill("合成图")
        query = run_job(system, page, "ui.query", page.get_by_role("button", name="在网页查询").click)
        assert query["params"] == dict(kind="image_search", query="合成图") and not query["confirmed"]
        expect(page.get_by_text("仅供预览的离线查询结果", exact=True)).to_be_visible()
        preview.assert_awaited_once()
        page.get_by_role("button", name="选择接收目标").click()
        dialog = page.get_by_role("dialog")
        expect(dialog.get_by_role("button", name="确认发送")).to_be_disabled()
        assert dialog.get_by_role("combobox").locator("option").all_text_contents() == [
            "选择接收目标",
            "主人私聊",
        ]
        page.keyboard.press("Escape")
        visit(page, "tools/downloads")
        page.get_by_role("button", name="新建下载任务").click()
        dialog.get_by_label("作品链接或编号").fill("BV1xx411c7mD")
        confirmations = []

        def confirm(d):
            confirmations.append(d.message)
            d.accept()

        page.on("dialog", confirm)
        submit = dialog.get_by_role("button", name="创建并发送到主人私聊")
        job = run_job(system, page, "ui.task.create", submit.click)
        assert job["confirmed"] and job["params"] == dict(group="0", provider="bili", source="BV1xx411c7mD")
        assert "主人私聊" in confirmations[-1]
        expect(dialog).to_have_count(0)
        expect(page.get_by_role("button", name="取消任务")).to_be_visible()
        assert system.workspace.tasks(0)["total"] == 1 and not system.workspace.tasks(101)["items"]
        visit(page, "activity")
        page.get_by_role("combobox", name="筛选操作状态").select_option("done")
        page.get_by_role("button", name="网页查询", exact=True).click()
        expect(page.get_by_text(query["id"], exact=True)).to_be_visible()
        expect(page.get_by_text("仅供预览的离线查询结果", exact=True)).to_be_visible()
        page.get_by_role("combobox", name="筛选操作状态").select_option("failed")
        expect(page.get_by_text("没有匹配的操作")).to_be_visible()
        assert len(system.store.recent()) == 2


@pytest.mark.parametrize("action", ["send", "broadcast"])
def test_console_poster_receipt_is_idempotent(system, monkeypatch, action):
    from packages.core import top20_posters as cards

    seed_poster(system)
    # Keep the real transaction and receipt, never create a delivery.
    calls = []

    def fake_queue(service, conn, year, rank, gid, kind, *, manual):
        calls.append((year, rank, gid, kind, manual))
        return True

    monkeypatch.setattr(cards, "queue", fake_queue)
    with TestClient(console_app(system, write={"system"}), base_url=ORIGIN) as client:
        headers = login(client)
        payload = dict(group=101, year=2026, rank=20, version=4, kind="fan", action=action)
        if action == "broadcast":
            payload["expected_groups"] = [101]
        assert client.post(POSTERS, json=payload, headers=headers).status_code == 422
        assert not calls
        payload["operation_id"] = str(uuid.uuid4())
        first = client.post(POSTERS, json=payload, headers=headers)
        assert first.status_code == 200 and first.json() == {"ok": True, "queued": 1, "groups": [101]}
        replay = client.post(POSTERS, json=payload, headers=headers)
        assert replay.status_code == 200 and replay.json() == first.json()
        conflict = client.post(POSTERS, json=dict(payload, group=102), headers=headers)
        assert conflict.status_code == 409
        assert calls == [(2026, 20, 101, "fan", True)]
        receipt = client.get(JOBS + "/" + payload["operation_id"]).json()
        assert receipt["state"] == "done" and receipt["action"] == "ui.top20." + action
        assert receipt["data"] == first.json()


def test_console_manual_poster_preview_is_local_and_versioned(system):
    seed_poster(system)
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(system, write={"system"}) as page:
        visit(page, "tools/posters?group=101")
        fan = page.get_by_alt_text("偷谱榜", exact=True)
        expect(fan).to_have_attribute("src", POSTERS + "/2026/20/fan?v=4")
        page.get_by_text("手动合成偷谱榜海报", exact=True).click()
        page.get_by_label("底图文件").set_input_files(
            {"name": "background.png", "mimeType": "image/png", "buffer": png((512, 512), "purple")}
        )
        page.once("dialog", lambda d: d.accept())
        with page.expect_response(
            lambda r: r.request.method == "POST" and "/2026/20/background?" in r.url
        ) as upload:
            page.get_by_role("button", name="上传并合成预览", exact=True).click()
        assert upload.value.url == ORIGIN + POSTERS + "/2026/20/background?group=101&version=4"
        assert upload.value.status == 200
        expect(fan).to_have_attribute("src", POSTERS + "/2026/20/fan?v=5")
        page.wait_for_function("document.querySelector('img[alt=偷谱榜]')?.naturalWidth===1350")
        with closing(system.db.connect()) as db:
            row = db.execute(
                "SELECT version,state,model FROM top20_cards WHERE year=2026 AND rank=20"
            ).fetchone()
            assert tuple(row) == (5, "preview", "manual-upload")
        assert not system.store.recent()


def test_console_broadcast_confirmation_rejects_changed_recipient(system):
    seed_poster(system)
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(system, write={"system"}) as page:
        visit(page, "tools/posters?group=101")
        broadcast = page.get_by_role("button", name="推送给 1 个订阅群")
        expect(broadcast).to_be_enabled()
        prompts = []

        def confirm(d):
            prompts.append(d.message)
            system.router.cs.top20.unsubscribe(101)
            system.router.cs.top20.subscribe(102)
            d.accept()

        page.once("dialog", confirm)
        with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith(POSTERS)) as result:
            broadcast.click()
        assert "测试群 101 · 101" in prompts[0] and "测试群 102" not in prompts[0]
        body = result.value.request.post_data_json
        assert body["expected_groups"] == [101] and body["action"] == "broadcast" and body["version"] == 4
        assert uuid.UUID(body["operation_id"]).version == 4
        assert result.value.status == 409
        expect(page.get_by_role("alert")).to_contain_text("订阅群已变化")
        assert not system.store.recent()
        assert not page.evaluate("Object.keys(sessionStorage).some(k=>k.startsWith('kurisu.pending.'))")
