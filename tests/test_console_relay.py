"""Exercise the React relay library with real owner routes and an isolated local cache."""

import io
import time
from contextlib import closing
from uuid import UUID

import pytest
from PIL import Image, ImageDraw

from packages.core.relay import RelayStore
from packages.core.relay_art import ART_STANDARD, ILLUSTRATION_STANDARD
from test_admin_management import ORIGIN, env as env
from test_admin_workspace import directory
from test_console_ui import console_page
from test_relay_admin import operation


def seed_relay(env):
    directory(env)
    relay = RelayStore(env.s, env.db)
    relay.action(
        "source", operation(gid="103", rev=0, enabled=True, models=True, images=True, confirmed=True)
    )
    cfg = env.db.get_state("relay", relay.key)
    cfg["blind"]["model"] = "qwen"
    env.db.set_state("relay", relay.key, cfg)
    relay.action(
        "rule",
        operation(
            confirmed=True,
            rule={
                "id": "",
                "rev": 0,
                "enabled": True,
                "name": "离线审核",
                "sources": ["103"],
                "targets": ["101"],
                "model": "qwen",
                "gpt_images": False,
                "outbound_model": "manual",
            },
        ),
    )
    now = time.time()
    for idx in range(16):
        image = Image.new("RGB", (144, 96), (30 + idx * 10, 97, 134))
        drawing = ImageDraw.Draw(image)
        drawing.ellipse((66, 10, 103, 47), fill=(245, 214, 183))
        drawing.polygon([(0, 57), (37, 28), (144, 90), (144, 96), (0, 96)], fill=(93, 165, 197))
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        key = "img" + str(idx)
        item = dict(
            gid="103",
            mid=str(50 + idx),
            uid="207",
            name="测试用户",
            kind="image",
            at=now - 120 - idx,
            reply="",
            historical=False,
            incomplete=False,
            nodes=[dict(speaker="A", text="", images=[key])],
        )
        assert (
            relay.cache.save(
                item, {key: (buf.getvalue(), "image/png", "0" * 16)}, lambda: True, enqueue_intake=True
            )
            == "saved"
        )
    rows = relay.items()["items"]
    for i, item in enumerate(rows):
        key = item["id"]
        relay.cache.save_assessment(
            key,
            "103",
            dict(
                model="qwen",
                category="聊天截图",
                description=f"候选素材 {i}",
                score=90 - i,
                art_score=0,
                reason="前文与截图相关",
                stage="intake",
                samples=(
                    {"total": 5, "positions": [1, 5], "input_level": 2, "max_side": 320}
                    if i == 0 else
                    {"total": 2, "positions": [1, 2], "input_level": 1, "max_side": 384, "preflight": True}
                ),
            ),
            views=2,
        )
        relay.cache.save_assessment(
            key,
            "103",
            dict(
                model="gpt",
                category="聊天截图",
                score=i * 5,
                reason="复评时缺少讨论",
                stage="outbound",
            ),
        )
        relay.cache.update_job(item["queue"]["id"], status="intake_done")
    relay.cache.update_job(
        rows[0]["queue"]["id"],
        status="model_unavailable",
        attempts=3,
        last_error_code="generation_timeout",
        skip_reason="等待重试",
        error="生成超时",
    )
    assert relay.cache.attach_context(
        rows[0],
        dict(
            author="群友 A",
            before=[dict(mid="915", speaker="群友 B", text="截图前的关联内容")],
            after=[dict(mid="916", speaker="群友 C", text="截图后的关联内容")],
        ),
    )
    rule = relay.view()["rules"][0]
    relay.cache.upsert_candidate(rows[1]["id"], "103", rule["id"], status="waiting_manual")
    return relay


