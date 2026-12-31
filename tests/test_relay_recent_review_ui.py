"""Recent owner feedback in both consoles, using a temporary login and intercepted relay traffic."""

from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest

from test_admin_management import env as env
from test_console_ui import console_page
from test_relay_ui import console


def recent_entry(index):
    old = dict(category="屎", score=0, reason="原评分 <b>原文</b>", review_status="")
    return dict(
        id=str(index),
        gid="103",
        at=1800000000 - index,
        kind="forward",
        archived=False,
        sent=index == 1,
        nodes=[dict(speaker="成员 A", text="匿名打包记录", images=[])],
        old_intake=old,
        old_outbound=None,
        old_reason="历史判断",
        new_intake=dict(old, score=82, reason="新版理由"),
        new_outbound=dict(old, score=90, reason="复评理由", recommend=True),
        status="completed",
        reason=f"本次结论 {index} 号",
        recommended=index % 2 == 1,
        attempts=0,
        next_attempt_at=0,
        reviewed=False,
        signal="",
        manual_score=None,
    )


def mock_review(page, legacy, items):
    prefix = ("" if legacy else "/console") + "/api/workspace/relay/"
    reads, writes = [], []

    def route(r):
        req = r.request
        url = urlsplit(req.url)
        assert url.path.startswith(prefix)
        if req.method != "GET":
            assert url.path == prefix + "feedback" and req.method == "POST" and req.headers["x-csrf-token"]
            payload = req.post_data_json
            writes.append(payload)
            item = next(row for row in items if row["id"] == payload["item_id"])
            item["reviewed"] = True
            if payload["signal"] == "manual_score":
                item["manual_score"] = payload["manual_score"]
            else:
                item["signal"] = payload["signal"]
            return r.fulfill(json={"message": "已保存"})
        if url.path == prefix + "review-queue":
            reads.append("queue")
            return r.fulfill(json=dict(total=0, items=[]))
        assert url.path == prefix + "recent-review"
        params = parse_qs(url.query)
        assert params["limit"] == ["20"]
        offset = int(params["offset"][0])
        recommended, unrated = params["recommended"][0], params["unrated"][0]
        reads.append((offset, recommended, unrated))
        if items is None:
            return r.fulfill(json=dict(batch=None, total=0, items=[]))
        completed = sum(i["status"] == "completed" for i in items)
        batch = dict(
            id="recent-frozen",
            status="running" if completed < len(items) else "completed",
            total=len(items),
            completed=completed,
            reviewed=sum(i["reviewed"] for i in items),
            recommended=sum(i["recommended"] for i in items),
            started_at=1800000000,
            include_archived=False,
            skipped=0,
            failed=0,
        )
        matched = [
            i
            for i in items
            if (recommended == "false" or i["recommended"]) and (unrated == "false" or not i["reviewed"])
        ]
        return r.fulfill(json=dict(batch=batch, total=len(matched), items=matched[offset : offset + 20]))

    page.route("**/api/workspace/relay/**", route)
    page.evaluate("hash => location.hash = hash", "#groups/relay/review" if legacy else "#/relay/review")
    return reads, writes


