"""Offline checks for Qwen task denominators, aggregate privacy and independent text grants."""

import time

import pytest

from packages.core import chat_runtime, quality_trends
from packages.core.relay import RelayStore
from packages.core.relay_cache import RelayCache
from services.admin_web.chat_runtime import dashboard
from test_admin_management import ORIGIN, env as env
from test_admin_workspace import directory
from test_console_system import run_job
from test_console_ui import console_page
from test_relay_admin import operation


def seed(env):
    with env.db.transaction() as c:
        for kind, outcome, ms in [
            ("qwen_wait_judge", "acquired", 100),
            ("qwen_wait_judge", "timeout", 2900),
            ("qwen_wait_judge", "revoked", 0),
            ("qwen_retry_judge", "connect_timeout", 650),
            ("qwen_judge", "success", 200),
            ("auto", "judge_skip", 0),
            ("qwen_judge", "queue_timeout", 0),
            ("fallback_judge", "success", 400),
            ("qwen_judge", "prepare_error", 0),
            ("fallback_judge", "timeout", 1000),
            ("qwen_sticker", "success", 802),
            ("qwen_sticker", "first_timeout", 20000),
            ("qwen_skip_sticker", "timeout", 0),
            ("qwen_sticker", "stale", 0),
            ("qwen_url", "skipped", 0),
            ("qwen_memory", "context_limit", 950),
            ("qwen_memory", "bad_request", 400),
            ("qwen_memory", "request_too_large", 70),
            ("qwen_memory", "input_limit", 0),
            ("qwen_wait_url", "SECRET", 987),
        ]:
            chat_runtime.record(c, 800, 101, kind, outcome, ms=ms, first_ms=90 if ms == 200 else None,
                                usage=(25, 0) if kind == "qwen_retry_judge" else None)
        for gid in (0, 102, 103):
            chat_runtime.record(c, 800, gid, "qwen_judge", "success", ms=910)
            chat_runtime.record(c, 800, gid, "qwen_wait_judge", "acquired", ms=9000)
    env.db.set_state("hybrid", "800:runtime", {
        "active_tasks": ["relay", "SECRET"], "waiting": {"judge": 2, "SECRET": 3},
        "context_tokens": 8192, "last_error": "SECRET",
    })


def test_completed_tasks_are_distinct_from_requests_waits_skips_and_retries(env):
    seed(env)
    env.db.set_state("chat_controls", "800:group:101", {"context": 32768})
    report = dashboard(env.s, env.db, 101, 1, "group")
    assert "relay" not in report["qwen_live"] and "SECRET" not in str(report)
    assert report["qwen_live"]["effective_context"] == 8192
    stats = report["stats"]
    judge = stats["qwen_judge"]
    assert judge["events"] == 3 and judge["success"] == 1 and judge["success_rate"] == 33.3
    assert judge["attempts"] == 2 and judge["accepted_rate"] == 50 and judge["timeout_rate"] == 50
    assert judge["retries"] == 1 and judge["retry_reasons"] == {"connect_timeout": 1}
    assert judge["queue"] == {"samples": 2, "p50": 100, "p95": 2900}
    assert judge["wait_outcomes"] == {"revoked": 1, "acquired": 1, "timeout": 1}
    assert judge["first"] == {"samples": 1, "p50": 90, "p95": 90}
    assert judge["latency"] == {"samples": 2, "p50": 200, "p95": 650}
    assert judge["usage"] == 1 and judge["input"] == 25
    assert judge["fallbacks"] == judge["fallback_events"] == 2
    assert judge["fallback_reasons"] == {"timeout": 1}
    assert judge["reasons"] == {"queue_timeout": 1, "prepare_error": 1}
    sticker = stats["qwen_sticker"]
    assert sticker["skip_reasons"] == {"timeout": 1, "stale": 1}
    assert sticker["skipped"] == 2 and sticker["fallbacks"] == 0 and sticker["attempts"] == 2
    assert stats["qwen_url"]["first"]["p95"] is None and stats["qwen_url"]["accepted_rate"] is None
    assert stats["qwen_url"]["queue"] == {"samples": 0, "p50": None, "p95": None}
    assert stats["qwen"]["events"] == 7 and stats["qwen"]["attempts"] == 4
    assert stats["qwen"]["fallbacks"] == 2 and stats["qwen"]["skipped"] == 3
    assert stats["qwen_background"]["events"] == 4 and stats["qwen_background"]["attempts"] == 3
    assert stats["qwen_background"]["success"] == 0


def test_quality_and_runtime_use_same_request_and_task_counts(env):
    seed(env)
    now = time.time()
    env.db.set_state("quality_rollout", "v47", {"started": now - 2 * 86400})
    report = dashboard(env.s, env.db, 0, 1, "all", now=now)
    quality = quality_trends.dashboard(env.s, env.db, now=now)
    for key in ("judge", "sticker", "url"):
        runtime = report["stats"]["qwen_" + key]
        bucket = quality["windows"]["day"][key]
        for field in ("eligible", "attempts", "bypassed", "success", "retries", "retry_reasons",
                      "skipped", "skip_reasons", "fallbacks", "fallback_events", "timeouts", "format_errors"):
            assert bucket[field] == runtime[field], (key, field)
        assert bucket["eligible"] == runtime["events"]
        assert bucket["total"] == runtime["attempts"]
        assert not bucket["fallback_gap"]
    judge = quality["acceptance"]["judge"]
    assert (judge["eligible"], judge["total"], judge["bypassed"]) == (4, 3, 2)
    assert judge["completion_rate"] == 50 and judge["rate"] == 66.67
    assert quality["acceptance"]["sticker"]["fallback_rate"] == 0


