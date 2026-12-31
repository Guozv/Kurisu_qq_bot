"""End-to-end multi-group editing on an isolated admin session and an actual job queue."""

import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from packages.core.admin_management import process
from test_admin_management import env as env
from test_admin_workspace import directory
from test_console_groups import visit
from test_console_ui import console_page


def button(page, label):
    return page.get_by_role("button", name=label, exact=True)


def submit(page, env, label):
    with page.expect_response(
        lambda r: r.url.endswith("/api/management/jobs") and r.request.method == "POST"
    ) as submission:
        button(page, label).click()
    assert submission.value.status == 200
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(asyncio.run, process(env.router)).result(timeout=5)
    return submission.value.request.post_data_json


def fits(page):
    assert page.evaluate("""() => [document.documentElement, ...document.querySelectorAll('dialog,.modal-body')]
        .every(el => el.scrollWidth <= el.clientWidth)""")


@pytest.mark.parametrize("width", [375, 1360])
def test_group_batch_select_filter_preview_and_apply_once(env, width):
    store = directory(env)
    env.router.cs.subscribe(102, "team", 45)
    store.cached("events", [{"id": "555", "name": "联赛", "url": "https://www.hltv.org/events/555/-"}])
    env.router.stickers.notes.set_policy(102, True, "active")
    env.router.autoreply.update(101, {"enabled": True, "level": "low"})
    env.router.url_auto_summary.update(102, {"blocked_domains": ["example.org"]})
    hybrid = [store.hybrid.group(i) for i in (101, 102)]
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(env, width, write={"groups"}) as page:
        writes = []
        page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
        visit(page, "groups")
        expect(button(page, "批量设置")).to_be_disabled()
        expect(page.get_by_label("选择 测试群 103 · 103")).to_be_disabled()
        page.get_by_label("选择 测试群 101 · 101").check()
        select_all = page.get_by_label("全选已授权群", exact=True)
        assert select_all.evaluate("e=>e.indeterminate")
        search = page.get_by_label("搜索群名或群号", exact=True)
        search.fill("102")
        expect(page.get_by_text("其中 1 个未显示", exact=False)).to_be_visible()
        button(page, "选中当前结果 · 1").click()
        expect(select_all).to_be_checked()
        button(page, "清空选择").click()
        select_all.check()
        expect(page.get_by_text("已选 2 / 2 个群，其中 1 个未显示")).to_be_visible()
        search.fill("")
        fits(page)
        button(page, "批量设置").click()
        dialog = page.get_by_role("dialog")

        def choose(name, value):
            dialog.get_by_label(name, exact=True).select_option(value)

        choose("主动接话", "true")
        choose("自动配图", "false")
        choose("接话积极度", "normal")
        choose("接话积极度", "")
        delay = dialog.get_by_label("回复冷却", exact=True)
        delay.fill("1")
        expect(dialog.get_by_role("alert")).to_be_visible()
        expect(button(dialog, "预览变更")).to_be_disabled()
        delay.fill("155")
        fits(page)
        button(dialog, "模型与画像").click()
        expect(dialog.get_by_text("Qwen 分流仍需逐群授权", exact=False)).to_be_visible()
        choose("聊天后端", "gpt")
        choose("使用群成员画像", "true")
        button(dialog, "链接概括").click()
        choose("自动概括群内链接", "true")
        button(dialog, "订阅与推送").click()
        choose("Tibo 公告板块", "product")
        choose("Steam 优惠推送", "true")
        choose("默认赛事订阅群", "true")
        choose("年度 Top 20", "true")
        button(dialog, "赛事与战队").click()
        choose("赛事 联赛 #555", "true")
        button(dialog, "战队").click()
        choose("战队 #45", "false")
        dialog.get_by_label("搜索赛事与战队").fill("https://www.hltv.org/team/78/test")
        choose("战队 #78", "true")
        fits(page)
        button(dialog, "预览变更").click()
        expect(dialog.get_by_text("测试群 101", exact=False)).to_be_visible()
        expect(dialog.get_by_text("测试群 102", exact=False)).to_be_visible()
        expect(dialog.get_by_text("主动接话", exact=True)).to_have_count(1)
        expect(dialog.get_by_text("战队 #45", exact=True)).to_have_count(1)
        expect(dialog.get_by_text("战队 #78", exact=True)).to_have_count(2)
        expect(dialog.get_by_text("接话积极度")).to_have_count(0)
        fits(page)
        button(dialog, "返回修改").click()
        button(dialog, "接话与配图").click()
        expect(delay).to_have_value("155")
        button(dialog, "预览变更").click()
        assert writes == [] and not env.store.recent()
        body = submit(page, env, "确认应用到 2 个群")
        expect(dialog).to_have_count(0)
        expect(page.get_by_role("status").filter(has_text="已更新 2 个群，0 个群无需更改。")).to_be_visible()
        assert len(writes) == 1 and len(env.store.recent()) == 1
        assert body["action"] == "ui.group.batch" and body["confirmed"] is True
        assert body["params"]["groups"] == ["101", "102"]
        assert body["params"]["changes"] == {
            "auto_enabled": True,
            "sticker_enabled": False,
            "cooldown": 155,
            "backend": "gpt",
            "profiles": True,
            "url_enabled": True,
            "steam": True,
            "top20": True,
            "default_cs": True,
            "tibo": "product",
            "cs": {"event:555": True, "team:45": False, "team:78": True},
        }
        for gid in (101, 102):
            data = store.group(gid)
            assert data["autoreply"]["enabled"] and data["autoreply"]["cooldown"] == 155
            assert data["subscriptions"]["tibo_section"] == "product"
            assert {s["source_id"] for s in data["subscriptions"]["cs"]} == {"555", "78"}
        assert [store.hybrid.group(i) for i in (101, 102)] == hybrid
        assert store.group(101)["autoreply"]["level"] == "low"
        assert store.group(102)["stickers"]["override"] == {"level": "active", "enabled": False}
        assert store.group(102)["url_auto_summary"]["blocked_domains"] == ["example.org"]


