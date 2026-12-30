import asyncio
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from packages.core.db import Database
from packages.core.health import check_health
from packages.core.worker import ownership, serve


async def test_timeout_and_sync_block_do_not_delay_sibling_or_overlap(tmp_path):
    settings = SimpleNamespace(data_dir=tmp_path, database_path=tmp_path / "db", owner_qq=0)
    stop = asyncio.Event()
    entered, finished = threading.Event(), threading.Event()
    samples = []

    def slow(settings, db):
        async def tick():
            entered.set()
            time.sleep(.3)
            finished.set()
        return tick, 10, .05

    def fast(settings, db):
        async def tick():
            if entered.is_set() and not finished.is_set():
                samples.append(threading.get_ident())
        return tick, .02, 2

    db = Database(settings.database_path)
    runner = asyncio.create_task(serve({"slow": slow, "fast": fast}, settings, stop))
    try:
        for _ in range(150):
            await asyncio.sleep(.02)
            if db.get_state("health", "slow", {}).get("error") == "TimeoutError":
                break
        assert len(samples) >= 2
        assert db.get_state("health", "slow")["error"] == "TimeoutError"
        assert db.get_state("health", "fast")["status"] == "ok"
        with pytest.raises(RuntimeError, match="already has a worker"), ownership(tmp_path / "worker-locks", "slow"):
            pass
    finally:
        stop.set()
        await asyncio.wait_for(runner, 3)


def test_signal_drains_independent_loops_and_releases_file_owners(tmp_path):
    program = """
import asyncio,sys
from pathlib import Path
from types import SimpleNamespace
from packages.core.worker import serve
p=Path(sys.argv[1]);s=SimpleNamespace(data_dir=p,database_path=p/'db',owner_qq=0)
def build(name):
 def factory(settings,db):
  async def tick():
   (p/name).touch()
   try: await asyncio.sleep(60)
   finally: (p/(name+'.done')).touch()
  return tick,1,45
 return factory
asyncio.run(serve({n:build(n) for n in ('a','b')},s))
"""
    proc = subprocess.Popen([sys.executable, "-c", program, str(tmp_path)])
    try:
        for _ in range(200):
            if all((tmp_path / n).exists() for n in ("a", "b")):
                break
            time.sleep(.025)
        assert (tmp_path / "b").exists()
        os.kill(proc.pid, signal.SIGTERM)
        assert proc.wait(timeout=5) == 0
        assert all((tmp_path / (n + ".done")).exists() for n in ("a", "b"))
        with ownership(tmp_path / "worker-locks", "a"):
            pass
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_heartbeat_read_only_and_sees_committed_wal(tmp_path):
    path = tmp_path / "bot.sqlite3"
    assert check_health(path, {"ddl": 90}) == {"ddl": "unavailable"}
    assert not list(tmp_path.iterdir())
    db = Database(path)
    db.set_state("health", "ddl", {"at": 90, "status": "ok"})
    before = {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
    assert check_health(path, {"ddl": 90}, since=80, now=100) == {"ddl": "ok"}
    assert before == {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
    with sqlite3.connect(path) as hold:
        hold.execute("PRAGMA wal_autocheckpoint=0")
        db.set_state("health", "ddl", {"at": 101, "status": "error"})
        assert check_health(path, {"ddl": 90}, now=102) == {"ddl": "error"}
        assert check_health(path, {"ddl": 90}, since=102, now=103) == {"ddl": "stale"}


async def test_backup_crosses_midnight_and_restores_committed_state(tmp_path, monkeypatch):
    from datetime import datetime
    from packages.core import maintenance
    db = Database(tmp_path / "db")
    current = [datetime(2026, 1, 1, 23, 59)]
    class Clock:
        @staticmethod
        def now(zone):
            return current[0].replace(tzinfo=zone)
    monkeypatch.setattr(maintenance, "datetime", Clock)
    settings = SimpleNamespace(data_dir=tmp_path, timezone="UTC")
    tick, _, _ = maintenance.task(settings, db)
    db.set_state("fixture", "value", 1)
    assert await tick() == "ok"
    current[0] = datetime(2026, 1, 2)
    db.set_state("fixture", "value", 2)
    await tick()
    await tick()
    backups = sorted((tmp_path / "backups").glob("*.sqlite3"))
    assert len(backups) == 2
    for index, path in enumerate(backups, 1):
        with sqlite3.connect(path) as conn:
            assert conn.execute("PRAGMA quick_check").fetchone() == ("ok",)
            assert conn.execute("SELECT value FROM state WHERE namespace='fixture'").fetchone() == (str(index),)


async def test_failed_reporting_never_restarts_ticks_or_changes_business_backoff(monkeypatch, caplog):
    from packages.core.worker import run_worker

    stop = asyncio.Event()
    ticks, health, notices, delays = [], [], [], []

    async def tick():
        ticks.append(len(ticks) + 1)
        if len(ticks) in (1, 2, 3, 5):
            raise ValueError("private tick contents")
        if len(ticks) == 6:
            stop.set()
        return "idle"

    def heartbeat(namespace, name, value):
        health.append((namespace, name, value["status"], value.get("error")))
        if len(ticks) <= 4:
            raise sqlite3.OperationalError("private database contents")

    def alert(*args):
        notices.append((len(ticks), args))
        raise RuntimeError("private alert contents")

    async def capture_delay(wait, timeout):
        wait.close()
        delays.append(timeout)
        raise TimeoutError

    monkeypatch.setattr(asyncio, "wait_for", capture_delay)
    db = SimpleNamespace(set_state=heartbeat, enqueue=alert)
    await run_worker("fixture", tick, 10, SimpleNamespace(owner_qq=99), db, stop=stop)

    assert ticks == [1, 2, 3, 4, 5, 6]
    assert health == [("health", "fixture", "error", "ValueError") if i in (1, 2, 3, 5)
                      else ("health", "fixture", "idle", None) for i in ticks]
    assert len(notices) == 1 and notices[0][0] == 3
    assert notices[0][1][1:3] == ("private", 99)
    assert delays[:3] == [20, 40, 80] and delays[4] == 20
    assert all(0 < delays[i] <= 10 for i in (3, 5))
    assert "private" not in caplog.text
    assert caplog.text.count("Heartbeat write failed") == 4
    assert caplog.text.count("Health alert enqueue failed") == 1
