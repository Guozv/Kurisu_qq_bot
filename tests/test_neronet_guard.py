"""Offline NeroNet guard tests. Do not access Docker or the host bot database."""

from contextlib import closing
from datetime import datetime
import json
import os
import sys
import sqlite3
import subprocess
from unittest.mock import Mock

import pytest

from services.qq_supervisor import neronet_guard as guard


NOW = int(datetime(2026, 12, 31, 4, tzinfo=guard.BJT).timestamp())
CID = "a" * 64


def sample(at=NOW, **overrides):
    values = {k: 0 for k in guard.METRICS}
    values.update(
        at=at,
        cid=CID,
        started="2026-12-09T09:44:52.871121857Z",
        health="healthy",
        pid=68,
        start_ticks=123,
        working_bytes=2**30,
        maps_fd=16000,
        fd=16500,
        stack_pairs=24000,
        vmas=51000,
        threads=86,
    )
    values.update(overrides)
    return values


def populate(db, **overrides):
    for i in range(15, -1, -1):
        guard.record(db, sample(NOW - i * 60, **overrides))


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as db:
        guard.init(db)
        yield db


@pytest.fixture
def fake(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    with closing(sqlite3.connect(tmp_path / "data/bot.sqlite3")) as bot, bot:
        bot.executescript("""
        CREATE TABLE state(namespace,key,value,PRIMARY KEY(namespace,key));
        CREATE TABLE qq_observations(at,kind);
        CREATE TABLE chat_deliveries(created_at,state);
        CREATE TABLE agent_samples(at,source);
        CREATE TABLE outbox(status,next_attempt,created_at);
        CREATE TABLE relay_deliveries(at,attempted);
        CREATE TABLE sticker_auto_leases(until_at);
        CREATE TABLE admin_jobs(state);
        CREATE TABLE agent_jobs(state,next_at);
        CREATE TABLE agent_goals(state,next_at);
        """)
        for ns, key, value in (
            ("qq_supervisor", "maintenance", dict(until=0)),
            ("qq_supervisor", "status", dict(at=NOW - 5, status="online")),
            ("health", "qqbot", dict(at=NOW - 4, status="running")),
            ("diagnostics", "last_message_event", dict(at=NOW - 200)),
            ("diagnostics", "last_transport_event", dict(at=NOW - 5)),
        ):
            bot.execute("INSERT INTO state VALUES (?,?,?)", (ns, key, json.dumps(value)))
        bot.executemany(
            "INSERT INTO qq_observations VALUES (?,'online')", [(NOW - i * 15,) for i in range(10)]
        )
    monkeypatch.setattr(guard.time, "time", lambda: NOW + 10)
    monkeypatch.setattr(guard.time, "sleep", lambda _: None)
    monkeypatch.setattr(guard, "sample", lambda: sample(NOW + 10))
    monkeypatch.setattr(guard, "current_backend", lambda: True)
    monkeypatch.setattr(guard, "wait_healthy", Mock(return_value=True))
    monkeypatch.setattr(guard, "wait_online", Mock(return_value=True))
    cmd = Mock()
    monkeypatch.setattr(guard, "docker", cmd)
    return cmd


@pytest.mark.parametrize("key", list(guard.LIMITS))
def test_persistence_and_limits(db, key):
    data = {"maps_fd": 9420, key: guard.LIMITS[key]}
    populate(db, **data)
    assert guard.policy(db, sample(**data), CID) == "check_idle"
    assert guard.sustained(db, sample(**data)) == key
    assert guard.policy(db, sample(**data), "") == "observe_only"
    assert guard.policy(db, sample(**data), "b" * 64) == "container_changed"
    assert guard.policy(db, sample(**data, health="unhealthy"), CID) == "not_healthy"
    db.execute("DELETE FROM samples WHERE at=?", (NOW - 360,))
    assert guard.policy(db, sample(**data), CID) == "watching"


@pytest.mark.parametrize(
    "change",
    [
        {"start_ticks": 124},
        {"cid": "b" * 64},
        {"health": "starting"},
        {"maps_fd": 15999},
        {"started": "2026-12-30T09:00:00Z"},
        {"maps_fd": 12000, "stack_pairs": 38000},
    ],
)
def test_break_sequence(db, change):
    populate(db)
    db.execute("DELETE FROM samples WHERE at=?", (NOW - 360,))
    guard.record(db, sample(NOW - 360, **change))
    assert guard.policy(db, sample(), CID) == "watching"


def test_night_and_minimum_age(db):
    for hour, result in [
        (2, "wait_night"),
        (3, "check_idle"),
        (5, "check_idle"),
        (6, "wait_night"),
        (17, "wait_night"),
    ]:
        ts = NOW + (hour - 4) * 3600
        db.execute("DELETE FROM samples")
        for i in range(16):
            guard.record(db, sample(ts - i * 60))
        assert guard.policy(db, sample(ts), CID) == result
    db.execute("DELETE FROM samples")
    fresh = "2026-12-30T18:00:00Z"
    populate(db, started=fresh)
    assert guard.policy(db, sample(started=fresh), CID) == "young_gateway"


@pytest.mark.parametrize(
    "statement,reason",
    [
        ("INSERT INTO chat_deliveries VALUES({}-220,'sending')", "chat_active"),
        ("INSERT INTO agent_samples VALUES({}-2,'private')", "model_active"),
        ("INSERT INTO outbox VALUES('pending',{}+30,0)", "outbox_active"),
        ("INSERT INTO outbox VALUES('sending',0,0)", "outbox_active"),
        ("INSERT INTO relay_deliveries VALUES(0,{}-20)", "relay_active"),
        ("INSERT INTO sticker_auto_leases VALUES({}+35)", "sticker_active"),
        ("INSERT INTO agent_jobs VALUES('queued',{}+60)", "agent_active"),
        ("INSERT INTO agent_goals VALUES('running',0)", "goal_active"),
        ("INSERT INTO admin_jobs VALUES('running')", "admin_active"),
        ("DELETE FROM qq_observations", "unstable"),
        ("UPDATE state SET value=json_set(value,'$.until',{}+60) WHERE key='maintenance'", "maintenance"),
        (
            "UPDATE state SET value=json_set(value,'$.at',{}-150) WHERE key='last_transport_event'",
            "offline_or_stale",
        ),
        ("UPDATE state SET value=json_set(value,'$.at',{}-30) WHERE key='last_message_event'", "chat_active"),
    ],
)
def test_no_restart_while_busy(fake, tmp_path, db, statement, reason):
    populate(db)
    with closing(guard.bot_connection(tmp_path, write=True)) as bot, bot:
        bot.execute(statement.format(NOW))
    assert guard.restart_if_idle(db, sample(), tmp_path, CID) == reason
    assert not db.execute("SELECT * FROM attempts").fetchone()
    fake.assert_not_called()


def test_deployment_lock_and_late_message(fake, tmp_path, db, monkeypatch):
    populate(db)
    with guard.locked(tmp_path / "data/deploy.lock"):
        with pytest.raises(BlockingIOError):
            guard.restart_if_idle(db, sample(), tmp_path, CID)

    def arrive(*args):
        with closing(guard.bot_connection(tmp_path, write=True)) as bot, bot:
            bot.execute("INSERT INTO chat_deliveries VALUES(?,'sending')", (NOW + 5,))

    monkeypatch.setattr(guard.time, "sleep", arrive)
    assert guard.restart_if_idle(db, sample(), tmp_path, CID) == "chat_active"
    fake.assert_not_called()


def test_changed_backend_or_recovered_during_wait(fake, tmp_path, db, monkeypatch):
    populate(db)
    monkeypatch.setattr(guard, "sample", lambda: sample(NOW + 10, maps_fd=15200))
    assert guard.restart_if_idle(db, sample(), tmp_path, CID) == "conditions_changed"
    monkeypatch.setattr(guard, "current_backend", lambda: False)
    assert guard.restart_if_idle(db, sample(), tmp_path, CID) == "backend_changed"
    fake.assert_not_called()


def test_maintenance_ownership(fake, tmp_path):
    with guard.maintenance(tmp_path, "our-leak-guard") as blocked:
        assert not blocked
        with closing(guard.bot_connection(tmp_path, write=True)) as bot, bot:
            assert guard.state(bot, "qq_supervisor", "maintenance")["owner"] == "our-leak-guard"
            bot.execute(
                "UPDATE state SET value=? WHERE key='maintenance'",
                (json.dumps({"until": NOW + 60, "owner": "deploy"}),),
            )
    with closing(guard.bot_connection(tmp_path)) as bot:
        assert guard.state(bot, "qq_supervisor", "maintenance")["owner"] == "deploy"


@pytest.mark.parametrize("success", [True, False])
def test_single_persisted_attempt_even_when_docker_times_out(fake, tmp_path, db, success, monkeypatch):
    populate(db)
    monkeypatch.setattr(guard, "sample", Mock(side_effect=[sample(NOW + 10), clean_boot()]))

    def effect(*args, **kwargs):
        assert db.execute("SELECT result FROM attempts").fetchone()[0] == "unconfirmed"
        assert guard.policy(db, sample(), CID) == "manual_check"
        raise subprocess.TimeoutExpired("docker", 42)

    fake.side_effect = effect
    guard.wait_online.return_value = success
    assert guard.restart_if_idle(db, sample(), tmp_path, CID) == ("online" if success else "manual_check")
    fake.assert_called_once_with("restart", "--time", "25", CID, timeout=42)
    assert guard.policy(db, sample(NOW + 3600), CID) == ("cooldown" if success else "manual_check")
    assert guard.policy(db, sample(NOW + 8 * guard.DAY), CID) == ("watching" if success else "manual_check")
    with closing(guard.bot_connection(tmp_path)) as bot:
        assert not guard.state(bot, "qq_supervisor", "maintenance")["until"]


def test_maintenance_cleared_if_verification_crashes(fake, tmp_path, db):
    populate(db)
    guard.wait_healthy.side_effect = ValueError()
    with pytest.raises(ValueError):
        guard.restart_if_idle(db, sample(), tmp_path, CID)
    assert guard.policy(db, sample(), CID) == "manual_check"
    with closing(guard.bot_connection(tmp_path)) as bot:
        assert not guard.state(bot, "qq_supervisor", "maintenance")["until"]


def test_readiness_requires_after_restart_evidence(tmp_path, fake):
    with closing(guard.bot_connection(tmp_path)) as bot:
        assert guard.online(bot, NOW)
        assert not guard.online(bot, NOW + 1, since=NOW)


def test_report_retention_uses_current_process_only(db):
    guard.record(db, sample(NOW - 31 * guard.DAY))
    guard.record(db, sample(NOW - 120, pid=24))
    guard.record(db, sample(NOW - 60, maps_fd=15600))
    guard.record(db, sample())
    summary = guard.summary(db)
    assert summary["change_1h"]["maps_fd"] == 400 and summary["change_168h"]["samples"] == 2
    assert db.execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 3
    assert CID not in str(summary)


def test_manual_unblock_requires_verified_online_and_exact_attempt(fake, tmp_path, db, monkeypatch):
    old = NOW - 900
    with db:
        db.execute("INSERT INTO attempts VALUES(?, 'maps_fd', 'manual_check')", (old,))
    monkeypatch.setattr(guard, "identity", lambda: (CID, "updated", "36", "starting"))
    with pytest.raises(ValueError):
        guard.confirm_restored(db, tmp_path, old)
    monkeypatch.setattr(guard, "identity", lambda: (CID, "updated", "36", "healthy"))
    with pytest.raises(ValueError):
        guard.confirm_restored(db, tmp_path, old + 1)
    assert guard.policy(db, sample(), CID) == "manual_check"
    guard.confirm_restored(db, tmp_path, old)
    assert guard.policy(db, sample(), CID) == "cooldown"
    fake.assert_not_called()


def test_gateway_verification_requires_new_boot(monkeypatch):
    checks = iter(
        [(CID, "before", "30", "healthy"), (CID, "after", "36", "starting"), (CID, "after", "36", "healthy")]
    )
    monkeypatch.setattr(guard.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(guard, "identity", lambda: next(checks))
    assert guard.wait_healthy(CID, "before")
    assert not list(checks)
    monkeypatch.setattr(guard, "identity", lambda: ("b" * 64, "other", "45", "healthy"))
    assert not guard.wait_healthy(CID, "before")


def test_recovery_does_not_start_on_a_single_high_sample(fake, tmp_path, db):
    assert guard.tick(db, tmp_path, CID) == "watching"
    assert guard.summary(db)["last_restart"] is None
    fake.assert_not_called()


def test_realistic_baseline_and_nominal_timing(fake, tmp_path, db, monkeypatch):
    populate(db, maps_fd=9420, stack_pairs=19457, qq_anon_kib=550000)
    monkeypatch.setattr(
        guard, "sample", lambda: sample(NOW + 60, maps_fd=9420, stack_pairs=19457, qq_anon_kib=550000)
    )
    assert guard.tick(db, tmp_path, CID) == "watching"
    fake.assert_not_called()


def clean_boot(**overrides):
    fields = dict(
        started="2026-12-30T20:00:11Z",
        start_ticks=9999,
        maps_fd=2,
        stack_pairs=105,
        fd=311,
        qq_anon_kib=159000,
    )
    fields.update(overrides)
    return sample(NOW + 100, **fields)


def rising(db, *, baseline=None, recent=None):
    start = {"maps_fd": 9300, "stack_pairs": 19217}
    start.update(baseline or {})
    for i in range(16):
        guard.record(db, sample(NOW - 4 * 3600 + i * 60, **start))
    end = {"maps_fd": 9420, "stack_pairs": 19457}
    end.update(recent or {})
    populate(db, **end)
    return sample(**end)


@pytest.mark.parametrize(
    "change",
    [
        {"maps_fd": 9400},
        {"stack_pairs": 19400},
        {"threads": 2, "stack_pairs": 19300},
        {"threads": 400, "stack_pairs": 19457},
        {"pid": 300},
        {"start_ticks": 777},
        {"health": "starting"},
    ],
)
def test_no_paired_growth_from_noise_or_another_boot(db, change):
    current = rising(db, baseline=change)
    assert guard.policy(db, current, CID) == "watching"


def test_growth_must_be_sustained_not_one_spike(db):
    current = rising(db)
    assert guard.sustained(db, current) == guard.GROWTH
    db.execute("DELETE FROM samples WHERE at=?", (NOW - 600,))
    guard.record(db, sample(NOW - 600, maps_fd=9300, stack_pairs=19217))
    assert not guard.sustained(db, current)


def test_growth_requires_physical_pressure(fake, tmp_path, db, monkeypatch):
    incoming = rising(db)
    monkeypatch.setattr(guard, "sample", lambda: dict(incoming, at=NOW + 10))
    monkeypatch.setattr(guard, "stack_usage", lambda s: guard.PAIR_PRESSURE_KIB - 1)
    assert guard.restart_if_idle(db, incoming, tmp_path, CID) == "low_stack_pressure"
    fake.assert_not_called()
    assert not db.execute("SELECT 1 FROM attempts").fetchone()


@pytest.mark.parametrize(
    "new,charge,expected",
    [
        ({}, 1500, "online"),
        ({"maps_fd": 9300}, 1500, "still_high"),
        ({"stack_pairs": 19000}, 1500, "still_high"),
        ({}, 380000, "still_high"),
        ({"start_ticks": 123}, 1500, "manual_check"),
        ({"cid": "b" * 64}, 1500, "manual_check"),
    ],
)
def test_growth_recovery_verifies_resource_release_and_new_process(
    fake, tmp_path, db, monkeypatch, new, charge, expected
):
    incoming = rising(db)
    monkeypatch.setattr(guard, "sample", Mock(side_effect=[dict(incoming, at=NOW + 10), clean_boot(**new)]))
    monkeypatch.setattr(guard, "stack_usage", Mock(side_effect=[383540, charge]))
    assert guard.restart_if_idle(db, incoming, tmp_path, CID) == expected
    fake.assert_called_once_with("restart", "--time", "25", CID, timeout=42)
    details = guard.summary(db)["last_check"]
    assert details["before"]["stack_kib"] == 383540
    if expected == "manual_check":
        assert details["after"] is None
    else:
        assert details["after"]["stack_kib"] == charge
    assert guard.policy(db, sample(NOW + 400), CID) == (
        "cooldown" if expected == "online" else "manual_check"
    )


@pytest.mark.parametrize("reply", ["bad", "100 1000000000000 0", "19457 -1 0", "3 0 0"])
def test_bad_smaps_never_allows_restart(db, tmp_path, fake, monkeypatch, reply):
    incoming = rising(db)
    monkeypatch.setattr(guard, "sample", lambda: dict(incoming, at=NOW + 10))
    fake.return_value = reply
    with pytest.raises(ValueError):
        guard.restart_if_idle(db, incoming, tmp_path, CID)
    assert all(call.args[0] == "exec" for call in fake.call_args_list)
    assert not db.execute("SELECT 1 FROM attempts").fetchone()


def test_legacy_database_and_previous_attempt_stay_readable(db):
    db.execute("DROP TABLE checks")
    populate(db)
    db.execute("INSERT INTO attempts VALUES(?, 'maps_fd','unconfirmed')", (NOW,))
    assert guard.summary(db)["last_restart"][-1] == "unconfirmed"
    guard.init(db)
    guard.init(db)
    assert guard.policy(db, sample(), CID) == "manual_check"
    assert "last_check" not in guard.summary(db)


# Exercise the exact in-container probes on a throwaway Linux process. The
# child's own anonymous memory has the same layout as the observed mappings.
HOLDER = r"""
import ctypes, mmap, os, sys
n=int(sys.argv[1])
fds=[os.open("/proc/self/maps",os.O_RDONLY) for _ in range(n)]
if n:
    page=mmap.PAGESIZE
    stride=8*1024*1024+page
    mem=mmap.mmap(-1,n*2*stride+page,flags=mmap.MAP_ANONYMOUS|mmap.MAP_PRIVATE)
    base=ctypes.addressof(ctypes.c_char.from_buffer(mem))
    protect=ctypes.CDLL(None).mprotect
    for i in range(n*2+1):
        if protect(ctypes.c_void_p(base+i*stride),ctypes.c_size_t(page),0)!=0:
            raise OSError("guard page")
        if i<n*2:
            mem[i*stride+page:i*stride+6*page]=bytes(5*page)
print("ready",flush=True)
sys.stdin.readline()
"""


def process_sample(n):
    with subprocess.Popen(
        [sys.executable, "-BI", "-c", HOLDER, str(n)],
        stdout=subprocess.PIPE,
        stdin=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            assert child.stdout.readline().strip() == "ready"
            proc = subprocess.check_output(
                [
                    "bash",
                    "-euo",
                    "pipefail",
                    "-c",
                    "p=/proc/$1" + "\n" + guard.COUNTERS,
                    "check",
                    str(child.pid),
                ],
                text=True,
            )
            measured = dict(zip(guard.METRICS[:-1], map(int, proc.split()), strict=True))
            out = subprocess.check_output(
                ["bash", "-c", guard.STACK_PROBE, "probe", str(child.pid), str(measured["start_ticks"])],
                text=True,
            )
            pairs, rss, swap = map(int, out.split())
            assert pairs == measured["stack_pairs"]
            measured["stack_kib"] = rss + swap
            return measured
        finally:
            child.stdin.close()
            child.wait(timeout=10)


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or os.sysconf("SC_PAGESIZE") != 4096,
    reason="Linux 4 KiB pages required",
)
def test_real_proc_release():
    before = process_sample(16)
    after = process_sample(0)
    assert before["maps_fd"] == 16 and before["stack_pairs"] >= 32
    assert before["stack_kib"] >= 32 * 20
    assert after["maps_fd"] == 0 and guard.released(guard.GROWTH, before, after)
