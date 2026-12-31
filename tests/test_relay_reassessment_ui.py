"""Read-only rating comparison in both consoles with mock results and local owner sessions."""

import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from test_admin_management import env as env
from test_console_ui import console_page
from test_relay_ui import console


@pytest.mark.parametrize("legacy", [False, True], ids=["react", "legacy"])
@pytest.mark.parametrize("width", [375, 1360])
def test_rating_comparison(env, legacy, width):
    pw = pytest.importorskip("playwright.sync_api")
    api = ("" if legacy else "/console") + "/api/workspace/relay/"
    batch = dict(
        id="sample",
        started_at=1800000000,
        window_start=1799913600,
        window_end=1800000000,
        status="running",
        total=31,
        completed=29,
        recommended=1,
        failed=1,
        skipped=2,
    )
    old = dict(category="屎", score=0, reason="原评分 <b>原文</b>", review_status="")
    new = dict(category="涩图", score=88, reason="新版判断画面出色", review_status="")
    entry = dict(
        id="1",
        gid="103",
        at=1799999900,
        kind="forward",
        archived=True,
        nodes=[dict(speaker="群友 A", text="打包记录正文", images=["sketch"])],
        old_reason="曾被当作反应表情",
        old_intake=dict(old, is_reaction=True, reaction_check="confirmed"),
        old_outbound=dict(old, score=92, reaction_check=""),
        new_intake=dict(new, reaction_check="disputed"),
        new_outbound=dict(new, score=85, recommend=True, is_reaction=False, reaction_check="unavailable"),
        status="completed",
        reason="达到入选门槛",
        recommended=True,
        attempts=0,
        next_attempt_at=0,
    )
    pending = dict(
        entry,
        id="2",
        archived=False,
        old_reason="审核状态待核",
        old_intake=None,
        old_outbound=dict(old, review_status="pending", reaction_check="standalone"),
        new_outbound=None,
        status="pending_outbound",
        reason="",
        recommended=False,
        attempts=1,
        next_attempt_at=1800000100,
    )
    requests, writes = [], []

    def compare(route):
        url = urlsplit(route.request.url)
        params = parse_qs(url.query)
        assert url.path == api + "reassessment" and route.request.method == "GET"
        assert params["limit"] == ["30"]
        offset, recommended = int(params["offset"][0]), params["recommended"][0]
        requests.append((offset, recommended))
        items = [entry] if recommended == "true" else [entry, pending]
        if offset:
            items = [dict(pending, id="31", status="failed", reason="模拟失败")]
        return route.fulfill(json=dict(batch=batch, total=1 if recommended == "true" else 31, items=items))

    def picture(route):
        assert urlsplit(route.request.url).path == api + "image/103/sketch"
        return route.fulfill(
            content_type="image/svg+xml",
            body='<svg xmlns="http://www.w3.org/2000/svg" width="160" height="98">'
            '<rect width="160" height="98" fill="#6284ae"/></svg>',
        )

    with console(env, width) if legacy else console_page(env, width) as session:
        page = session[0] if legacy else session
        if not legacy:
            page.clock.install()
        page.route("**/relay/reassessment?*", compare)
        page.route("**/relay/image/103/sketch", picture)
        page.on("request", lambda req: writes.append(req.url) if req.method != "GET" else None)
        page.evaluate(
            "hash => location.hash = hash", "#groups/relay/library" if legacy else "#/relay/library"
        )
        link = page.get_by_role("link", name="新旧评分对比", exact=True)
        link.wait_for()
        assert not requests
        link.click()
        bar = page.get_by_label("重评进度")
        pw.expect(bar).to_have_attribute("value", "29")
        pw.expect(page.get_by_text("最近 24 小时", exact=False)).to_contain_text("北京时间")
        rows = page.locator("article").filter(has=page.get_by_role("button", name="预览素材"))
        pw.expect(rows).to_have_count(2)
        for text in (
            "原记录已归档",
            "Qwen 独立复核 · 两次均判为纯表情",
            "Qwen 独立复核 · 两次判断不一致，待核",
            "Qwen 独立复核未完成，待核",
            "未进行额外复核",
            "新版会入选",
            "曾被当作反应表情",
            "屎 · 0",
            "涩图 · 88",
            "原评分 <b>原文</b>",
            "新版判断画面出色",
            "+88",
            "-7",
        ):
            pw.expect(rows.first).to_contain_text(text)
        pw.expect(rows.first.locator("b").filter(has_text="原文")).to_have_count(0)
        pw.expect(rows.first.get_by_text("已归档", exact=True)).to_have_count(0)
        pw.expect(rows.first.get_by_text("纯反应表情", exact=True)).to_have_count(1)
        pw.expect(rows.first.get_by_text("旧", exact=True).first.locator("..")).to_contain_text("纯反应表情")
        pw.expect(rows.last).not_to_contain_text("原记录已归档")
        pw.expect(rows.last).not_to_contain_text("纯反应表情")
        pw.expect(rows.last).to_contain_text("等待复评")
        pw.expect(rows.last).to_contain_text("Qwen 独立复核 · 有独立内容")
        pw.expect(rows.last).to_contain_text("屎 · —")
        pw.expect(rows.last).not_to_contain_text("屎 · 0")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert rows.evaluate_all("rows=>rows.every(r=>r.scrollWidth<=r.clientWidth)")
        if folder := os.getenv("KURISU_RELAY_SCREENSHOTS"):
            page.screenshot(path=Path(folder) / f"comparison-{legacy}-{width}.png", animations="disabled")
        pending.update(
            status="completed",
            old_outbound=dict(old, is_reaction=True),
            new_intake=dict(old, is_reaction=True),
            new_outbound=dict(old, is_reaction=True, recommend=False),
        )
        batch.update(completed=31, status="completed")
        page.clock.fast_forward(6000)
        pw.expect(bar).to_have_attribute("value", "31")
        pw.expect(rows.last).to_contain_text("新版未入选")
        pw.expect(rows.last).not_to_contain_text("原记录已归档")
        pw.expect(rows.last.get_by_text("纯反应表情", exact=True)).to_have_count(3)
        pw.expect(rows.last.get_by_text("旧", exact=True).first.locator("..")).not_to_contain_text(
            "纯反应表情"
        )
        page.clock.fast_forward(6000)
        assert requests == [(0, "false"), (0, "false")]
        rows.first.get_by_role("button", name="预览素材").click()
        dialog = page.locator("dialog[open]")
        pw.expect(dialog).to_contain_text("打包记录正文")
        pw.expect(dialog.get_by_role("img")).to_be_visible()
        dialog.get_by_role("button", name="关闭").click()
        page.get_by_role("button", name="下一页").click()
        pw.expect(rows.first).to_contain_text("模拟失败")
        page.get_by_label("只看原来被拦、新版推荐").check()
        pw.expect(rows.first).to_contain_text("新版会入选")
        pw.expect(rows).to_have_count(1)
        assert requests[-2:] == [(30, "false"), (0, "true")]
        assert not writes
        for action in (
            "预览发送",
            "确认发送",
            "重新评分",
            "批准发送",
            "补发未发素材",
            "改为屎",
            "改为涩图",
            "是纯表情，归档",
        ):
            pw.expect(page.get_by_role("button", name=action)).to_have_count(0)