def test_relay_console_readonly_and_density(env):
    pw = pytest.importorskip("playwright.sync_api")
    relay = seed_relay(env)
    writes = []
    with closing(env.db.connect()) as conn:
        before = conn.execute("SELECT count(*) FROM relay_requests").fetchone()[0]
    with console_page(env) as p:
        p.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
        p.goto(ORIGIN + "/console/#/relay")
        table = p.get_by_role("table", name="素材列表")
        rows = table.locator("tbody tr")
        pw.expect(rows).to_have_count(16)
        p.wait_for_function("""Array.from(document.querySelectorAll('tbody tr img')).slice(0,5)
            .every(i => i.complete && i.naturalWidth === 144)""")
        assert rows.nth(4).evaluate("""r => r.getBoundingClientRect().bottom <= Math.min(innerHeight,
            r.closest("table").parentElement.getBoundingClientRect().bottom)""")
        assert table.evaluate("t => t.scrollWidth <= t.parentElement.clientWidth")
        pw.expect(rows.first.locator("td").nth(3)).to_contain_text("屎")
        pw.expect(rows.first).not_to_contain_text("聊天截图")
        pw.expect(rows.first.locator("td").nth(5)).to_have_text("0-90")
        pw.expect(rows.first).to_contain_text("模型不可用")
        detail = p.locator("aside.detail")
        for text in ("截图前的关联内容", "截图后的关联内容", "生成超时", "复评时缺少讨论", "-90"):
            pw.expect(detail).to_contain_text(text)
        pw.expect(detail).to_contain_text("HTTP 413 后已精简输入")
        pw.expect(detail).to_contain_text("抽看 2/5 张原图")
        pw.expect(detail).to_contain_text("预览长边最多 320 px")
        for title in ("人工评分", "重新评分", "重试", "预览发送", "补发未发素材"):
            pw.expect(p.get_by_role("button", name=title, exact=True)).to_be_disabled()
        p.get_by_label("状态与分歧").select_option("high")
        pw.expect(rows).to_have_count(12)
        rows.nth(1).click()
        pw.expect(detail).to_contain_text("前文与截图相关")
        pw.expect(detail).to_contain_text("已按上下文预算精简输入")
        pw.expect(detail).not_to_contain_text("HTTP 413")
        for path, text in [
            ("review", "离线审核"),
            ("reassessment", "暂无重评批次"),
            ("picks", "此分类暂无精选"),
            ("queue", "生成超时"),
            ("deliveries", "暂无投递记录"),
            ("rules", "查看规则"),
            ("sources", "管理授权"),
            ("decisions", "暂无正式筛选记录"),
            ("models", "评分配置"),
            ("compare", "Qwen 均分"),
            ("preferences", "暂无反馈"),
            ("blind", "盲测投票进度"),
            ("overview", "今日处理概览"),
        ]:
            p.evaluate("path => location.hash = '#/relay/' + path", path)
            if path == "blind":
                p.get_by_label(text).wait_for()
            else:
                p.get_by_text(text, exact=False).first.wait_for()
        p.get_by_role("navigation", name="搬屎栏目").get_by_text("素材库").click()
        pw.expect(p.get_by_label("状态与分歧")).to_have_value("high")
        pw.expect(rows.nth(1)).to_have_attribute("aria-selected", "true")
        assert not writes
    with closing(env.db.connect()) as conn:
        assert conn.execute("SELECT count(*) FROM relay_requests").fetchone()[0] == before
    assert relay.items()["items"][0]["queue"]["attempts"] == 3


def test_relay_console_scores_retry_and_review_snapshot(env):
    pw = pytest.importorskip("playwright.sync_api")
    relay = seed_relay(env)
    candidate = relay.review_queue()["items"][0]
    requests = []
    with console_page(env, write={"relay"}) as p:
        p.on("dialog", lambda d: d.accept())
        p.on(
            "request",
            lambda r: (
                requests.append(r.post_data_json) if r.method == "POST" and "/relay/" in r.url else None
            ),
        )
        p.goto(ORIGIN + "/console/#/relay/library")
        p.get_by_role("button", name="人工评分", exact=True).click()
        p.get_by_role("spinbutton", name="人工评分（0–100）").fill("0")
        p.get_by_role("button", name="保存人工评分").click()
        pw.expect(p.locator("tbody tr").first.locator("td").nth(6)).to_have_text("0")
        assert relay.items()["items"][0]["manual_score"] == 0
        p.get_by_role("button", name="重试", exact=True).click()
        pw.expect(p.locator("tbody tr").first).to_contain_text("等待初评")
        p.get_by_role("navigation", name="搬屎栏目").get_by_text("审核").click()
        pw.expect(p.locator("aside.detail")).to_contain_text("屎 · 审美 0 · Qwen 初评 89")
        p.get_by_role("button", name="批准发送").click()
        pw.expect(p.get_by_text("当前没有待人工审核的候选")).to_be_visible()
        assert len(requests) == 3
        assert len({UUID(body["operation_id"]) for body in requests}) == 3
        assert requests[-1]["decision"] == "approve_send"
        for key in ("item_id", "rule_id", "rule_rev", "candidate_version", "targets"):
            assert requests[-1][key] == candidate[key]
        assert relay.review_queue()["total"] == 0
        assert not relay.view()["deliveries"]