def test_group_batch_reload_and_confirm_again_after_conflict(env):
    store = directory(env)
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(env, write=True) as page:
        visit(page, "groups")
        page.get_by_label("选择 测试群 101 · 101").check()
        button(page, "批量设置").click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_label("主动接话", exact=True).select_option("true")
        button(dialog, "预览变更").click()
        env.router.autoreply.update(101, {"cooldown": 239})
        original = submit(page, env, "确认应用到 1 个群")
        expect(dialog.get_by_role("alert")).to_contain_text("已在别处修改")
        assert not store.auto.config(101)["enabled"]
        button(dialog, "刷新设置，保留修改").click()
        expect(dialog.get_by_text("当前 239 秒", exact=False)).to_be_visible()
        expect(dialog.get_by_label("主动接话", exact=True)).to_have_value("true")
        button(dialog, "预览变更").click()
        repeated = submit(page, env, "确认应用到 1 个群")
        expect(dialog).to_have_count(0)
        expect(page.get_by_role("status").filter(has_text="已更新 1 个群")).to_be_visible()
        assert repeated["id"] != original["id"]
        assert repeated["params"]["revision"] != original["params"]["revision"]
        assert store.auto.config(101)["enabled"] and store.auto.config(101)["cooldown"] == 239
        assert not store.auto.config(102)["enabled"]


def test_group_batch_read_only_preview_and_cancel(env):
    directory(env)
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(env, write={"stickers"}) as page:
        visit(page, "groups")
        page.get_by_label("全选已授权群").check()
        for _ in range(2):
            button(page, "批量设置").click()
            dialog = page.get_by_role("dialog")
            expect(dialog.get_by_label("主动接话", exact=True)).to_have_value("")
            dialog.get_by_label("主动接话", exact=True).select_option("false")
            expect(button(dialog, "预览变更")).to_be_disabled()
            dialog.get_by_label("主动接话", exact=True).select_option("true")
            button(dialog, "预览变更").click()
            expect(button(dialog, "确认应用到 2 个群")).to_be_disabled()
            page.keyboard.press("Escape")
            expect(dialog).to_have_count(0)
        assert env.store.recent() == []