@pytest.mark.parametrize("legacy", [False, True], ids=["react", "legacy"])
@pytest.mark.parametrize("width", [375, 1360])
def test_recent_owner_review(env, legacy, width):
    pw = pytest.importorskip("playwright.sync_api")
    items = [recent_entry(i) for i in range(1, 25)]
    items[1].update(status="pending_outbound", new_outbound=None)
    items[2].update(signal="top_tier", manual_score=100)
    items[3].update(new_outbound=dict(items[3]["new_outbound"], review_status="pending"))
    with console(env, width) if legacy else console_page(env, width, write={"relay"}) as session:
        page = session[0] if legacy else session
        if not legacy:
            page.clock.install()
        reads, writes = mock_review(page, legacy, items)
        rows = page.locator("article").filter(has=page.get_by_role("button", name="预览素材"))
        recent = page.get_by_role("button", name="最近重审", exact=True)
        bar = page.get_by_label("重审进度")
        mine = page.get_by_label("我的审阅进度")
        pw.expect(recent).to_have_attribute("aria-pressed", "true")
        pw.expect(bar).to_have_attribute("value", "23")
        pw.expect(mine).to_have_attribute("value", "0")
        pw.expect(rows).to_have_count(20)
        assert reads[0] == (0, "false", "false") and "queue" not in reads
        for text in (
            "曾发送",
            "重审推荐",
            "原评分 <b>原文</b>",
            "屎 · 0",
            "屎 · 82",
            "历史判断",
            "新版理由",
        ):
            pw.expect(rows.first).to_contain_text(text)
        pw.expect(rows.first.locator("b").filter(has_text="原文")).to_have_count(0)
        pw.expect(rows.nth(1)).to_contain_text("无发送记录")
        pw.expect(rows.nth(1)).to_contain_text("等待复评")
        pw.expect(rows.nth(1).get_by_role("button")).to_have_count(1)
        pw.expect(rows.nth(2)).to_contain_text("顶级好屎")
        pw.expect(rows.nth(2)).to_contain_text("人工分 · 100")
        pw.expect(rows.nth(2)).to_contain_text("本轮未审")
        pw.expect(rows.nth(3)).to_contain_text("待核")
        pw.expect(rows.nth(3)).not_to_contain_text("屎 · 90")
        for action in ("批准发送", "预览发送", "重新评分", "全局排除", "拒绝本规则"):
            pw.expect(page.get_by_role("button", name=action)).to_have_count(0)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert rows.evaluate_all("rows => rows.every(r => r.scrollWidth <= r.clientWidth)")
        rows.first.get_by_role("button", name="预览素材").click()
        dialog = page.locator("dialog[open]")
        pw.expect(dialog).to_contain_text("匿名打包记录")
        dialog.get_by_role("button", name="关闭").click()

        rows.first.get_by_role("button", name="人工评分").click()
        score = dialog.get_by_role("spinbutton")
        save = dialog.get_by_role("button", name="保存评分")
        for val in ("", "101", "-1", "1.2"):
            score.fill(val)
            save.click()
            pw.expect(dialog).to_be_visible()
        score.fill("0")
        page.clock.fast_forward(6000)
        pw.expect(score).to_have_value("0")
        assert not writes
        dialog.get_by_role("button", name="关闭").click()
        items[1]["status"] = "completed"
        page.clock.fast_forward(6000)
        pw.expect(bar).to_have_attribute("value", "24")
        rows.first.get_by_role("button", name="人工评分").click()
        score.fill("0")
        save.click()
        pw.expect(mine).to_have_attribute("value", "1")
        pw.expect(rows.first).to_contain_text("人工分 · 0")
        pw.expect(rows.first).to_contain_text("本轮已审")
        page.get_by_role("button", name="下一页", exact=True).click()
        pw.expect(rows.first).to_contain_text("本次结论 21 号")
        page.get_by_label("只看未审").check()
        pw.expect(rows.first).to_contain_text("本次结论 2 号")
        page.get_by_label("只看推荐").check()
        pw.expect(rows.first).to_contain_text("本次结论 3 号")
        assert reads[-3:] == [(20, "false", "false"), (0, "false", "true"), (0, "true", "true")]
        for action, expected in [("喜欢", 5), ("不喜欢", 7)]:
            rows.first.get_by_role("button", name=action, exact=True).click()
            pw.expect(rows.first).to_contain_text(f"本次结论 {expected} 号")
        pw.expect(mine).to_have_attribute("value", "3")
        assert len({UUID(body.pop("operation_id")) for body in writes}) == 3
        assert writes == [
            dict(item_id="1", signal="manual_score", manual_score=0, recent_batch="recent-frozen"),
            dict(item_id="3", signal="like", recent_batch="recent-frozen"),
            dict(item_id="5", signal="dislike", recent_batch="recent-frozen"),
        ]
        page.get_by_role("button", name="原待审核队列").click()
        page.get_by_text("当前没有待人工审核的候选").wait_for()
        assert reads[-1] == "queue"
        pw.expect(rows).to_have_count(0)
        recent.click()
        pw.expect(rows.first).to_contain_text("本次结论 7 号")
        # Removing the sole unrated item from page 2 must return to the remaining 20.
        page.get_by_label("只看推荐").uncheck()
        pw.expect(rows.first).to_contain_text("本次结论 2 号")
        page.get_by_role("button", name="继续下一页").click()
        pw.expect(rows.first).to_contain_text("本次结论 24 号")
        rows.first.get_by_role("button", name="喜欢", exact=True).click()
        pw.expect(rows).to_have_count(20)
        pw.expect(mine).to_have_attribute("value", "4")
        assert reads[-2:] == [(20, "false", "true"), (0, "false", "true")]
        assert len(writes) == 4 and writes[-1]["item_id"] == "24"