def test_relay_console_mobile_preview_does_not_send(env):
    pw = pytest.importorskip("playwright.sync_api")
    relay = seed_relay(env)
    writes = []
    with console_page(env, width=375, write={"relay"}) as p:
        p.on("request", lambda r: writes.append(r.url.split("/")[-1]) if r.method == "POST" else None)
        p.goto(ORIGIN + "/console/#/relay")
        p.get_by_role("button", name="候选素材 0", exact=True).click()
        detail = p.get_by_role("dialog", name="素材详情")
        pw.expect(detail).to_contain_text("截图后的关联内容")
        assert p.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert detail.evaluate("el => el.scrollWidth <= el.clientWidth")
        detail.get_by_role("button", name="预览发送").click()
        select = p.get_by_role("dialog", name="手动发送 · 选择目标群")
        pw.expect(select.get_by_role("button", name="生成预览")).to_be_disabled()
        select.get_by_role("checkbox", name="测试群 101 · 101").check()
        select.get_by_role("button", name="生成预览").click()
        preview = p.get_by_role("dialog", name="核对匿名内容")
        pw.expect(preview).to_contain_text("截图前的关联内容")
        pw.expect(preview.get_by_role("button", name="确认发送")).to_be_enabled()
        preview.get_by_role("button", name="关闭").click()
        detail.get_by_role("button", name="关闭").click()
        p.get_by_role("link", name="管理来源群").click()
        pw.expect(p.get_by_role("button", name="刷新群目录")).to_be_disabled()
        assert writes == ["preview"]
        assert not relay.view()["deliveries"]


def test_relay_console_rule_and_model_controls(env):
    pw = pytest.importorskip("playwright.sync_api")
    relay = seed_relay(env)
    with console_page(env, write={"relay"}) as p:
        p.on("dialog", lambda d: d.accept())
        p.goto(ORIGIN + "/console/#/relay/rules")
        p.get_by_role("button", name="编辑", exact=True).click()
        form = p.get_by_role("dialog", name="编辑规则")
        pw.expect(form.get_by_role("checkbox", name="测试群 101 · 101")).to_be_checked()
        pw.expect(form.get_by_label("精选分类").locator("option")).to_have_text(["屎", "涩图"])
        form.get_by_label("精选分类").select_option("art")
        pw.expect(form.get_by_role("checkbox", name="测试群 101 · 101")).not_to_be_checked()
        pw.expect(form.get_by_role("checkbox", name="保存后启用自动转发")).to_be_disabled()
        form.get_by_role("checkbox", name="测试群 102 · 102").check()
        form.get_by_role("button", name="保存规则").click()
        pw.expect(form).not_to_be_visible()
        rule = relay.view()["rules"][0]
        assert rule["lane"] == "art" and rule["targets"] == ["102"] and not rule["enabled"]
        assert rule["threshold"] == 70 and rule["kinds"] == ["image"]
        p.get_by_role("navigation", name="搬屎栏目").get_by_text("模型").click()
        p.get_by_role("spinbutton", name="GPT 日请求上限").fill("0")
        pw.expect(p.get_by_text("复评模型看不到初评分数和理由", exact=False)).to_be_visible()
        pw.expect(p.get_by_role("checkbox", name="独立复评")).to_have_count(0)
        with p.expect_request("**/api/workspace/relay/v2_settings") as save:
            p.get_by_role("button", name="保存设置").click()
        assert "independent_review" not in save.value.post_data_json["settings"]
        pw.expect(p.get_by_text("V2 模型与额度设置已保存", exact=False)).to_be_visible()
        assert relay.view()["v2"]["gpt_daily_limit"] == 0
        assert not relay.view()["deliveries"]


