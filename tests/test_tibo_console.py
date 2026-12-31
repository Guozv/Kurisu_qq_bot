"""Tibo console projections and preview receipts, entirely offline."""

import asyncio
import json
from contextlib import closing
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from packages.core.admin_management import process
from test_console_system import (
    JOBS,
    ORIGIN,
    console_app,
    console_page,
    env as env,
    login,
    run_job,
    system as system,
    visit,
)

LIST = "/console/api/workspace/tibo"
POST = "1990000000000000001"
OLD = "1990000000000000002"
SKIP = "1990000000000000003"
WAIT = "1990000000000000004"
BASE = "1990000000000000005"
QUOTED = "https://x.com/OpenAI/status/1980000000000000000"
ARTICLE = "https://developers.openai.com/codex/news"
MODEL = "DeepSeek 初筛 · GPT (offline-test)"
PAYLOAD = dict(id="preview-1", action="ui.tibo.preview", params={"post_id": POST}, confirmed=True)


def seed(e):
    decision = dict(
        version=2,
        notify=True,
        model=MODEL,
        events=[
            dict(
                event_type="quota_change",
                phase="rolling_out",
                headline="团队版额度调整",
                products=["Codex"],
                continues=OLD + ":0",
                previous="此前调整",
                audience=["团队版用户"],
                changes=["每周额度提高"],
                actions=["查看用量页"],
                background=["逐步开放"],
                timing=[
                    dict(
                        label="开放时间",
                        quote="tomorrow by 4pm PST",
                        source="target",
                        published_at=1760000000,
                    )
                ],
                evidence=[dict(field="changes", source="doc1", quote="Weekly limit increased")],
            )
        ],
        sources=[
            dict(kind="target", id="target", url="https://x.com/thsottiaux/status/" + POST),
            dict(kind="article", id="doc1", author="OpenAI", url=ARTICLE + "?token=secret-value"),
            dict(kind="related", id="ref2", url=QUOTED, trusted=True),
            dict(kind="quote", id="quote", url=QUOTED, trusted=False),
            dict(kind="image", id="image", url="data:image/png,secret-value"),
            dict(kind="article", id="bad", url="https://openai.com@evil.example/secret-value"),
        ],
        internal="secret-value",
    )
    legacy = dict(
        notify=True, kind="usage_reset", phase="live", summary="旧版额度已重置", evidence="reset now"
    )
    meta = dict(
        quoted_author="OpenAI",
        quote_url=QUOTED,
        reply_url="javascript:secret-value",
        links=[
            ARTICLE,
            "https://openai.com.evil.example/secret-value",
            "https://x.com\\@evil.example/secret-value",
        ],
        images=["data:image/png,secret-value"],
    )
    with e.db.transaction() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS tibo_reviews (
            post_id TEXT PRIMARY KEY,status TEXT,reason TEXT,model TEXT,metadata TEXT,
            attempts INTEGER,next_attempt REAL,updated_at REAL)""")
        for index, (pid, text, record) in enumerate(
            [
                (POST, "Changes tomorrow by 4pm PST <img onerror=alert(1)>", decision),
                (OLD, "reset now", legacy),
                (SKIP, "Just a joke", {"notify": False}),
                (WAIT, "Waiting for retry", None),
                (BASE, "Baseline", None),
            ]
        ):
            now = 1760000000 - index * 200
            db.execute(
                "INSERT INTO tibo_posts(post_id,text,published_at,observed_at,quoted_text,decision) VALUES(?,?,?,?,?,?)",
                (pid, text, now, now, "See the update", json.dumps(record) if record else ""),
            )
        db.execute("INSERT INTO tibo_deliveries VALUES(?,?,?,?)", (POST, 101, "已入队的历史原文", 1760000010))
        for pid, status, reason in (
            (POST, "ready", "符合公告条件"),
            (WAIT, "waiting", "模型暂时不可用"),
            (BASE, "baseline", ""),
        ):
            db.execute(
                """INSERT INTO tibo_reviews(post_id,status,reason,model,metadata,attempts,next_attempt,updated_at)
                       VALUES(?,?,?,?,?,?,?,?)""",
                (pid, status, reason, MODEL, json.dumps(meta), 2, 1760000020, 1760000000),
            )
    e.router.tibo.preview = AsyncMock(
        return_value=dict(state="ok", body="本次预览正文", reason="离线复核完成", decision=decision)
    )
    e.router.tibo.tick = AsyncMock(side_effect=AssertionError("unexpected dispatch"))


def snapshot(e):
    with closing(e.db.connect()) as db:
        return {
            table: list(map(tuple, db.execute("SELECT * FROM " + table)))
            for table in ("tibo_posts", "tibo_reviews", "tibo_deliveries", "outbox")
        }


def test_tibo_history_and_detail_are_read_only(system):
    seed(system)
    before = snapshot(system)
    with TestClient(console_app(system), base_url=ORIGIN) as client:
        assert client.get(LIST).status_code == 401
        assert client.get(LIST + "/" + POST).status_code == 401
        headers = login(client)
        first = client.get(LIST + "?limit=2").json()
        assert first["has_more"] and [r["post_id"] for r in first["items"]] == [POST, OLD]
        assert first["items"][0]["phase"] == "rolling_out"
        assert first["items"][0]["sections"] == ["product"]
        assert client.get(LIST + "?status=skipped").json()["items"][0]["sections"] == []
        assert "decision" not in first["items"][0] and "text" not in first["items"][0]
        more = client.get(LIST + "?limit=2&offset=2").json()
        assert not more["has_more"] and [r["status"] for r in more["items"]] == ["skipped", "waiting"]
        assert client.get(LIST + "?status=skipped").json()["items"][0]["post_id"] == SKIP
        for query in ("status=unknown", "limit=51", "offset=-1"):
            assert client.get(LIST + "?" + query).status_code == 400
        assert client.get(LIST + "/" + BASE).status_code == 404
        detail = client.get(LIST + "/" + POST).json()
        assert "secret-value" not in json.dumps(detail)
        assert detail["links"] == [ARTICLE] and detail["quote_url"] == QUOTED
        assert detail["decision"]["sources"][1]["url"] == ARTICLE
        assert detail["decision"]["sources"][2]["trusted"] is True
        assert detail["decision"]["events"][0]["previous_id"] == OLD
        assert detail["decision"]["events"][0]["section"] == "product"
        assert "北京时间" in detail["decision"]["events"][0]["timing"][0]["display"]
        assert detail["body"] == "已入队的历史原文" and detail["model"] == MODEL
        waiting = client.get(LIST + "/" + WAIT).json()
        assert waiting["next_attempt"] == 1760000020 and waiting["attempts"] == 2
        assert client.post(JOBS, json=PAYLOAD, headers=headers).status_code == 403
    assert before == snapshot(system)
    system.router.tibo.preview.assert_not_awaited()
    system.router.tibo.tick.assert_not_awaited()


def test_tibo_legacy_history_and_missing_tables(system):
    seed(system)
    with TestClient(console_app(system), base_url=ORIGIN) as client:
        login(client)
        with system.db.transaction() as db:
            db.execute("DROP TABLE tibo_reviews")
            db.execute("DROP TABLE tibo_deliveries")
            db.execute("UPDATE tibo_posts SET decision='{' WHERE post_id=?", (POST,))
        assert [r["post_id"] for r in client.get(LIST).json()["items"]] == [OLD, SKIP]
        old = client.get(LIST + "/" + OLD).json()
        assert old["decision"]["evidence"] == "reset now" and "旧版额度已重置" in old["body"]
        with system.db.transaction() as db:
            db.execute("DROP TABLE tibo_posts")
        assert client.get(LIST).json() == {"items": [], "has_more": False}
        assert client.get(LIST + "/" + POST).status_code == 404
        assert client.get("/console/api/workspace/global").json()["tibo"]["announcements"] == []


def test_tibo_preview_requires_system_owner_and_confirmation(system):
    seed(system)
    with TestClient(console_app(system, write={"system"}), base_url=ORIGIN) as client:
        headers = login(client)
        assert client.post(JOBS, json=PAYLOAD).status_code == 403
        assert client.post(JOBS, json=dict(PAYLOAD, confirmed=False), headers=headers).status_code == 409
        for params in (
            {"post_id": True},
            {"post_id": "1"},
            {"post_id": POST, "group": "101"},
            {"post_id": POST, "send": True},
        ):
            assert client.post(JOBS, json=dict(PAYLOAD, params=params), headers=headers).status_code == 400
        assert client.post(JOBS, json=PAYLOAD, headers=headers).status_code == 200
        with system.db.transaction() as db:
            db.execute("UPDATE admin_jobs SET owner=901 WHERE id=?", (PAYLOAD["id"],))
        asyncio.run(process(system.router))
        assert client.get(JOBS + "/" + PAYLOAD["id"]).status_code == 404
    system.router.tibo.preview.assert_not_awaited()


@pytest.mark.parametrize("width", [390, 1360])
def test_tibo_read_only_drawer(system, width):
    expect = pytest.importorskip("playwright.sync_api").expect
    seed(system)
    with console_page(system, width) as page:
        writes = []
        page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
        visit(page, "tools/daily")
        row = page.get_by_role("button", name="团队版额度调整")
        expect(row).to_contain_text("逐步生效")
        row.click()
        drawer = page.get_by_role("dialog", name="Tibo 公告详情")
        for text in (
            "Weekly limit increased",
            "See the update",
            MODEL,
            "每周额度提高",
            "<img onerror=alert(1)>",
        ):
            expect(drawer.get_by_text(text).first).to_be_visible()
        expect(drawer.get_by_role("link", name="此前调整")).to_have_attribute(
            "href", "https://x.com/thsottiaux/status/" + OLD
        )
        expect(drawer.get_by_text("仅作背景")).to_be_visible()
        expect(drawer.locator("img")).to_have_count(0)
        expect(drawer.get_by_role("link", name="补充资料").first).to_have_attribute("href", ARTICLE)
        expect(drawer.get_by_role("button", name="重新分析并预览")).to_be_disabled()
        drawer.get_by_text("最近入队内容").click()
        expect(drawer.get_by_text("已入队的历史原文")).to_be_visible()
        assert drawer.evaluate(
            "d => d.querySelector('.modal-body').scrollWidth <= d.querySelector('.modal-body').clientWidth"
        )
        page.keyboard.press("Escape")
        filters = page.get_by_label("筛选公告状态")
        filters.select_option("skipped")
        expect(page.get_by_role("button", name="Just a joke")).to_be_visible()
        filters.select_option("waiting")
        page.get_by_role("button", name="Waiting for retry").click()
        expect(drawer.get_by_text("模型暂时不可用")).to_be_visible()
        expect(drawer.get_by_text("下次重试")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth") and not writes


def test_tibo_preview_is_distinct_from_sending(system):
    expect = pytest.importorskip("playwright.sync_api").expect
    seed(system)
    before = snapshot(system)
    with console_page(system, write={"system"}) as page:
        visit(page, "tools/daily")
        page.get_by_role("button", name="团队版额度调整").click()
        button = page.get_by_role("button", name="重新分析并预览")
        page.once("dialog", lambda d: d.dismiss())
        button.click()
        expect(button).to_be_enabled()
        assert not system.store.recent()
        messages = []

        def confirm(d):
            messages.append(d.message)
            d.accept()

        page.once("dialog", confirm)
        job = run_job(system, page, "ui.tibo.preview", button.click)
        assert "消耗额度" in messages[0] and "不发送" in messages[0]
        assert job["confirmed"] and job["params"] == {"post_id": POST}
        assert "secret-value" not in json.dumps(system.store.job(job["id"]))
        expect(page.get_by_text("仅预览 · 建议通知")).to_be_visible()
        expect(page.get_by_text("离线复核完成")).to_be_visible()
        page.keyboard.press("Escape")
        visit(page, "activity")
        page.get_by_role("button", name="Tibo 历史重分析预览").click()
        expect(page.get_by_text("仅预览 · 建议通知")).to_be_visible()
    system.router.tibo.preview.assert_awaited_once_with(POST)
    system.router.tibo.tick.assert_not_awaited()
    assert before == snapshot(system)
