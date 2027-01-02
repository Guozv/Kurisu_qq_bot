"""All fixtures are synthetic SQLite snapshots. No active client is required."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from threading import Barrier
from types import SimpleNamespace

import pytest

from packages.core import agent_metrics, chat_runtime, relay_state
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.model_center import meter, stats
from packages.core.model_center.routing import Snapshot
from packages.core.profile_memory import ProfileError
from packages.core.qwen_slots import QwenSlots
from packages.core.relay_cache import RelayCache
from packages.core.relay_quota import RelayQuota
from packages.platform.read_view import read_view

NOW = datetime.fromisoformat("2027-01-02T13:45:00+08:00").timestamp()


@pytest.fixture
def sample(tmp_path):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        bot_qq=800,
        owner_qq=900,
        allowed_groups="101,102",
        local_llm_context_tokens=16384,
        local_llm_max_concurrency=3,
    )
    return settings, Database(tmp_path / "bot.sqlite3")


def submit(s, db, kind, revision=None, **values):
    version = revision or stats.limits(s, db)["revision"]
    with db.transaction() as conn:
        return stats.apply(conn, Snapshot(conn, s), dict(revision=version, kind=kind, **values))


def event(db, **kwargs):
    values = dict(
        bot=800,
        task="chat.direct",
        provider="gpt",
        model="a",
        scope="group:101",
        outcome="ok",
        elapsed_ms=100,
        now=NOW,
    )
    meter.record(db, **(values | kwargs))


def test_real_attempt_flags_filtering_and_legacy_unknowns(sample):
    s, db = sample
    event(db, outcome="exception private content")
    with db.transaction() as c:
        names = {r["name"] for r in c.execute("PRAGMA table_info(model_calls)")}
        for name in ("retry", "switched"):
            if name not in names:
                c.execute(f"ALTER TABLE model_calls ADD COLUMN {name} INTEGER")
    event(db, retry=False, switched=False, outcome="connect_timeout", first_ms=120, input_tokens=25)
    event(db, model="b", retry=True, switched=False, outcome="rate_limit", first_ms=0, output_tokens=0)
    event(db, model="b", retry=True, switched=True, elapsed_ms=2000, fallback=True)
    event(db, task="private.agent", scope="private", provider="qoder_cn", model="q", outcome="qoder_busy")
    event(db, bot=801, elapsed_ms=8000)
    event(db, scope="group:102", model="revoked")
    event(db, model="old", now=NOW - 86400)
    db.set_state("access", "groups", [101])
    data = stats.usage(s, db, days=1, now=NOW)
    assert data["total"]["calls"] == 5
    assert data["total"]["retries"] == 2 and data["total"]["switches"] == 1
    assert data["total"]["errors"] == {"error": 1, "connect_timeout": 1, "rate_limit": 1, "qoder_busy": 1}
    assert data["total"]["first_p50_ms"] == 0 and data["total"]["first_ms"] == 120
    assert data["total"]["p95_ms"] == 2000
    assert data["models"] == ["a", "b", "q"]
    assert data["tasks"]["private.agent"]["switches"] is None
    assert data["tasks"]["chat.direct"]["failures"] == 3
    assert len(data["breakdown"]) == 3
    assert "private content" not in repr(data)
    selected = stats.usage(
        s, db, scope="group:101", days=1, task="chat.direct", provider="gpt", model="b", now=NOW
    )
    assert selected["models"] == ["a", "b"]
    assert selected["total"]["calls"] == 2 and selected["total"]["fallbacks"] == 1
    assert selected["total"]["input"] is None and selected["total"]["output"] == 0
    assert selected["breakdown"][0]["errors"] == {"rate_limit": 1}
    assert selected["tasks"]["chat.direct"]["providers"] == selected["breakdown"]
    assert stats.usage(s, db, days=7, now=NOW)["total"]["calls"] == 6
    with closing(db.connect()) as c:
        assert c.execute("SELECT count(*) FROM model_calls WHERE outcome LIKE '%private%'").fetchone()[0] == 0
    with pytest.raises(ProfileError) as denied:
        stats.usage(s, db, scope="group:102", now=NOW)
    assert denied.value.status == 403


@pytest.mark.parametrize(
    "params",
    [
        dict(days=True),
        dict(days=3),
        dict(task="private text"),
        dict(provider="bad"),
        dict(model="sk-secret"),
        dict(scope=[]),
    ],
)
def test_usage_rejects_invalid_parameters(sample, params):
    with pytest.raises(ProfileError):
        stats.usage(*sample, **params)


def test_fresh_projection_does_not_create_relay_cache_or_invent_usage(sample):
    s, db = sample
    token = read_view.set(True)
    try:
        d = stats.limits(s, db, now=NOW)
        assert stats.usage(s, db, now=NOW)["total"]["calls"] == 0
    finally:
        read_view.reset(token)
    assert not (s.data_dir / "relay").exists()
    assert d["agent"]["used"] is None and d["relay"]["daily_used"] is None
    assert d["qoder"]["daily"] is None and d["qoder"]["active"] == 0


def test_ledger_counts_are_current_owner_only_and_use_beijing_time(sample):
    s, db = sample
    db.execute_script(agent_metrics.SQL)
    with db.transaction() as c:
        c.executemany(
            "INSERT INTO agent_usage VALUES(?,?,?,?)",
            [
                (800, 900, "2027-01-02", 15),
                (800, 900, "2027-01-01", 100),
                (800, 901, "2027-01-02", 30),
            ],
        )
    db.set_state("model_limits", "800", dict(daily=20, hourly=8))
    lease = meter.reserve_qoder(db, 800, now=NOW)
    assert lease
    for now, model in [(NOW, "gpt"), (NOW - 3600, "gpt"), (NOW, "qwen"), (NOW - 86400, "gpt")]:
        quota = RelayQuota(RelayCache(s), clock=lambda now=now: now)
        assert quota.reserve(model=model, stage="intake", gid="101", v2={}).allowed
    before = stats.limits(s, db, now=NOW)
    assert before["agent"]["used"] == 15
    assert before["relay"]["daily_used"] == 2 and before["relay"]["hourly_used"] == 1
    assert before["qoder"] == dict(daily=20, hourly=8, daily_used=1, hourly_used=1, active=1)
    meter.finish_qoder(db, lease, now=NOW)
    assert stats.limits(s, db, now=NOW)["revision"] == before["revision"]


def test_quota_only_edits_preserve_operational_flags_and_unknown_fields(sample):
    s, db = sample
    cfg = dict(
        sources={"103": dict(enabled=True, models=False, rev=2)},
        rules={},
        revision=7,
        probe={},
        blind={},
        v2=dict(paused=True, enabled=True, config_version=4, custom_key="unrelated"),
    )
    db.set_state("relay", "800:900", cfg)
    receipt = submit(s, db, "relay", gpt_daily_limit=5, gpt_hourly_limit=0)
    cfg["v2"].update(gpt_daily_limit=5, gpt_hourly_limit=0)
    assert db.get_state("relay", "800:900") == cfg and "unrelated" not in repr(receipt)
    db.set_state("agent_limits", "800:900", dict(warn=40, limit=70, per_run=8, flag=True))
    submit(s, db, "agent", limit=0, warn=80, per_run=12)
    assert db.get_state("agent_limits", "800:900") == dict(warn=80, limit=0, flag=True)
    with closing(db.connect()) as c:
        assert relay_state.config(c, s)["v2"]["paused"]


def test_first_relay_cap_edit_does_not_enable_scoring(sample):
    s, db = sample
    submit(s, db, "relay", gpt_daily_limit=0, gpt_hourly_limit=0)
    with closing(db.connect()) as c:
        cfg = relay_state.config(c, s)
        assert not cfg["sources"] and not cfg["rules"]
        assert not cfg["v2"]["gpt_daily_limit"]


def test_only_one_concurrent_editor_can_change_the_same_revision(sample):
    s, db = sample
    old = stats.limits(s, db)["revision"]
    gate = Barrier(2)

    def change(quota):
        gate.wait(timeout=5)
        try:
            submit(s, db, "agent", old, warn=20, limit=quota, per_run=2)
            return 200
        except ProfileError as exc:
            return exc.status

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(change, [50, 80])) == [200, 409]


def test_qwen_live_admission_drain_and_legacy_overrides(sample):
    s, db = sample
    db.set_state("chat_controls", "800", dict(quiet_memory=False))
    db.set_state("chat_controls", "800:group:101", dict(context=8192))
    owner = SimpleNamespace(settings=s, db=db, active=0)
    slots = QwenSlots(owner)
    assert slots.try_now("first") and slots.try_now("second")
    submit(s, db, "qwen", context=16384, concurrency=1)
    assert owner.active == 2 and slots.full
    slots.release("first")
    assert not slots.try_now("third")
    submit(s, db, "qwen", context=16384, concurrency=2)
    assert slots.try_now("third") and not slots.try_now("fourth")
    assert not chat_runtime.controls(db, 800)["quiet_memory"]
    assert chat_runtime.controls(db, 800)["context"] == 16384
    assert chat_runtime.controls(db, 800, 101)["context"] == 8192
    assert stats.limits(s, db)["qwen"] == dict(
        context=16384, concurrency=2, max_context=16384, max_concurrency=3, contexts=[8192, 16384]
    )
    s.local_llm_max_concurrency = 1
    assert slots.full
    slots.release("third")
    assert slots.full
    slots.release("second")
    assert slots.try_now("fourth")


@pytest.mark.parametrize(
    "kind,values",
    [
        ("qwen", dict(context=32768, concurrency=1)),
        ("qwen", dict(context=9000, concurrency=1)),
        ("qwen", dict(context=8192, concurrency=4)),
        ("relay", dict(gpt_daily_limit=1001, gpt_hourly_limit=5)),
        ("relay", dict(gpt_daily_limit=True, gpt_hourly_limit=2)),
        ("agent", dict(limit=1, warn=2, per_run=13)),
        ("agent", dict(limit=1, warn=2, per_run=3, enabled=True)),
        ("agent", dict(limit=1, warn=2)),
    ],
)
def test_rejects_extra_or_out_of_range_limits(sample, kind, values):
    with pytest.raises(ProfileError):
        submit(*sample, kind, **values)
    with closing(sample[1].connect()) as c:
        assert c.execute("SELECT count(*) FROM state").fetchone()[0] == 0