def test_relay_console_range_keyboard_and_ambiguous_response(env):
    pw = pytest.importorskip("playwright.sync_api")
    relay = seed_relay(env)
    with console_page(env, write={"relay"}) as p:
        p.goto(ORIGIN + "/console/#/relay/library")
        first = p.get_by_role("checkbox", name="选择第 1 条", exact=True)
        first.focus()
        first.press("Space")
        pw.expect(first).to_be_checked()
        pw.expect(first).to_be_focused()
        p.get_by_role("checkbox", name="选择第 4 条", exact=True).click(modifiers=["Shift"])
        pw.expect(p.locator("tbody input:checked")).to_have_count(4)
        p.get_by_role("button", name="取消选择").click()
        feedback = []

        # Commit the first request locally, then simulate a lost acknowledgement.
        def intercept(route):
            body = route.request.post_data_json
            feedback.append(body)
            if len(feedback) == 1:
                relay.action("feedback", body)
                route.fulfill(status=503, json={"detail": "测试回执丢失"})
            else:
                route.fallback()

        p.route("**/api/workspace/relay/feedback", intercept)
        like = p.get_by_role("button", name="喜欢", exact=True)
        like.evaluate("el => {el.click(); el.click()}")
        pw.expect(p.get_by_role("alert")).to_contain_text("操作结果未确认")
        assert len(feedback) == 1
        p.get_by_role("button", name="刷新状态").click()
        pw.expect(p.locator("aside.detail")).to_contain_text("人工反馈")
        like.click()
        pw.expect(p.get_by_text("已记录主人反馈", exact=False)).to_be_visible()
        assert len(feedback) == 2 and feedback[0] == feedback[1]
        assert len(relay.items()["items"][0]["feedback"]) == 1


def test_relay_console_art_scope_and_manual_ratings(env):
    pw = pytest.importorskip("playwright.sync_api")
    relay = seed_relay(env)
    current = relay.view()["rules"][0]
    relay.action(
        "rule",
        operation(
            confirmed=True,
            rule=dict(
                current,
                lane="art",
                enabled=False,
                standard="只选二次元插画，按画面质量、构图和创意评分，不要求有笑点。排除聊天截图和表情包。",
                threshold=83,
                intake_threshold=62,
                delay=130,
                hourly=3,
                kinds=["image"],
            ),
        ),
    )
    previous = relay.view()["rules"][0]
    item = relay.items()["items"][0]
    relay.cache.save_assessment(
        item["id"],
        item["gid"],
        dict(
            model="qwen",
            stage="intake",
            category="公开成人写真",
            primary_category="写真",
            score=81,
            art_score=87,
            reason="审阅样例",
        ),
        origin="manual",
    )
    with console_page(env, write={"relay"}) as p:
        p.goto(ORIGIN + "/console/#/relay/rules")
        edit = p.get_by_role("button", name="编辑", exact=True)
        edit.click()
        form = p.get_by_role("dialog", name="编辑规则")
        portraits = form.get_by_label("同时接收成人 Cosplay")
        albums = form.get_by_label("允许合并转发中的单图或多图")
        text = form.get_by_label("自然语言筛选标准")
        pw.expect(text).to_have_value(ILLUSTRATION_STANDARD)
        pw.expect(portraits).not_to_be_checked()
        pw.expect(albums).to_be_disabled()
        portraits.check()
        standard = text.input_value()
        assert standard == ART_STANDARD
        albums.check()
        form.get_by_role("button", name="保存规则").click()
        pw.expect(form).not_to_be_visible()
        saved = relay.view()["rules"][0]
        assert saved["art_portraits"] and saved["art_albums"]
        assert saved["kinds"] == ["image", "forward"] and saved["standard"] == standard
        for key in ("sources", "targets", "threshold", "intake_threshold", "delay", "hourly", "enabled"):
            assert saved[key] == previous[key]
        edit.click()
        pw.expect(albums).to_be_checked()
        text.fill("自定义构图标准")
        portraits.uncheck()
        pw.expect(text).to_have_value("自定义构图标准")
        pw.expect(albums).to_be_disabled()
        pw.expect(albums).not_to_be_checked()
        form.get_by_role("button", name="保存规则").click()
        pw.expect(form).not_to_be_visible()
        saved = relay.view()["rules"][0]
        assert not saved["art_portraits"] and not saved["art_albums"]
        assert saved["kinds"] == ["image"] and saved["standard"] == "自定义构图标准"
        p.get_by_role("navigation", name="搬屎栏目").get_by_text("素材库").click()
        p.get_by_role("button", name="更多", exact=True).click()
        p.get_by_label("初评来源").select_option("manual")
        rows = p.locator("tbody tr")
        pw.expect(rows).to_have_count(1)
        pw.expect(rows.first).to_contain_text("审美 87")
        pw.expect(p.locator("aside.detail")).to_contain_text("人工重评仅供审阅，不会自动投递")
        categories = p.get_by_label("评分分类")
        pw.expect(categories.locator("option")).to_have_text(["全部分类", "屎", "涩图"])
        categories.select_option("屎")
        pw.expect(rows).to_have_count(0)
        categories.select_option("涩图")
        pw.expect(rows).to_have_count(1)
        pw.expect(rows.first).to_contain_text("涩图")
        pw.expect(rows.first).not_to_contain_text("公开成人写真")
        p.get_by_role("button", name="修正分类").click()
        correction = p.get_by_label("正确分类")
        pw.expect(correction.locator("option")).to_have_text(["屎", "涩图"])
        pw.expect(correction).to_have_value("涩图")
        correction.select_option("屎")
        with p.expect_request("**/api/workspace/relay/feedback") as request:
            p.get_by_role("button", name="保存修正分类").click()
        assert request.value.post_data_json["corrected_category"] == "屎"
        pw.expect(correction).not_to_be_visible()
        assert not relay.view()["deliveries"]


