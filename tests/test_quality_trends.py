"""Privacy, retention, release boundaries and interactive charts on a disposable DB."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from packages.core import agent_quality, chat_runtime, quality_trends as trends
from packages.core.db import Database

DAY = trends.DAY
NOW = 21000 * DAY + 4 * 3600  # 12:00 in Beijing
RELEASE = NOW - DAY
NETWORK = """
CREATE TABLE gpt_transport(bot INTEGER, owner INTEGER, at REAL, source TEXT, outcome TEXT, reused INTEGER,
 tcp_ms REAL, tls_ms REAL, first_ms REAL, total_ms REAL);
"""


def test_snapshot_only_after_the_observation_window(tmp_path, monkeypatch):
    from scripts import quality_snapshot as observer
    path = tmp_path / "aggregate.sqlite3"
    db = Database(path)
    db.set_state("personal_delivery", "active", {"bot":800, "owner":900})
    db.set_state("quality_rollout", "v47", {"started":RELEASE,"version":"4.7.1"})
    monkeypatch.setattr(observer.time, "time", lambda: NOW)
    assert observer.snapshot(path,24)["acceptance"]["day_elapsed"]
    with pytest.raises(ValueError):
        observer.snapshot(path,168)
    with observer.Reader(path).connect() as conn:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1


@pytest.fixture
def sample(tmp_path):
    db = Database(tmp_path / "disposable.sqlite3")
    db.execute_script(chat_runtime.SCHEMA + agent_quality.SCHEMA + NETWORK)
    db.set_state("quality_rollout", "v47", {"started": RELEASE, "version": "4.7.1"})
    db.set_state("personal_delivery", "active", {"bot": 800, "owner": 900})
    db.set_state("access", "groups", [101])
    return SimpleNamespace(db=db, s=SimpleNamespace(bot_qq=800, owner_qq=900, group_ids=[101, 102]))


def dashboard(sample):
    return trends.dashboard(sample.s, sample.db, now=NOW)


def test_missing_tables_release_and_invalid_marker_are_observation_only(tmp_path):
    db = Database(tmp_path / "early.sqlite3")
    s = SimpleNamespace(bot_qq=800, owner_qq=900, group_ids=[101])
    for start in (None, NOW + 1, True, "bad", -1):
        db.set_state("quality_rollout", "v47", {"started": start, "version": "synthetic secret"})
        result = trends.dashboard(s, db, now=NOW)
        assert result["started"] is None and result["version"] is None
        assert result["before"] is None and result["after"] is None
        assert result["acceptance"]["judge"]["status"] == "pending"
        assert not result["gpt_available"] and result["windows"]["day"]["gpt"]["rate"] is None
        assert "synthetic secret" not in json.dumps(result)


def test_owner_and_group_scopes_allowlist_and_no_content(sample):
    with sample.db.transaction() as c:
        for bot, owner in [(800, 900), (801, 900), (800, 901)]:
            c.execute("INSERT INTO agent_outcomes VALUES(?,?,?,?,?,?)",
                      (bot, owner, "secret_job", 1, NOW-1, ""))
            c.execute("INSERT INTO gpt_transport VALUES(?,?,?,?,?,0,0,0,0,0)",
                      (bot, owner, NOW-1, "secret_source", "ok"))
        c.execute("INSERT INTO gpt_transport VALUES(800,900,?,'private','secret_type',1,2,3,4,5)", (NOW-2,))
        for key in ("800:group:101", "800:group:102", "801:group:101", "800:private:901", "800:private:900"):
            c.execute("INSERT INTO chat_deliveries(id,scope,sender,created_at,state,body_total,metrics) "
                      "VALUES(?,?,1,?,'sent',1,'secret_metrics')", (key, key, NOW-10))
        for bot, group in [(800, 101), (801, 101), (800, 102), (800, 0)]:
            chat_runtime.record(c, bot, group, "qwen_sticker", "success", now=NOW-1)
        chat_runtime.record(c, 800, 101, "qwen_url", "secret_value", now=NOW-2)
        chat_runtime.record(c, 800, 101, "qwen_probe", "success", now=NOW-3)
    result = dashboard(sample)
    day = result["windows"]["day"]
    assert day["sticker"]["total"] == day["agent"]["success"] == 1
    assert day["url"]["reasons"] == {"other": 1}
    assert day["qq"]["success"] == day["gpt"]["total"] == 2
    assert day["gpt"]["reasons"] == {"other": 1} and day["gpt"]["rate"] == 50
    assert not any(s in json.dumps(result) for s in ("secret_", "800:group:", "800:private:"))
    sample.db.set_state("access", "groups", [])
    day = dashboard(sample)["windows"]["day"]
    assert day["qq"]["total"] == 1 and day["sticker"]["total"] == 0
    sample.s.owner_qq = 903
    assert dashboard(sample) == {}


@pytest.mark.parametrize("ok,bad,slow,status", [
    (99, 0, 0, "pending"), (90, 2, 4, "pass"), (90, 3, 1, "fail"), (90, 0, 5, "fail"),
    (89, 1, 3, "fail"),
])
def test_acceptance_uses_real_calls_not_eligible_count(sample, ok, bad, slow, status):
    total = 99 if ok == 99 else 100
    with sample.db.transaction() as c:
        for outcome, n in (("success", ok), ("candidate", bad), ("first_timeout", slow),
                           ("connect_failed", total-ok-bad-slow), ("paused", 200), ("privacy", 30)):
            for _ in range(n):
                chat_runtime.record(c, 800, 101, "qwen_judge", outcome, now=RELEASE+1)
                if outcome != "success":
                    chat_runtime.record(c, 800, 101, "fallback_judge", "success", now=RELEASE+1)
        for _ in range(20):
            chat_runtime.record(c, 800, 101, "qwen_judge", "success", now=RELEASE-1)
    data = dashboard(sample)
    check = data["acceptance"]["judge"]
    assert (check["status"], check["total"], check["bypassed"]) == (status, total, 230)
    assert check["format_errors"] == bad and check["timeouts"] == slow
    assert check["fallback_events"] == 230 + total-ok and check["fallback_success_rate"] == 100
    assert not check["fallback_gap"]
    assert data["acceptance"]["sticker"]["status"] == "pending"


def test_beijing_midnight_equal_release_windows_and_partial_fallback(sample):
    midnight = NOW - DAY // 2
    with sample.db.transaction() as c:
        for at in (NOW-7*DAY-1, NOW-7*DAY, RELEASE-DAY, RELEASE-1, RELEASE,
                   midnight-.1, midnight, NOW-1, NOW):
            chat_runtime.record(c, 800, 101, "qwen_judge", "success", now=at)
        chat_runtime.record(c, 800, 101, "qwen_judge", "invalid", now=RELEASE-.5)
        chat_runtime.record(c, 800, 101, "qwen_url", "first_timeout", now=NOW-1)
    data = dashboard(sample)
    assert data["before"]["start"] == RELEASE-DAY and data["after"]["end"] == NOW
    assert data["before"]["judge"]["total"] == 3 and data["after"]["judge"]["total"] == 4
    assert data["before"]["judge"]["format_rate"] is None
    assert data["before"]["judge"]["fallback_gap"] and data["after"]["url"]["fallback_gap"]
    assert data["windows"]["week"]["judge"]["total"] == 8
    assert data["days"][-1]["start"] == midnight and data["days"][-1]["judge"]["total"] == 2
    assert sum(e["judge"]["total"] for e in data["hours"]) == 4
    assert data["acceptance"]["day_elapsed"] and not data["acceptance"]["week_elapsed"]
    later = trends.dashboard(sample.s, sample.db, now=NOW+40*DAY)
    assert later["comparison_expired"] and later["delivery_gap"]
    assert later["acceptance"]["judge"]["total"] == 0


@pytest.mark.parametrize("width", [375, 1320])
def test_quality_charts_and_window_switches(sample, width):
    pw = pytest.importorskip("playwright.sync_api")
    with sample.db.transaction() as c:
        for at in (NOW-1, NOW-DAY-1):
            chat_runtime.record(c, 800, 101, "qwen_judge", "success", now=at)
            chat_runtime.record(c, 800, 101, "qwen_sticker", "bad_shape", now=at)
    static = Path("services/admin_web/static")
    with pw.sync_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium unavailable")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width":width, "height":900})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(4000)
        page.set_content('<main id="content"></main>')
        for filename in ("style.css", "workspace.css"):
            page.add_style_tag(path=static / filename)
        page.add_script_tag(path=static / "workspace.js")
        page.add_script_tag(path=static / "quality-trends.js")
        page.evaluate("""async data => {
            KurisuUI.api=async path=>path==='agent/quality-trends'?data:null;
            KurisuUI.live=()=>true;
            await KurisuQualityTrends.render(document.getElementById('content'),1);
        }""", dashboard(sample))
        assert page.locator("svg g").count() == 6
        page.get_by_role("button", name="最近 7 天").click()
        assert page.locator("svg g").count() == 7
        page.get_by_role("button", name="Qwen 选表情").click()
        assert "格式错误 2" in page.inner_text("main")
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.get_by_role("button", name="版本对照").click()
        assert "4.7.1" in page.inner_text("main") and "上线前" in page.inner_text("main")
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth") and not errors
        browser.close()
