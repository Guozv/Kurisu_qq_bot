import json
import time

import pytest

from packages.core import agent_metrics, chat_runtime
from packages.core.db import Database
from scripts.rollout_metrics import snapshot


def test_report_is_content_free_and_uses_a_closed_half_open_window(tmp_path):
    path = tmp_path / "synthetic.sqlite3"
    db = Database(path)
    db.execute_script(chat_runtime.SCHEMA + agent_metrics.SQL)
    start = int(time.time()) - 100000
    with db.transaction() as c:
        chat_runtime.record(c, 201, 301, "compression", "ignored", now=start)
        chat_runtime.record(c, 201, 301, "compression", "contradictory_ignorable_payload", now=start+1)
        chat_runtime.record(c, 201, 301, "compression", "done", now=start+86400)
        chat_runtime.record(c, 201, 301, "expiry", "unprocessed", n=3, now=start+10)
        c.execute("INSERT INTO agent_samples(at,source,stage,ms,turn) VALUES(?,'direct','queue',250,'PRIVATE')",
                  (start+80,))
        c.execute("INSERT INTO agent_timing_minutes VALUES(201,401,?,'monitor','sqlite_tx',42,'{}')",
                  (start+80,))
    result = snapshot(path, start, 24)
    assert result["contradiction_pct"] == 50
    assert result["expired_unprocessed"] == 3
    assert result["queue"] == {"samples": 1, "p95_ms": 250}
    assert result["sqlite_rows"] == 1 and result["sqlite_grouped"] == 42
    assert "PRIVATE" not in json.dumps(result)
    with pytest.raises(ValueError, match="window still open"):
        snapshot(path, start, 168)