def test_relay_console_art_picks_require_album_tag_and_current_scope(env):
    pw = pytest.importorskip("playwright.sync_api")
    relay = seed_relay(env)
    state = relay.view()
    rule = state["rules"][0]
    rule.update(lane="art", art_portraits=True, art_albums=True, kinds=["image", "forward"])
    album = dict(relay.items()["items"][0], kind="forward", art_album=True)
    pick = dict(
        id="album",
        lane="art",
        rule_id=rule["id"],
        rule=rule["name"],
        category="成人Cosplay",
        items=[album],
        ids=[album["id"]],
        status="trial",
        at=album["at"],
    )
    state["picks"] = [
        pick,
        dict(pick, id="conversation", items=[dict(album, art_album=False)], category="普通对话"),
        dict(pick, id="old", rule_id="missing", category="已移除规则的图集"),
        dict(pick, id="uncertain", category="写真待核"),
        dict(pick, id="hold", category="涩图", review_status="pending", is_portrait=True),
        dict(pick, id="no-auth", category="涩图", is_portrait=True, items=[dict(album, kind="image")], rule_id="gone"),
    ]
    with console_page(env, width=375, write={"relay"}) as p:
        p.route("**/api/workspace/relay", lambda route: route.fulfill(json=state))
        p.goto(ORIGIN + "/console/#/relay/picks")
        p.get_by_role("button", name="涩图", exact=True).click()
        pw.expect(p.get_by_text("打包图集", exact=True)).to_have_count(1)
        pw.expect(p.get_by_role("button", name="预览发送")).to_be_enabled()
        pw.expect(p.get_by_text("普通对话")).to_have_count(0)
        pw.expect(p.get_by_text("已移除规则的图集")).to_have_count(0)
        pw.expect(p.get_by_text("写真待核")).to_have_count(0)
        assert p.evaluate("document.documentElement.scrollWidth <= innerWidth")
        rule["art_albums"] = False
        p.get_by_role("button", name="刷新状态").click()
        pw.expect(p.get_by_text("此分类暂无精选")).to_be_visible()
        pw.expect(p.get_by_role("button", name="预览发送")).to_have_count(0)


