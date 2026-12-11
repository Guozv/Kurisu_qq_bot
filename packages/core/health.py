"""Read worker heartbeats without running application schema initialization."""
import json
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

from packages.core.config import Settings

WORKER_START = Path("/tmp/kurisu-background-started")
LIMITS = {"steam": 7500, "steam_catalog": 7500, "ddl": 90, "maintenance": 900}


def check_health(path, limits, *, since=0, now=None):
    now = time.time() if now is None else now
    path = Path(path)
    uri = path.resolve().as_uri() + "?mode=ro"
    wal = Path(str(path) + "-wal")
    rows = {}
    try:
        # No WAL: immutable reads do not create empty WAL/SHM files. Retry if
        # a writer publishes a WAL during this read to avoid a stale snapshot.
        for _ in range(2):
            has_wal = wal.exists() and wal.stat().st_size > 0
            with closing(sqlite3.connect(uri if has_wal else uri + "&immutable=1",
                                         uri=True, timeout=1)) as conn:
                conn.execute("PRAGMA query_only=ON")
                rows = dict(conn.execute("SELECT key,value FROM state WHERE namespace='health'"))
            if has_wal or not wal.exists() or wal.stat().st_size == 0:
                break
        result = {}
        for name, limit in limits.items():
            row = json.loads(rows.get(name, "{}"))
            age = now - row.get("at", 0)
            valid = 0 <= age < limit and row.get("at", 0) >= since
            result[name] = row.get("status", "unknown") if valid else "stale"
        return result
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return {name: "unavailable" for name in limits}


def main():
    if sys.argv[1] == "worker":
        try:
            since = float(WORKER_START.read_text())
        except (OSError, ValueError):
            raise SystemExit(1) from None
        limits = LIMITS
    else:
        since = 0
        limits = {sys.argv[1]: float(sys.argv[2])}
    states = check_health(Settings().database_path, limits, since=since)
    print(" ".join(f"{name}={state}" for name, state in states.items()))
    raise SystemExit(int(any(s in {"stale", "error", "unavailable", "unknown"} for s in states.values())))


if __name__ == "__main__":
    main()