@pytest.mark.parametrize("legacy", [False, True], ids=["react", "legacy"])
def test_no_recent_batch_preserves_review_queue(env, legacy):
    with console(env, 375) if legacy else console_page(env, 375) as session:
        page = session[0] if legacy else session
        reads, writes = mock_review(page, legacy, None)
        page.get_by_text("当前没有待人工审核的候选").wait_for()
        assert not page.get_by_role("button", name="最近重审").count()
        assert reads == [(0, "false", "false"), "queue"] and not writes


def test_recent_review_read_only(env):
    pw = pytest.importorskip("playwright.sync_api")
    with console_page(env, 375) as page:
        _, writes = mock_review(page, False, [recent_entry(1)])
        for name in ("喜欢", "不喜欢", "人工评分"):
            pw.expect(page.get_by_role("button", name=name, exact=True)).to_be_disabled()
        assert not writes


@pytest.mark.parametrize("legacy", [False, True], ids=["react", "legacy"])
def test_real_completed_review_vote_never_creates_a_message(env, legacy):
    from contextlib import closing
    from packages.core.relay_reassessment import (
        comparison_view,
        lease_comparison,
        start_recent_review,
        update_comparison,
    )
    from packages.core.relay_v2 import default_v2_config
    from test_relay_correction_ui import seed_gif
    from test_relay_two_routes import first, second

    pw = pytest.importorskip("playwright.sync_api")
    relay, key = seed_gif(env)
    cfg = env.db.get_state("relay", relay.key)
    cfg["v2"] = dict(default_v2_config(), enabled=True)
    cfg["blind"] = dict(model="qwen")
    env.db.set_state("relay", relay.key, cfg)
    from test_relay_admin import operation

    relay.action(
        "rule",
        operation(
            confirmed=True,
            rule=dict(
                name="测试",
                sources=["103"],
                targets=["101"],
                model="qwen",
                outbound_model="qwen",
                gpt_images=False,
                lane="fun",
                threshold=75,
                intake_threshold=50,
                rev=0,
                enabled=True,
                delay=60,
                hourly=6,
                standard="可分享的素材",
                start="00:00",
                end="00:00",
                domains=[],
                repeats=0,
            ),
        ),
    )
    assert start_recent_review(relay, "recent-browser")
    [job] = lease_comparison(relay.cache, 1)
    assert update_comparison(
        relay.cache,
        job,
        status="completed",
        recommended=1,
        new_intake=first("屎", share_score=89),
        new_outbound=second("fun", score=83),
    )
    with console(env, 375) if legacy else console_page(env, 1360, write={"relay"}) as session:
        page = session[0] if legacy else session
        page.evaluate("hash=>location.hash=hash", "#groups/relay/review" if legacy else "#/relay/review")
        mine = page.get_by_label("我的审阅进度")
        pw.expect(mine).to_have_attribute("value", "0")
        page.get_by_role("button", name="不喜欢", exact=True).click()
        pw.expect(mine).to_have_attribute("value", "1")
        page.get_by_role("button", name="人工评分", exact=True).click()
        score = page.locator("dialog[open] input[type=number]")
        score.fill("0")
        page.get_by_role("button", name="保存评分", exact=True).click()
        pw.expect(page.locator("dialog[open]")).to_have_count(0)
        pw.expect(page.get_by_text("人工分 · 0", exact=True)).to_be_visible()
        assert not page.get_by_role("button", name="批准发送").count()
    [row] = comparison_view(relay, recent=True)["items"]
    assert row["signal"] == "dislike" and row["manual_score"] == 0 and row["sent"] and row["reviewed"]
    assert relay.cache.latest_assessment(key, "intake")["score"] == 82
    assert not comparison_view(relay, recent=True, unrated=True)["total"]
    with closing(env.db.connect()) as c:
        assert [tuple(r) for r in c.execute("select dedupe_key,status from outbox")] == [
            ("relay:testgif", "sent")
        ]
