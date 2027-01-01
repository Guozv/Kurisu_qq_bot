"""Read synthetic polling snapshots through the console without fetching a timeline."""

import json
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from packages.core import tibo_feed
from test_admin_workspace import run
from test_console_system import ORIGIN, console_app, env as env, login, system as system
from test_tibo_console import BASE, LIST, POST, seed, snapshot

GLOBAL = "/console/api/workspace/global"
LATEST = 1_800_000_000
OLD = LATEST - 13 * 86400


def test_tibo_mixed_feeds_are_redacted_and_independent_of_subscription(system, monkeypatch):
    monkeypatch.setattr(tibo_feed, "SOURCES", (("new.example", "", "rss"),))
    system.router.tibo.tick = AsyncMock(side_effect=AssertionError("Unexpected poll"))
    system.router.tibo.subscribe([101, 102])
    system.db.set_state("access", "groups", [101])
    poll = dict(
        state="ready",
        source="new.example",
        latest_post_at=LATEST,
        source_latest_at=LATEST,
        last_attempt_at=LATEST + 60,
        last_success_at=LATEST + 61,
        next_fetch_at=LATEST + 360,
        pending=2,
        source_error="secret-value",
        sources=[
            dict(name="new.example", status="ok", latest=LATEST, count=8, error="secret-value"),
            dict(name="nitter.cf", status="blocked", latest=None, count=0),
            dict(name="codexreset.live", status="stale", latest=OLD, count=6),
            dict(name="https://new.example?token=secret-value", status="error"),
            dict(name=["secret-value"], status="error"),
        ],
    )
    system.db.set_state("tibo", "poll", poll)
    with TestClient(console_app(system), base_url=ORIGIN) as client:
        assert client.get(GLOBAL).status_code == 401
        login(client)
        snapshot = client.get(GLOBAL).json()["tibo"]
        assert snapshot["enabled"] and snapshot["subscriptions"] == 1
        assert "secret-value" not in json.dumps(snapshot)
        assert [s["status"] for s in snapshot["sources"]] == ["ok", "blocked", "stale"]
        for key in poll.keys() - {"sources", "source_error"}:
            assert snapshot[key] == poll[key]
        assert system.db.get_state("tibo", "poll", {}) == poll
        system.db.set_state("features", "tibo", False)
        assert client.get(GLOBAL).json()["tibo"]["enabled"] is False
    system.router.tibo.tick.assert_not_awaited()


def test_legacy_tibo_feed_does_not_move_stored_latest_backwards(system):
    with system.db.transaction() as conn:
        conn.execute(
            "INSERT INTO tibo_posts(post_id,text,published_at,observed_at) VALUES('1990000000000000001','',?,?)",
            (LATEST, LATEST),
        )
    system.db.set_state("tibo", "poll", dict(state="ready", latest_post_at=OLD, source="codexreset.live"))
    snapshot = system.workspace.global_view()["tibo"]
    assert snapshot["state"] == "source_stale"
    assert snapshot["source_latest_at"] == OLD and snapshot["latest_post_at"] == LATEST
    assert snapshot["sources"] == [] and snapshot["subscriptions"] == 0
    system.db.set_state("tibo", "poll", dict(state="source_error", latest_post_at=OLD))
    assert system.workspace.global_view()["tibo"]["source_latest_at"] is None


def test_tibo_invalid_poll_values_are_not_forwarded(system):
    system.db.set_state(
        "tibo",
        "poll",
        dict(
            state="secret-value",
            source="secret-value",
            pending=-1,
            next_fetch_at=True,
            sources=[dict(name="nitter.cf", status="secret-value", count=True, latest="secret-value")],
        ),
    )
    poll = system.workspace.global_view()["tibo"]
    assert "secret-value" not in json.dumps(poll)
    assert poll["state"] == "unknown" and poll["pending"] is poll["next_fetch_at"] is None
    assert poll["sources"] == [dict(name="nitter.cf", status="unknown", latest=None, count=None)]


async def test_manual_tibo_check_reports_stale_and_idle_without_success(system):
    system.router.tibo.tick = AsyncMock(side_effect=["source_stale", "idle", "ok"])
    for i, (state, text) in enumerate(
        [("failed", "滞后"), ("failed", "没有已获准的订阅群"), ("done", "已检查")]
    ):
        job = await run(system, "ui.tibo.check", {}, f"check-tibo-{i}", confirmed=True)
        assert job["state"] == state and text in job["result"]


async def test_archive_history_is_separate_from_baseline_and_preview_never_sends(system):
    seed(system)
    reason = "历史漏帖，仅保留原文"
    with system.db.transaction() as conn:
        conn.execute("UPDATE tibo_reviews SET status='archived',reason=? WHERE post_id=?", (reason, BASE))
        conn.execute("UPDATE tibo_reviews SET status='baseline' WHERE post_id=?", (POST,))
    before = snapshot(system)
    with TestClient(console_app(system), base_url=ORIGIN) as client:
        login(client)
        archived = client.get(LIST + "?status=archived").json()["items"]
        assert len(archived) == 1 and archived[0]["post_id"] == BASE
        assert archived[0]["status"] == "archived" and archived[0]["reason"] == reason
        assert archived[0] in client.get(LIST).json()["items"]
        for status in ("skipped", "pending", "waiting"):
            assert not any(
                item["post_id"] == BASE for item in client.get(LIST + "?status=" + status).json()["items"]
            )
        assert client.get(LIST + "/" + POST).status_code == 404
        detail = client.get(LIST + "/" + BASE).json()
        assert detail["status"] == "archived" and detail["reason"] == reason
        assert not detail["body"] and detail["queued_at"] is None
    job = await run(system, "ui.tibo.preview", {"post_id": BASE}, confirmed=True)
    assert job["state"] == "done" and job["data"]["state"] == "ok"
    assert before == snapshot(system)
    system.router.tibo.tick.assert_not_awaited()
