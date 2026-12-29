"""Transient private patrol rows must not enter seven-day backup retention."""
from contextlib import closing
import sqlite3

from packages.core.db import Database
from packages.core.maintenance import backup


def test_patrol_temporary_data_is_not_archived(tmp_path):
    db = Database(tmp_path / "bot.db")
    for table in ("patrol_requests", "patrol_pending_events"):
        db.execute_script(f"CREATE TABLE {table}(data TEXT); INSERT INTO {table} VALUES('preview-only-test');")
    db.set_state("features", "test", True)
    path = backup(db, tmp_path / "backups", "2030-01-01")
    with closing(sqlite3.connect(path)) as archived, closing(db.connect()) as live:
        for table in ("patrol_requests", "patrol_pending_events"):
            assert not archived.execute(f"SELECT * FROM {table}").fetchone()
            assert live.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 1
        assert archived.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert archived.execute("SELECT count(*) FROM state WHERE namespace='features'").fetchone()[0] == 1
    assert b"preview-only-test" not in path.read_bytes()