def test_relay_console_pending_and_skipped_do_not_imply_zero(env):
    pw = pytest.importorskip("playwright.sync_api")
    relay = seed_relay(env)
    reason = "无法核实公开来源"
    items = relay.items()["items"]
    for item, category, status, message in [
        (items[0], "公开成人写真", "pending", reason),
        (items[1], "涩图", "pending", "无法核实人物年龄，暂不适宜分享"),
        (items[2], "怪图", "skipped", "缺乏分享价值"),
    ]:
        relay.cache.save_assessment(
            item["id"], item["gid"], dict(model="qwen", stage="intake", category=category, score=85)
        )
        relay.cache.save_assessment(
            item["id"],
            item["gid"],
            dict(
                model="gpt", stage="outbound", category="写真待核" if status == "pending" else "屎",
                score=0, review_status=status, reason=message,
            ),
        )
        relay.cache.update_job(
            item["queue"]["id"], status="category_mismatch" if status == "pending" else "skipped",
            skip_reason="分类不匹配" if status == "pending" else message,
        )
    writes = []
    with console_page(env, write={"relay"}) as p:
        p.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
        p.goto(ORIGIN + "/console/#/relay/library")
        rows = p.get_by_role("table", name="素材列表").locator("tbody tr")
        review = p.get_by_label("复评状态")
        review.select_option("pending")
        pw.expect(rows).to_have_count(2)
        first = rows.first
        pw.expect(first.locator("td").nth(3)).to_have_text("涩图")
        pw.expect(first.locator("td").nth(4)).to_have_text("85")
        pw.expect(first.locator("td").nth(5)).to_have_text("—")
        detail = p.locator("aside.detail")
        for target in (first, detail):
            for text in ("涩图", "待核", reason):
                pw.expect(target).to_contain_text(text)
            for text in ("-85", "分类不匹配", "写真待核", "公开成人写真"):
                pw.expect(target).not_to_contain_text(text)
        pw.expect(detail).to_contain_text("复评 —")
        pw.expect(detail.get_by_role("button", name="预览发送")).to_be_disabled()
        p.get_by_role("checkbox", name="选择第 1 条", exact=True).check()
        buttons = p.get_by_role("button", name="预览发送")
        pw.expect(buttons).to_have_count(2)
        pw.expect(buttons.first).to_be_disabled()
        review.select_option("skipped")
        pw.expect(first).to_contain_text("缺乏分享价值")
        pw.expect(first).to_contain_text("屎")
        pw.expect(first).to_contain_text("已跳过")
        pw.expect(first.locator("td").nth(5)).to_have_text("0-85")
        pw.expect(detail).to_contain_text("复评 0")
        pw.expect(detail).to_contain_text("分歧 -85")
        pw.expect(detail.get_by_role("button", name="预览发送")).to_be_disabled()
        p.evaluate("location.hash = '#/relay/queue'")
        job = p.locator(".field-row").filter(has_text=reason)
        pw.expect(job).to_contain_text("涩图")
        pw.expect(job.get_by_text("待核", exact=True)).to_have_count(1)
        pw.expect(job).not_to_contain_text("分类不匹配")
        p.set_viewport_size({"width": 375, "height": 820})
        p.goto(ORIGIN + "/console/#/relay/library")
        p.reload()
        pw.expect(rows.nth(1)).to_be_in_viewport()
        for row, message in [(rows.first, reason), (rows.nth(1), "无法核实人物年龄，暂不适宜分享")]:
            pw.expect(row).to_contain_text("待核")
            pw.expect(row).to_contain_text("涩图")
            assert row.get_by_text(message, exact=True).evaluate("el => el.scrollHeight <= el.clientHeight")
        assert not writes


@pytest.mark.parametrize("category", ["屎", "涩图"])
def test_relay_console_mixed_forward_preview(env, category):
    pw = pytest.importorskip("playwright.sync_api")
    relay = seed_relay(env)
    blobs = {}
    for i in range(2):
        buff = io.BytesIO()
        Image.new("RGB", (96, 112), (76, i * 100, 165)).save(buff, format="PNG")
        blobs[f"photo{i}"] = (buff.getvalue(), "image/png", str(i + 1) * 16)
    item = dict(
        gid="103", mid="9001", uid="207", name="测试用户", kind="forward",
        at=time.time() - 2, reply="", historical=False, incomplete=False,
        nodes=[
            dict(speaker="A", text="打包附言", images=["photo0"]),
            dict(speaker="B", text="第二段聊天", images=["photo1"]),
        ],
    )
    assert relay.cache.save(item, blobs, lambda: True) == "saved"
    key = relay.items()["items"][0]["id"]
    assert relay.cache.save_assessment(
        key, "103", dict(model="qwen", category=category, reason="本地预览", score=90, stage="intake"),
    )
    hint = "仅发全部原图" if category == "涩图" else "匿名整包发送"
    with console_page(env, write={"relay"}) as p:
        p.goto(ORIGIN + "/console/#/relay/library")
        detail = p.locator("aside.detail")
        pw.expect(detail).to_contain_text(hint)
        pw.expect(detail).to_contain_text("打包附言")
        detail.get_by_role("button", name="预览发送").click()
        select = p.get_by_role("dialog", name="手动发送 · 选择目标群")
        pw.expect(select).to_contain_text(hint)
        select.get_by_role("checkbox", name="测试群 101 · 101").check()
        select.get_by_role("button", name="生成预览").click()
        preview = p.get_by_role("dialog", name="核对匿名内容")
        pw.expect(preview).to_contain_text(hint)
        pw.expect(preview.get_by_role("img")).to_have_count(2)
        if category == "涩图":
            pw.expect(preview).not_to_contain_text("打包附言")
            pw.expect(preview).not_to_contain_text("第二段聊天")
        else:
            pw.expect(preview).to_contain_text("群友 A")
            pw.expect(preview).to_contain_text("第二段聊天")
        preview.get_by_role("button", name="关闭").click()
        assert not relay.view()["deliveries"]
