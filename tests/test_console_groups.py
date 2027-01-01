"""Offline acceptance for the group workspace and sticker library."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from packages.core.admin_management import process
from packages.core.quiz import QuizStore
from test_admin_management import ORIGIN, PASSWORD
from test_admin_management import env as env
from test_admin_workspace import directory
from test_console_ui import console_app, console_page
from test_memory_admin_v2 import memory as memory
from test_sticker_notes import add, description, image


def seed(env):
    store = directory(env)
    service = env.router.stickers
    stickers = SimpleNamespace(service=service, notes=service.notes, db=env.db)
    shared = add(stickers, "green", meta=description("共享猫咪"))
    local = add(stickers, "red", scope="800:group:101", meta=description("本群图片"))
    add(stickers, "blue", scope="800:group:102", meta=description("其他群图片"))
    add(stickers, "orange", scope="800:private:900", meta=description("私聊图片"))
    return store, stickers.notes, shared, local


def test_group_sticker_scope_and_read_only_gateway(env):
    _, notes, shared, local = seed(env)
    notes.save(local, {"meaning": "仅本群"}, False, notes.detail(local)["revision"], "group-only")
    with TestClient(console_app(env), base_url=ORIGIN) as client:
        api = "/console/api/"
        assert client.get(api + "workspace/groups").status_code == 401
        login = client.post(api + "login", headers={"Origin": ORIGIN}, json={"password": PASSWORD})
        headers = {"Origin": ORIGIN, "X-CSRF-Token": login.json()["csrf_token"]}
        stickers = api + "management/stickers"
        for query, expected in [
            ("group=101", [local, shared]),
            ("group=101&scope=group", [local]),
            ("group=101&scope=shared", [shared]),
            ("group=101&auto=on", [shared]),
            ("group=101&auto=off", [local]),
        ]:
            assert [i["id"] for i in client.get(stickers + "?" + query).json()["items"]] == expected
        assert client.get(stickers + "?group=103&scope=group").status_code == 403
        assert client.get(stickers + "?group=101&scope=private").status_code >= 400
        for path, payload in [
            (
                "management/jobs",
                {"id": "refresh-directory", "action": "ui.refresh", "params": {"kind": "groups"}},
            ),
            ("management/stickers/describe", {}),
            ("management/stickers/policy", {"group_id": "101", "enabled": True, "level": "active"}),
            ("management/uploads", {}),
            ("workspace/groups/101/quiz", {}),
            ("profiles/mutate", {}),
        ]:
            assert client.post(api + path, json=payload, headers=headers).status_code == 403
    assert env.store.recent() == []


def visit(page, path):
    page.goto(ORIGIN + "/console/#/" + path)


@pytest.mark.parametrize("width", [390, 1360])
def test_groups_browse_without_commands(env, width):
    seed(env)
    quiz = QuizStore(env.s, env.db)
    quiz.manage(101, 900, "save", dict(kind="choice", title="测试题目", options=["甲", "乙"]), "seed-round")
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(env, width) as page:
        writes = []
        page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
        visit(page, "groups")
        expect(page.get_by_role("button", name="测试群 103 · 103")).to_be_visible()
        expect(page.get_by_role("button", name="刷新群目录")).to_be_disabled()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.get_by_role("button", name="测试群 101 · 101").click()
        expect(page).to_have_url(ORIGIN + "/console/#/groups/101/chat")
        for label in ("允许主动接话", "允许自动配图", "自动概括群内链接", "解析 QQ 分享卡片"):
            control = page.get_by_role("switch", name=label)
            expect(control).to_be_disabled()
            if width > 1000:
                expect(control).to_be_in_viewport()
        expect(page.get_by_role("group", name="接话积极度")).to_be_visible()
        page.get_by_role("link", name="成员与记忆").click()
        page.get_by_role("link", name="测试成员", exact=True).click()
        expect(page.get_by_text("喜欢 Python", exact=True).first).to_be_visible()
        page.get_by_role("link", name="查看此成员的三层记忆").click()
        expect(page.get_by_text("返回全群记忆")).to_be_visible()
        page.get_by_role("button", name="切换群聊").click()
        page.get_by_role("button", name="测试群 102 · 102").click()
        expect(page).to_have_url(ORIGIN + "/console/#/groups/102/memories")
        expect(page.get_by_text("短期摘要", exact=False).last).to_be_visible()
        page.get_by_text("记忆中心 ·", exact=False).click()
        expect(page.get_by_text("处理消息", exact=True)).to_be_visible()
        for route, text in [
            ("groups/101/subscriptions", "Tibo 额度与新功能公告"),
            ("groups/101/quiz", "测试题目"),
            ("groups/101/tasks", "暂无符合条件的下载任务"),
            ("groups/101/advanced", "历史群图读取"),
            ("groups/101/advanced/runtime", "任务与耗时"),
            ("groups/101/advanced/reasoning", "GPT 推理策略"),
            ("groups/101/advanced/interaction", "反馈审批"),
            ("groups/103/chat", "此群尚未授权"),
            ("stickers/policy?group=101", "只影响已发出的闲聊回复"),
            ("stickers/diagnostics?group=101", "暂无配图记录"),
        ]:
            visit(page, route)
            expect(page.get_by_text(text).first).to_be_visible()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), route
        visit(page, "stickers?group=101")
        expect(page.get_by_alt_text("共享猫咪")).to_be_visible()
        expect(page.get_by_alt_text("本群图片")).to_be_visible()
        expect(page.get_by_alt_text("其他群图片")).to_have_count(0)
        expect(page.get_by_alt_text("私聊图片")).to_have_count(0)
        page.get_by_role("button", name="仅本群").click()
        expect(page.get_by_alt_text("共享猫咪")).to_have_count(0)
        page.get_by_alt_text("本群图片").click()
        expect(page.get_by_role("button", name="保存说明")).to_be_disabled()
        page.keyboard.press("Escape")
        page.get_by_role("button", name="上传图片").click()
        page.locator("input[type=file]").set_input_files(
            {"name": "local.png", "mimeType": "image/png", "buffer": image("blue")}
        )
        expect(page.get_by_alt_text("本地预览")).to_be_visible()
        expect(page.get_by_role("button", name="保存图片")).to_be_disabled()
        assert not writes
        assert not env.store.recent()
        with closing(env.db.connect()) as conn:
            assert conn.execute("SELECT COUNT(*) FROM quiz_previews").fetchone()[0] == 0


def test_groups_scoped_writes_and_sticker_conflict(env):
    store, notes, _, local = seed(env)
    old = store.group(102)["autoreply"]
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(env, write=True) as page:
        visit(page, "groups/101/chat")
        control = page.get_by_role("switch", name="允许主动接话")
        expect(control).to_be_enabled()
        previous = control.get_attribute("aria-checked")
        with page.expect_response(
            lambda r: r.url.endswith("/api/management/jobs") and r.request.method == "POST"
        ):
            control.click()
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(asyncio.run, process(env.router)).result(timeout=5)
        expect(control).to_have_attribute("aria-checked", "false" if previous == "true" else "true")
        assert store.group(102)["autoreply"] == old
        assert len(env.store.recent()) == 1

        visit(page, "stickers?group=101")
        page.get_by_alt_text("本群图片").click()
        field = page.get_by_label("表达含义", exact=True)
        field.fill("浏览器中的草稿")
        revision = notes.detail(local)["revision"]
        notes.save(local, {"meaning": "并发修改", "title": "新名称"}, False, revision, "another-editor")
        save = page.get_by_role("button", name="保存说明")
        save.click()
        page.get_by_role("button", name="加载最新版本，保留编辑").click()
        expect(page.get_by_text("表达含义 · 最新值为 并发修改")).to_be_visible()
        expect(field).to_have_value("浏览器中的草稿")
        expect(page.get_by_label("简短名称", exact=True)).to_have_value("新名称")
        save.click()
        expect(page.get_by_role("dialog")).to_have_count(0)
        item = notes.detail(local)
        assert item["revision"] == revision + 2 and not item["auto_enabled"]
        assert item["manual"] == {"title": "新名称", "meaning": "浏览器中的草稿"}

        page.get_by_role("button", name="上传图片").click()
        page.locator("input[type=file]").set_input_files(
            {"name": "测试-上传.png", "mimeType": "image/png", "buffer": image("purple")}
        )
        expect(page.get_by_alt_text("本地预览")).to_be_visible()
        with page.expect_response(
            lambda r: r.url.endswith("/api/management/jobs") and r.request.method == "POST"
        ):
            page.get_by_role("button", name="保存图片").click()
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(asyncio.run, process(env.router)).result(timeout=5)
        expect(page.get_by_role("dialog")).to_have_count(0)
        expect(page.get_by_alt_text("测试-上传")).to_be_visible()
        assert notes.list("测试-上传", group="101")["total"] == 1
        assert not notes.list("测试-上传", group="102")["items"]


def test_group_quiz_requires_preview_and_explicit_confirmation(env):
    directory(env)
    quiz = QuizStore(env.s, env.db)
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(env, write={"groups"}) as page:
        visit(page, "groups/101/quiz")

        def click(name):
            page.get_by_role("button", name=name, exact=True).click()

        click("出题")
        page.get_by_label("题目", exact=True).fill("明天会下雨吗")
        page.get_by_label("选项 A").fill("会")
        page.get_by_label("选项 B").fill("不会")
        click("保存并预览开盘")
        click("预览开盘")
        expect(page.get_by_role("button", name="确认开盘")).to_be_visible()
        assert quiz.view(101, admin=True)["rounds"][0]["status"] == "draft"
        with closing(env.db.connect()) as conn:
            assert not conn.execute("SELECT 1 FROM outbox WHERE dedupe_key LIKE 'quiz:%'").fetchone()
        click("确认开盘")
        expect(page.get_by_role("dialog")).to_have_count(0)
        assert quiz.view(101)["rounds"][0]["status"] == "open"
        quiz.play(101, 201, "模拟玩家", "bet", 1, "A", 50, "test-round-1")
        click("刷新竞猜")
        expect(page.get_by_text("1 人 · 奖池 50 币")).to_be_visible()
        click("提前封盘")
        click("确认提前封盘")
        expect(page.get_by_role("dialog")).to_have_count(0)
        click("结算")
        page.get_by_role("dialog").get_by_role("combobox").select_option("A")
        click("预览结算")
        expect(page.get_by_text("结果 A · 获胜 1 人")).to_be_visible()
        assert quiz.view(101, uid=201)["account"]["locked"] == 50
        click("确认结算")
        expect(page.get_by_role("dialog")).to_have_count(0)
        assert quiz.view(101, uid=201)["account"]["locked"] == 0
        assert not quiz.view(102)["rounds"]
        with closing(env.db.connect()) as conn:
            assert (
                conn.execute("SELECT COUNT(*) FROM outbox WHERE dedupe_key LIKE 'quiz:%:settled'").fetchone()[
                    0
                ]
                == 1
            )


def test_group_memory_profile_and_runtime_actions(env, memory):
    directory(env)
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(env, write={"groups"}) as page:
        visit(page, "groups/101/memories")
        page.get_by_role("button", name="拆分", exact=True).click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_label("主题", exact=True).last.fill("餐具")
        dialog.get_by_label("正文", exact=True).last.fill("各自带好餐具。")
        dialog.get_by_role("button", name="保存拆分").click()
        expect(dialog).to_have_count(0)
        expect(page.get_by_text("各自带好餐具。", exact=True)).to_be_visible()
        assert memory.list_items(101)["total"] == 2
        assert memory.list_items(102)["total"] == 1
        visit(page, "groups/101/members/201")
        page.get_by_role("button", name="新增信息").click()
        dialog.get_by_label("主题", exact=True).fill("最近的爱好")
        dialog.get_by_label("内容", exact=True).fill("最近在学吉他")
        dialog.get_by_role("button", name="保存信息").click()
        expect(dialog).to_have_count(0)
        expect(page.get_by_text("最近在学吉他", exact=True)).to_be_visible()
        visit(page, "groups/101/advanced/runtime")
        page.get_by_role("button", name="全部授权群").click()
        expect(page.get_by_text("2 个群 · 北京时间")).to_be_visible()
        setting = page.get_by_role("switch", name="用直接引用补充记忆检索")
        value = setting.get_attribute("aria-checked")
        setting.click()
        expect(setting).to_have_attribute("aria-checked", "false" if value == "true" else "true")
        assert "topics" in env.db.get_state("chat_controls", "800:group:101", {})
        assert "topics" not in env.db.get_state("chat_controls", "800:group:102", {})
        visit(page, "stickers")
        expect(page.get_by_role("button", name="补全缺失说明")).to_be_disabled()


def test_sticker_upload_does_not_follow_browser_history(env):
    seed(env)
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(env, write={"stickers"}) as page:
        writes = []
        page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
        dialog = page.get_by_role("dialog")
        scope = page.get_by_role("combobox", name="查看范围")
        open_upload = page.get_by_role("button", name="上传图片")
        visit(page, "stickers?group=102")
        scope.select_option("101")
        expect(page.get_by_alt_text("本群图片")).to_be_visible()
        open_upload.click()
        page.locator("input[type=file]").set_input_files(
            {"name": "草稿.png", "mimeType": "image/png", "buffer": image("purple")}
        )
        expect(page.get_by_alt_text("本地预览")).to_be_visible()
        expect(dialog.get_by_role("combobox", name="存入范围")).to_have_value("101")
        page.go_back()
        expect(scope).to_have_value("102")
        expect(dialog).to_have_count(0)
        open_upload.click()
        expect(dialog.get_by_role("combobox", name="存入范围")).to_have_value("102")
        expect(dialog.get_by_role("button", name="保存图片")).to_be_disabled()
        expect(page.get_by_alt_text("本地预览")).to_have_count(0)
        page.go_forward()
        expect(scope).to_have_value("101")
        expect(dialog).to_have_count(0)
        page.get_by_alt_text("共享猫咪").click()
        dialog.get_by_label("表达含义", exact=True).fill("这是 101 页面的草稿")
        page.go_back()
        expect(scope).to_have_value("102")
        expect(dialog).to_have_count(0)
        page.get_by_alt_text("共享猫咪").click()
        expect(dialog.get_by_label("表达含义", exact=True)).not_to_have_value("这是 101 页面的草稿")
        expect(dialog.get_by_role("button", name="发送到测试群 102")).to_be_enabled()
        assert writes == []
        assert env.store.recent() == []


def test_sticker_upload_rechecks_revoked_destination(env):
    seed(env)
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(env, write={"stickers"}) as page:
        writes = []
        page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
        visit(page, "stickers")
        page.get_by_role("button", name="上传图片").click()
        page.get_by_role("combobox", name="存入范围").select_option("101")
        page.locator("input[type=file]").set_input_files(
            {"name": "撤权.png", "mimeType": "image/png", "buffer": image("purple")}
        )
        expect(page.get_by_alt_text("本地预览")).to_be_visible()
        env.db.set_state("access", "groups", [102])
        page.get_by_role("button", name="保存图片").click()
        expect(page.get_by_role("dialog")).to_contain_text("目标群已不在授权范围")
        page.keyboard.press("Escape")
        page.get_by_alt_text("共享猫咪").click()
        page.get_by_role("combobox", name="发送目标").select_option("101")
        page.get_by_role("button", name="发送到测试群 101").click()
        expect(page.get_by_role("dialog").locator(".notice")).to_contain_text("目标群已不在授权范围")
        assert writes == []
        assert env.store.recent() == []


@pytest.mark.parametrize("change", ["navigate", "revoke"])
def test_scope_change_during_sticker_staging_stops_job_submission(env, change):
    seed(env)
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(env, write={"stickers"}) as page:
        stages, jobs = [], []

        def stage(route):
            stages.append(route)
            if change == "revoke":
                env.db.set_state("access", "groups", [102])
                route.fulfill(json={"id": "synthetic-upload-id"})

        page.route("**/api/management/uploads", stage)
        page.on(
            "request",
            lambda r: jobs.append(r.url) if r.method == "POST" and r.url.endswith("/jobs") else None,
        )
        visit(page, "stickers?group=102")
        scope = page.get_by_role("combobox", name="查看范围")
        scope.select_option("101")
        page.get_by_role("button", name="上传图片").click()
        page.locator("input[type=file]").set_input_files(
            {"name": "暂存.png", "mimeType": "image/png", "buffer": image("purple")}
        )
        expect(page.get_by_alt_text("本地预览")).to_be_visible()
        with page.expect_request("**/api/management/uploads"):
            page.get_by_role("button", name="保存图片").click()
        if change == "navigate":
            page.go_back()
            expect(scope).to_have_value("102")
            expect(page.get_by_role("dialog")).to_have_count(0)
            stages[0].fulfill(json={"id": "synthetic-upload-id"})
            expect(page.get_by_text("查看范围或权限已变化，已停止提交。")).to_be_visible()
        else:
            expect(page.get_by_role("dialog")).to_contain_text("目标群已不在授权范围")
        assert len(stages) == 1 and not jobs and env.store.recent() == []


def test_quiz_same_name_players_distribution_distance_and_accounts(env):
    directory(env)
    quiz = QuizStore(env.s, env.db)
    expect = pytest.importorskip("playwright.sync_api").expect

    def manage(action, payload, suffix):
        return quiz.manage(101, 900, action, payload, f"seed-{action}-{suffix}")

    def start(kind, title, **values):
        q = manage("save", {"kind": kind, "title": title, **values}, kind)["round"]
        preview = manage("open", {"id": q["id"], "version": q["version"]}, kind)
        return manage("confirm", {"token": preview["token"]}, kind)["round"]["id"]

    number = start("number", "猜温度", fee=100, unit="度")
    for uid, answer in [(201, "9"), (202, "12")]:
        quiz.play(101, uid, "同名玩家", "bet", number, answer, None, f"number-{uid}")
    q = quiz.view(101, qid=number, admin=True)["detail"]
    manage("close", {"id": number, "version": q["version"]}, "number")
    choice = start("choice", "猜颜色", options=["红色", "蓝色"])
    for uid, answer, amount in [(201, "A", 50), (202, "B", 150)]:
        quiz.play(101, uid, "同名玩家", "bet", choice, answer, amount, f"choice-{uid}")

    with console_page(env, write={"groups"}) as page:
        visit(page, "groups/101/quiz")
        dialog = page.get_by_role("dialog")
        expect(page.get_by_text("约 4.00 倍")).to_be_visible()
        expect(page.get_by_text("约 1.33 倍")).to_be_visible()
        page.get_by_role("button", name="结算", exact=True).click()
        dialog.get_by_role("textbox").fill("10")
        dialog.get_by_role("button", name="预览结算").click()

        def verify_players():
            expect(dialog.get_by_role("columnheader", name="误差")).to_be_visible()
            for uid, answer, distance, payout, net in [
                (201, "9", "1", "200", "+100"),
                (202, "12", "2", "0", "-100"),
            ]:
                row = dialog.get_by_role("row").filter(has_text=f"QQ {uid}")
                expect(row.get_by_role("cell")).to_have_text(
                    [f"同名玩家QQ {uid}", answer, "100", distance, payout, net]
                )

        verify_players()
        dialog.get_by_role("button", name="确认结算").click()
        expect(dialog).to_have_count(0)
        page.get_by_role("button", name="历史竞猜").click()
        page.get_by_role("button", name="参与明细").click()
        verify_players()
        page.keyboard.press("Escape")
        page.get_by_role("button", name="排行榜").click()
        expect(page.get_by_role("columnheader", name="名次")).to_be_visible()
        first = page.get_by_role("row").filter(has_text="同名玩家 · 201")
        expect(first.get_by_role("cell").first).to_have_text("1")
        first.get_by_role("button").click()
        expect(dialog).to_contain_text("猜中 1 次")
        expect(dialog).to_contain_text("单次最高盈利 100 币")
        expect(dialog).to_contain_text(f"#{number} · 结算")
        dialog.get_by_role("button", name="参与记录").click()
        record = dialog.get_by_role("row").filter(has_text=f"#{number} · 猜温度")
        expect(record).to_contain_text("已结算")
        expect(record.get_by_role("cell").last).to_have_text("+100")


def test_group_navigation_discards_download_draft_and_stops_remaining_event_jobs(env):
    store = directory(env)
    store.cached(
        "events",
        [
            {"id": "801", "name": "离线赛事甲", "url": "https://www.hltv.org/events/801/-"},
            {"id": "802", "name": "离线赛事乙", "url": "https://www.hltv.org/events/802/-"},
        ],
    )
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(env, write={"groups"}) as page:
        dialog = page.get_by_role("dialog")
        visit(page, "groups/102/tasks")
        expect(page.get_by_text("下载任务 · 测试群 102")).to_be_visible()
        visit(page, "groups/101/tasks")
        page.get_by_role("button", name="新建下载任务").click()
        dialog.get_by_label("作品链接或编号").fill("local_draft")
        page.go_back()
        expect(page.get_by_text("下载任务 · 测试群 102")).to_be_visible()
        expect(dialog).to_have_count(0)
        page.get_by_role("button", name="新建下载任务").click()
        expect(dialog.get_by_label("作品链接或编号")).to_have_value("")
        page.keyboard.press("Escape")

        visit(page, "groups/101/subscriptions")
        page.get_by_role("button", name="近期赛事").click()
        dialog.get_by_label("选择离线赛事甲").check()
        dialog.get_by_label("选择离线赛事乙").check()
        with page.expect_response(
            lambda r: r.url.endswith("/api/management/jobs") and r.request.method == "POST"
        ):
            dialog.get_by_role("button", name="关注所选赛事").click()
        page.go_back()
        expect(page.get_by_text("下载任务 · 测试群 102")).to_be_visible()
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(asyncio.run, process(env.router)).result(timeout=5)
        expect(page.get_by_text("群聊或权限已变化，已停止提交剩余赛事。")).to_be_visible()
        assert len(env.store.recent()) == 1
        assert len(store.subscriptions(101)["cs"]) == 1
        assert not store.subscriptions(102)["cs"]


def test_sticker_filters_apply_before_paging_and_respect_scope(env):
    _, notes, shared, local = seed(env)
    notes.save(local, {}, False, notes.detail(local)["revision"], "disable-image-for-test")
    e = SimpleNamespace(db=env.db, service=env.router.stickers, notes=notes)
    queue = [
        add(e, color, scope="800:group:101", ready=False) for color in ("indigo", "coral", "tan", "cyan")
    ]
    with env.db.transaction() as conn:
        for sid, stage in zip(queue, ["queued", "running", "missing", "failed"]):
            digest = conn.execute("SELECT digest FROM sticker_assets WHERE id=?", (sid,)).fetchone()[0]
            if stage == "missing":
                conn.execute("DELETE FROM sticker_descriptions WHERE digest=?", (digest,))
            else:
                conn.execute(
                    "INSERT OR REPLACE INTO sticker_descriptions(digest,status) VALUES(?,?)", (digest, stage)
                )
    with TestClient(console_app(env), base_url=ORIGIN) as c:
        assert (
            c.post("/console/api/login", headers={"Origin": ORIGIN}, json={"password": PASSWORD}).status_code
            == 200
        )
        root = "/console/api/management/stickers?"

        def result(**kwargs):
            resp = c.get(root, params=kwargs)
            assert resp.status_code == 200
            data = resp.json()
            return data["total"], [item["id"] for item in data["items"]]

        assert result(group="101", phase="pending", offset=1) == (3, [queue[1], queue[0]])
        assert result(group="102", phase="pending") == (0, [])
        assert result(group="101", phase="failed") == (1, [queue[3]])
        assert result(group="101", phase="ready", auto="disabled") == (1, [local])
        assert result(group="101", phase="ready", auto="on") == (1, [shared])
        assert c.get(root + "phase=anything").status_code == 400


@pytest.mark.parametrize("width", [390, 1360])
def test_sticker_list_drawer_and_filters(env, width):
    _, notes, _, local = seed(env)
    notes.save(local, {}, False, notes.detail(local)["revision"], "disable-drawer-image")
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(env, width=width) as page:
        visit(page, "stickers?group=101")
        page.get_by_role("button", name="列表视图").click()
        rows = page.get_by_role("group", name="表情列表")
        expect(rows.get_by_role("button")).to_have_count(2)
        page.get_by_label("自动配图筛选").select_option("disabled")
        page.get_by_label("识别状态").select_option("ready")
        expect(rows.get_by_role("button")).to_have_count(1)
        rows.get_by_alt_text("本群图片").click()
        dialog = page.get_by_role("dialog", name="图片说明 · #" + str(local))
        expect(dialog.get_by_label("适用场景", exact=True)).to_be_visible()
        rect = dialog.bounding_box()
        assert abs(rect["x"] + rect["width"] - width) < 2 and rect["width"] == min(width, 440)
        assert dialog.evaluate("d=>d.scrollWidth<=d.clientWidth")
        expect(dialog.get_by_role("button", name="保存说明")).to_be_disabled()
        page.keyboard.press("Escape")
        expect(rows.get_by_role("button")).to_have_count(1)
        expect(page.get_by_label("自动配图筛选")).to_have_value("disabled")
        page.reload()
        expect(page.get_by_role("group", name="表情列表")).to_be_visible()
        page.get_by_role("button", name="网格视图").click()
        expect(page.get_by_role("group", name="表情网格")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")


def test_tibo_section_buttons_are_scoped_and_persistent(env):
    store, *_ = seed(env)
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(env, write=True) as page:
        visit(page, "groups/101/subscriptions")
        panel = page.get_by_role("group", name="本群 Tibo 公告板块")
        for label, section in [("重置相关", "reset"), ("GPT / Codex 动态", "product"), ("全部公告", "all")]:
            button = panel.get_by_role("button", name=label, exact=True)
            with page.expect_response(
                lambda r: r.url.endswith("/api/management/jobs") and r.request.method == "POST"
            ):
                button.click()
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(asyncio.run, process(env.router)).result(timeout=5)
            expect(button).to_have_attribute("aria-pressed", "true")
            assert store.subscriptions(101)["tibo_section"] == section
            assert not store.subscriptions(102)["tibo"]