def test_global_snapshot_does_not_create_relay_cache_or_return_content(env):
    seed(env)
    env.db.set_state("personal_delivery", "active", {"bot": 800, "owner": 900})
    # The admin fixture operates a real router which has already opened its cache.
    settings = env.s.model_copy(update={"data_dir": env.s.data_dir / "fresh"})
    settings.data_dir.mkdir()
    cache = RelayCache(settings)
    now = time.time()

    def snapshot():
        view = dashboard(settings, env.db, 0, 1, "all", now=now)
        assert "SECRET" not in str(view)
        return view["qwen_live"]

    assert not cache.path.exists()
    live = snapshot()
    assert live["context_tokens"] == 8192 and live["active_tasks"] == ["relay", "other"]
    assert live["waiting"] == {"judge": 2, "other": 3} and live["relay"] is None
    assert not cache.path.exists()
    with cache._db(write=True) as conn:
        for n, reason in enumerate(("waiting", "media_failed", "model_failed", "waiting")):
            conn.execute(
                "INSERT INTO relay_prescreen_queue VALUES(?, '103', ?, 1, 'SECRET', ?, 0, "
                "'image', 1, 0, ?, '', 0, ?)",
                ("900" if n < 3 else "901", str(n), now-60, now, now-12-n),
            )
            conn.execute("INSERT INTO relay_prescreen_retry VALUES('103',?,?,1)", (str(n), reason))
    before = cache.path.stat().st_mtime_ns
    assert snapshot()["relay"] == {
        "prescreen_waiting": 1, "prescreen_pending": 3, "prescreen_oldest_seconds": 14,
        "prescreen_media_failed": 1, "prescreen_model_failed": 1, "prescreen_oversized": 0,
    }
    assert cache.path.stat().st_mtime_ns == before
    env.db.set_state("personal_delivery", "active", {"bot": 800, "owner": 901})
    assert snapshot()["relay"] is None


def test_qwen_runtime_and_confirmed_per_group_and_source_changes(env):
    expect = pytest.importorskip("playwright.sync_api").expect
    store = directory(env)
    seed(env)
    env.db.set_state("personal_delivery", "active", {"bot": 800, "owner": 900})
    relay = RelayStore(env.s, env.db)
    relay.action("source", operation(gid="103", rev=0, enabled=True, models=True, images=False, confirmed=True))
    dialogs = []

    def confirm(dialog):
        dialogs.append(dialog.message)
        if len(dialogs) == 1:
            dialog.dismiss()
        else:
            dialog.accept()

    with console_page(env, width=375, write={"groups", "relay"}) as page:
        page.on("dialog", confirm)
        page.goto(ORIGIN + "/console/#/system/analytics")
        panel = page.get_by_role("heading", name="Qwen 辅助模型分流").locator("..").locator("..")
        expect(panel).to_contain_text("自动接话判断 2")
        expect(panel).to_contain_text("后台群聊任务")
        panel.locator("summary").filter(has_text="自动接话判断").click()
        expect(panel.get_by_text("2900 / 9000 ms", exact=True)).to_be_visible()
        expect(panel.get_by_text("90 / 90 ms", exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.goto(ORIGIN + "/console/#/system/analytics/quality")
        expect(page.locator("main")).to_contain_text("实际调用 3（含重试 1）")
        expect(page.locator("main")).to_contain_text("重试原因 · 连接超时 1")
        page.goto(ORIGIN + "/console/#/groups/101/advanced")
        buttons = page.get_by_role("group", name="本群 Qwen 文字")
        raw = buttons.get_by_role("button", name="原文")
        redacted = buttons.get_by_role("button", name="脱敏")
        expect(raw).to_have_attribute("aria-pressed", "true")
        action = "ui.group.hybrid"
        change = run_job(env, page, action, redacted.click)
        assert change["params"] == {"group": "101", "changes": {"redact_text": True}}
        expect(redacted).to_have_attribute("aria-pressed", "true")
        raw.click()
        expect(raw).to_be_enabled()
        assert len(env.store.recent()) == 1 and store.hybrid.group(101)["redact_text"]
        assert "第三方 Qwen" in dialogs[0] and "联系方式" in dialogs[0]
        change = run_job(env, page, action, raw.click)
        assert change["confirmed"] and change["params"]["changes"] == {"redact_text": False}
        expect(raw).to_have_attribute("aria-pressed", "true")
        assert store.hybrid.group(101)["mode"] == store.hybrid.group(102)["mode"] == "original"
        page.goto(ORIGIN + "/console/#/relay/sources")
        page.get_by_role("button", name="Qwen 改用脱敏").click()
        expect(page.get_by_role("button", name="Qwen 改用原文")).to_be_visible()
        src = env.db.get_state("relay", relay.key)["sources"]["103"]
        assert src["redact_text"] and src["text_rev"] == 1 and src["models"] and not src["images"]
        assert not store.hybrid.group(101)["redact_text"]
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
