"""Real file-backed migration, mixed snapshots, failure and compression checks."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from packages.core import agent_metrics, gpt_recovery
from packages.core.agent_metrics import Metrics, foreground_budget, measure
from packages.core.db import Database
from packages.platform import migrations, timings
from scripts.bench_agent_timings import replay


def settings(owner=900):
    return SimpleNamespace(bot_qq=800, owner_qq=owner)


@pytest.fixture
def metrics(tmp_path):
    return Metrics(settings(), Database(tmp_path / "bot.db"))


def sample(data, stage, source="direct"):
    return next(row for row in data["samples"] if row["stage"] == stage and row["source"] == source)


def test_upgrade_keeps_legacy_rows_and_combines_weights_across_windows(tmp_path, monkeypatch):
    path = tmp_path / "existing.db"
    now = int(time.time() // 60) * 60 + 30
    monkeypatch.setattr(agent_metrics, "time", SimpleNamespace(time=lambda: now))
    with monkeypatch.context() as m:
        m.setattr(migrations, "MIGRATIONS", tuple(x for x in migrations.MIGRATIONS if x[0] != 5))
        legacy = Metrics(settings(), Database(path))
        with legacy.db.transaction() as c:
            c.executemany(
                "INSERT INTO agent_samples(bot,owner,source,stage,at,ms,outcome) "
                "VALUES (800,900,'direct','sqlite_tx',?,?,'ok')",
                [(now, 0.1), (now - 2 * 86400, 25), (now - 31 * 86400, 600)],
            )
    metrics = Metrics(settings(), Database(path))
    for _ in range(2):
        with metrics.track("direct"):
            for _ in range(47):
                measure("sqlite_tx", 1.15, outcome="success")
        metrics.timings.flush()
    with metrics.track("direct"):
        measure("sqlite_tx", 99.99)
        measure("sqlite_tx", 100)
        measure("sqlite_tx", 101)
        measure("sqlite_tx", 0.01, outcome="failed")
        measure("sqlite_tx", 200, outcome="timeout")
        measure("sqlite_wait", 4)
        measure("tool", 1)
        measure("send", 0.3)
    with metrics.track("agent"):
        measure("sqlite_tx", 2)
    metrics.timings.record(now - 29 * 86400, "direct", "sqlite_tx", 11)
    metrics.timings.flush()
    with closing(metrics.db.connect()) as c:
        assert c.execute("SELECT count(*) FROM agent_samples WHERE turn IS NULL").fetchone()[0] == 3
        assert c.execute("SELECT count(*) FROM agent_samples WHERE turn IS NOT NULL").fetchone()[0] == 6
        rows = c.execute("SELECT * FROM agent_timing_minutes").fetchall()
        assert len(rows) == 4
        tx = next(row for row in rows if row["samples"] == 95)
        assert tx["minute"] == now - 30 and tx["source"] == "direct" and tx["stage"] == "sqlite_tx"
        assert json.loads(tx["bins"]) == {"11": 94, "1000": 1}
        assert "turn" not in tx.keys()
    one = metrics.summary(1)
    values = sample(one, "sqlite_tx")
    assert (values["count"], values["failures"], values["slow"]) == (100, 2, 3)
    assert (values["p50"], values["p95"], values["p99"]) == (1.1, 1.1, 101)
    assert sample(one, "sqlite_tx", "agent")["count"] == 1
    assert sample(one, "sqlite_wait")["p95"] == 4
    assert sample(metrics.summary(7), "sqlite_tx")["count"] == 101
    assert sample(metrics.summary(30), "sqlite_tx")["count"] == 102
    assert Metrics(settings(901), metrics.db).summary(30)["samples"] == []


def test_busy_writer_defers_detail_without_delaying_or_downgrading_terminal(metrics):
    def contended():
        with gpt_recovery.scope("same"), metrics.track("direct"), foreground_budget() as budget:
            budget.used = 1
            measure("sqlite_wait", 0.4)
            measure("sqlite_tx", 123)
            measure("gpt_call", 44, outcome="connect")

    with ThreadPoolExecutor(max_workers=1) as pool:
        with metrics.db.transaction():
            pool.submit(contended).result(timeout=1)
    with gpt_recovery.scope("same"), metrics.track("direct"):
        measure("gpt_call", 55, outcome="ok")
        measure("send", 99, outcome="failed")
    metrics.timings.flush()
    metrics.timings.flush()
    info = metrics.summary()
    assert sample(info, "sqlite_wait")["count"] == sample(info, "sqlite_tx")["count"] == 1
    assert sample(info, "gpt_call")["failures"] == 1
    assert info["foreground"]["requests"] == info["foreground"]["turns"] == 1
    assert info["gpt_health"]["successes"] == info["gpt_health"]["requests"] == 1


def test_sqlite_only_tracks_no_writes_and_rollback_retries_all_rows(metrics, monkeypatch):
    with metrics.db.transaction() as c:
        c.execute("""CREATE TRIGGER reject BEFORE INSERT ON agent_timing_minutes
                     WHEN NEW.stage='sqlite_tx' BEGIN SELECT RAISE(ABORT,'offline'); END""")
    connect = Mock(wraps=metrics.db.connect)
    monkeypatch.setattr(metrics.db, "connect", connect)
    for _ in range(20):
        with metrics.track("direct"):
            measure("sqlite_wait", 0.01)
            measure("sqlite_tx", 5.41)
    connect.assert_not_called()
    metrics.timings.flush()
    with metrics.db.transaction() as c:
        assert not c.execute("SELECT 1 FROM agent_timing_minutes").fetchone()
        c.execute("DROP TRIGGER reject")
    with metrics.track("direct"):
        measure("sqlite_wait", 1)
    metrics.timings.flush()
    connect.reset_mock()
    metrics.timings.flush()
    connect.assert_not_called()
    result = metrics.summary()
    assert sample(result, "sqlite_wait")["count"] == 21
    assert sample(result, "sqlite_tx")["count"] == 20


def test_shutdown_waits_for_periodic_and_collects_concurrent_updates(metrics, monkeypatch):
    entered, resume = Event(), Event()
    connect = metrics.db.connect

    def pause():
        entered.set()
        assert resume.wait(5)
        return connect()

    with metrics.track("maintenance"):
        measure("sqlite_tx", 4)
    monkeypatch.setattr(metrics.db, "connect", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        periodic = pool.submit(metrics.timings.flush)
        assert entered.wait(5)
        with metrics.track("maintenance"):
            measure("sqlite_tx", 5)
        shutdown = pool.submit(metrics.timings.flush)
        resume.set()
        periodic.result()
        shutdown.result()
    result = sample(metrics.summary(), "sqlite_tx", "maintenance")
    assert (result["count"], result["p50"], result["p95"]) == (2, 4, 5)


def test_purge_is_scoped_and_never_deletes_legacy_samples(metrics):
    old = time.time() - 31 * 86400
    with metrics.db.transaction() as c:
        c.executemany(
            "INSERT INTO agent_timing_minutes VALUES(800,?,?,'agent','sqlite_wait',1,'{\"1\":1}')",
            [(900, old), (901, old)],
        )
        c.execute("INSERT INTO agent_samples(bot,owner,at,stage) VALUES(800,900,?,'sqlite_wait')", (old,))
    metrics.timings.flush()
    with closing(metrics.db.connect()) as c:
        assert [x[0] for x in c.execute("SELECT owner FROM agent_timing_minutes")] == [901]
        assert c.execute("SELECT count(*) FROM agent_samples").fetchone()[0] == 1


def test_exact_ranks_spill_and_token_semantics(metrics, monkeypatch):
    monkeypatch.setattr(timings.Percentiles, "_LIMIT", 64)
    with metrics.track("direct"):
        for i in range(1000, 0, -1):
            measure("gpt", i + 0.45, first_ms=i / 2, input_tokens=1, output_tokens=0)
        measure("qwen", None)
        measure("qwen", 0)
    with metrics.track("agent"):
        for _ in range(100):
            measure("gpt", 1, first_ms=1)
    data = metrics.summary(30)
    gpt = sample(data, "gpt")
    assert (gpt["p50"], gpt["p95"], gpt["p99"]) == tuple(round(i + 0.45, 1) for i in (500, 950, 990))
    assert (gpt["input"], gpt["output"], gpt["first"]) == (1000, 0, 475)
    assert data["gpt_health"]["first_ms_p95"] == 472.5
    qwen = sample(data, "qwen")
    assert (qwen["input"], qwen["output"], qwen["count"], qwen["p95"]) == (None, None, 2, 0)


def test_timing_storage_reduces_rows_and_bytes_by_at_least_80_percent(tmp_path):
    stats = replay(tmp_path, minutes=240)
    assert stats["observations"] == 15000
    assert stats["stored_rows"] * 5 <= stats["observations"]
    assert stats["compact_bytes"] * 5 <= stats["raw_bytes"]


def test_untagged_history_is_bounded_and_private(metrics):
    with metrics.db.transaction() as c:
        c.executemany(
            "INSERT INTO agent_samples(bot,owner,source,stage,ms,at) VALUES(800,900,?,'turn',80,?)",
            [(None, time.time()), ("unregistered-source", time.time()), ("direct", time.time())],
        )
    info = metrics.summary()
    assert len(info["samples"]) == 2
    assert sample(info, "turn", "legacy")["count"] == 2
    assert "unregistered-source" not in json.dumps(info)


def test_prolonged_outage_keeps_recording_bounded(metrics, monkeypatch):
    monkeypatch.setattr(timings, "_MAX_BUCKETS", 3)
    monkeypatch.setattr(timings, "_MAX_DETAILS", 4)
    with monkeypatch.context() as m:
        m.setattr(metrics.db, "connect", Mock(side_effect=OSError("offline")))
        for i in range(100):
            metrics.timings.record(time.time() - (100 - i) * 60, "direct", "sqlite_tx", i)
            with metrics.track("direct"):
                measure("sqlite_wait", 100)
            metrics.timings.flush()
    metrics.timings.flush()
    result = metrics.summary()
    assert sample(result, "sqlite_wait")["count"] == 4
    assert sample(result, "sqlite_tx")["count"] == 3
    assert sample(result, "sqlite_tx")["p50"] == 98
