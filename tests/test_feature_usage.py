from contextlib import closing
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import time

import pytest

from apps.qqbot.router import Request
from packages.core.admin_management import process
from packages.core.agent_registry import Tool, Turn
from packages.core.bot_management_actions import execute_admin_action
from packages.core.db import Database
from packages.platform import usage
from test_admin_management import client, env as env, login


def test_buffer_adds_across_flushes_and_retries_without_idle_io(tmp_path, monkeypatch):
    db = Database(tmp_path / "bot.db")
    original = db.connect
    connect = Mock(side_effect=OSError("offline"))
    monkeypatch.setattr(db, "connect", connect)
    usage.flush(db)
    usage.record(db, "plugin", "quiz", time.monotonic() - 1, True)
    connect.assert_not_called()
    usage.flush(db)
    connect.assert_called_once()
    monkeypatch.setattr(db, "connect", original)
    with pytest.raises(ValueError, match="private text"):
        with usage.measure(db, "plugin", "quiz"):
            raise ValueError("private text")
    usage.flush(db)
    usage.record(db, "plugin", "quiz", time.monotonic(), True)
    usage.flush(db)
    with closing(db.connect()) as c:
        (row,) = c.execute("SELECT * FROM feature_usage_daily")
    assert set(row.keys()) == {"day", "kind", "name", "calls", "successes", "failures", "elapsed_ms"}
    assert row["elapsed_ms"] >= 1000 and row["day"] == usage._today().isoformat()
    assert (row["calls"], row["successes"], row["failures"]) == (3, 2, 1)
    assert "private text" not in str(dict(row))
    connect.reset_mock()
    monkeypatch.setattr(db, "connect", connect)
    usage.flush(db)
    connect.assert_not_called()


async def test_global_summary_is_authorized_read_only_and_uses_beijing_days(env, monkeypatch):
    assert usage.BEIJING.utcoffset(None) == timedelta(hours=8)
    today = date(2026, 1, 1)
    for age in [30, 29, 7, 6, 0]:
        monkeypatch.setattr(usage, "_today", lambda age=age: today - timedelta(days=age))
        usage.record(env.db, "tool", "read_hub", time.monotonic(), age == 0)
    usage.flush(env.db)
    with usage.measure(env.db, "plugin", "quiz"):
        pass
    path = "/api/workspace/runtime/usage"
    async with client(env) as c:
        assert (await c.get(path)).status_code == 401
        headers = await login(c)
        assert (await c.post(path, json={}, headers=headers)).status_code == 405
        assert (await c.get(path + "?days=8")).status_code == 422
        for days, expected in ((7, 2), (30, 4)):
            result = (await c.get(f"{path}?days={days}")).json()
            assert result["start"] == (today - timedelta(days=days - 1)).isoformat()
            assert result["end"] == "2026-01-01"
            (item,) = result["items"]
            assert item["successes"] == 1 and item["failures"] == expected - 1
            assert item["calls"] == expected


async def test_plugin_quiz_tools_and_admin_use_only_registered_identifiers(env):
    secret = "private-payload"
    app = env.router
    req = Request(800, 900, "private", 900, "#ping " + secret, message_id="123")
    assert "pong" in await app.handle(req)
    assert await app.handle(Request(800, 900, "group", 101, "#竞猜", message_id="124"))
    app.set_feature("example", False)
    assert "关闭" in await app.handle(Request(800, 900, "private", 900, "#ping", message_id="125"))

    handler = AsyncMock(side_effect=[{"ok": False, "error": secret}, {"ok": True, "data": secret}])
    tool = Tool("test", "test_tool", "test", {}, [], handler)
    turn = Turn(SimpleNamespace(db=app.db, settings=app.settings), req, None, catalog=[tool])
    turn.allowed = lambda: True
    for number in range(3):
        await turn.call(tool, "{}", number)
    assert handler.await_count == 2
    turn.record(secret, 4, time.monotonic(), "blocked")

    await execute_admin_action(
        app, {"action": "feature", "params": {"feature": "example", "enabled": True}}, secret
    )
    env.store.submit(secret, "group.add", {"group": "7654321"})
    await process(app)
    await process(app)
    usage.flush(app.db)
    result = usage.summary(app.db, 7)
    assert secret not in str(result) and "7654321" not in str(result)
    counts = {(r["kind"], r["name"]): (r["successes"], r["failures"]) for r in result["items"]}
    assert counts == {
        ("plugin", "quiz"): (1, 0),
        ("plugin", "example"): (1, 0),
        ("tool", "test_tool"): (1, 1),
        ("admin", "feature"): (1, 0),
        ("admin", "group.add"): (1, 0),
    }


def test_shutdown_waits_for_an_inflight_flush_and_keeps_new_calls(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    db = Database(tmp_path / "bot.db")
    entered, resume = Event(), Event()
    connect = db.connect

    def paused():
        entered.set()
        assert resume.wait(5)
        return connect()

    usage.record(db, "plugin", "quiz", time.monotonic(), True)
    monkeypatch.setattr(db, "connect", paused)
    with ThreadPoolExecutor(max_workers=2) as pool:
        periodic = pool.submit(usage.flush, db)
        assert entered.wait(5)
        usage.record(db, "plugin", "quiz", time.monotonic(), False)
        shutdown = pool.submit(usage.flush, db)
        resume.set()
        periodic.result()
        shutdown.result()
    (row,) = usage.summary(db, 7)["items"]
    assert row["calls"] == 2 and row["successes"] == row["failures"] == 1


def test_failed_batch_rolls_back_before_retry(tmp_path):
    db = Database(tmp_path / "bot.db")
    with db.transaction() as c:
        c.execute("""CREATE TRIGGER reject BEFORE INSERT ON feature_usage_daily
                     WHEN NEW.name = 'quiz' BEGIN SELECT RAISE(ABORT, 'offline'); END""")
    for key in ("steam", "quiz"):
        usage.record(db, "plugin", key, time.monotonic(), True)
    usage.flush(db)
    assert usage.summary(db, 7)["items"] == []
    with db.transaction() as c:
        c.execute("DROP TRIGGER reject")
    usage.flush(db)
    assert [r["calls"] for r in usage.summary(db, 7)["items"]] == [1, 1]
