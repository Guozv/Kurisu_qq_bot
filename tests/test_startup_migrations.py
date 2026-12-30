"""Existing stores and newer binaries can share additive migration history."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3

import pytest

from packages.core.db import Database
from packages.platform import migrations


def test_existing_records_and_parallel_startup(tmp_path):
    path = tmp_path / "existing.db"
    with closing(sqlite3.connect(path)) as c:
        c.executescript("""
            CREATE TABLE admin_jobs (bot INTEGER, id TEXT, state TEXT, PRIMARY KEY(bot,id));
            INSERT INTO admin_jobs VALUES(1,'previous','done');
            CREATE TABLE agent_action_claims(bot INTEGER, owner INTEGER, mid TEXT, created REAL,
                                             PRIMARY KEY(bot,owner,mid));
            INSERT INTO agent_action_claims VALUES(1,2,'m',0);
        """)
    with ThreadPoolExecutor(max_workers=3) as pool:
        db, *_ = list(pool.map(Database, [path] * 3))
    with closing(db.connect()) as c:
        assert tuple(c.execute("SELECT state,result_data FROM admin_jobs").fetchone()) == ("done", "{}")
        assert c.execute("SELECT mid FROM agent_action_claims").fetchone()[0] == "m"
        assert c.execute("SELECT count(*) FROM kurisu_migrations").fetchone()[0] == len(migrations.MIGRATIONS)
        assert c.execute("SELECT count(*) FROM feature_usage_daily").fetchone()[0] == 0
        assert c.execute("PRAGMA quick_check").fetchone()[0] == "ok"


def test_migration_failure_never_advances_or_leaves_partial_schema(tmp_path, monkeypatch):
    path = tmp_path / "fresh.db"
    db = Database(path)

    def broken(c):
        c.execute("CREATE TABLE incomplete (id INTEGER)")
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(migrations, "MIGRATIONS", (*migrations.MIGRATIONS, (999, "broken", broken)))
    with pytest.raises(RuntimeError, match="synthetic"):
        Database(path)
    with closing(db.connect()) as c:
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='incomplete'").fetchone()
        assert not c.execute("SELECT 1 FROM kurisu_migrations WHERE version=999").fetchone()
        with pytest.raises(RuntimeError, match="transaction"):
            migrations.apply(c)
