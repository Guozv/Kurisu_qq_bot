"""Image diagnostics using only disposable local state."""

import time
from contextlib import closing
from types import SimpleNamespace

from packages.core import vision_diagnostics as vision
from packages.core.chat import ConversationScope
from packages.core.db import Database
from test_admin_management import client, env as env, login

URL = "/api/workspace/vision"
GROUP = ConversationScope(800, "group", 101)
PRIVATE = ConversationScope(800, "private", 900)
SAMPLE = {
    "mode": "quote", "candidates": 3, "quote": 2, "focus": True, "requested": 2, "sent": 2,
    "cache_hits": 1, "lookups": 2, "calls": 1, "elapsed_ms": 127, "extra_calls": 1, "model_calls": 2,
}


def test_content_free_and_nonblocking(tmp_path):
    db = Database(tmp_path / "local.sqlite")
    with db.transaction() as c:
        vision.purge(c, time.time())
    sentinel = "https://example.invalid/private.jpg"
    vision.record(db, GROUP, dict(SAMPLE, mode=sentinel, reason=sentinel, content=sentinel, url=sentinel,
                                  image_id=sentinel, failed=-1, model_calls=sentinel, extra_calls=True))
    with db.transaction() as c:
        row = dict(c.execute("SELECT * FROM vision_diagnostics").fetchone())
        assert sentinel not in str(row) and "image_id" not in row and "content" not in row
        assert row["reason"] == "other" and row["mode"] == "none" and row["model_calls"] is None
        assert row["failed"] == row["extra_calls"] == 0
        start = time.monotonic()
        vision.record(db, GROUP, SAMPLE)
        assert time.monotonic() - start < 1
        assert c.execute("SELECT count(*) FROM vision_diagnostics").fetchone()[0] == 1


async def test_authorized_scopes_and_filtering(env):
    for scope in (GROUP, PRIVATE, ConversationScope(800, "private", 901), ConversationScope(801, "group", 101)):
        vision.record(env.db, scope, SAMPLE)
    vision.record(env.db, ConversationScope(800, "group", 102),
                  {"mode": "tool", "failed": 1, "requested": 1, "reason": "timeout"}, auto_reply=True)
    async with client(env) as c:
        assert (await c.get(URL)).status_code == 401
        await login(c)
        for query in ("?days=30", "?scene=wrong", "?group=-1", "?scene=private&group=101"):
            assert (await c.get(URL + query)).status_code == 422
        assert (await c.get(URL + "?group=999")).status_code == 403
        result = (await c.get(URL)).json()
        s = result["summary"]
        assert s["total"] == 3 and s["with_images"] == 2 and s["model_calls"] is None
        assert s["cache_hits"] == 2 and s["requested"] == 5 and s["calls"] == 2 and s["lookups"] == 4
        assert s["quoted"] == s["focus"] == s["extra_calls"] == 2
        assert result["reasons"] == {"timeout": 1}
        assert (await c.get(URL + "?scene=group")).json()["summary"]["total"] == 2
        auto = (await c.get(URL + "?scene=auto&group=102")).json()["recent"]
        assert len(auto) == 1 and auto[0]["group"] == "102" and auto[0]["auto_reply"]
        private = (await c.get(URL + "?scene=private")).json()
        assert len(private["recent"]) == 1 and private["summary"]["model_calls"] == 2
        trace = private["recent"][0]
        assert trace["group"] is None and "target" not in trace and "bot" not in trace
        assert SAMPLE.items() <= trace.items()
        env.db.set_state("access", "groups", [101])
        assert (await c.get(URL + "?group=102")).status_code == 403
        assert (await c.get(URL + "?scene=auto")).json()["recent"] == []
        env.db.set_state("personal_delivery", "active", {"bot": 800, "owner": 901})
        assert (await c.get(URL)).status_code == 403


async def test_rolling_windows_retention_and_list_limit(env, monkeypatch):
    now = time.time()
    monkeypatch.setattr(vision, "time", SimpleNamespace(time=lambda: now))
    vision.record(env.db, PRIVATE, SAMPLE)
    with env.db.transaction() as c:
        c.execute("UPDATE vision_diagnostics SET at=?", (now - 8*vision.DAY,))
    vision.record(env.db, GROUP, SAMPLE)
    with env.db.transaction() as c:
        assert c.execute("SELECT count(*) FROM vision_diagnostics").fetchone()[0] == 1
        c.execute("UPDATE vision_diagnostics SET at=?", (now - 2*vision.DAY,))
    for _ in range(51):
        vision.record(env.db, GROUP, SAMPLE)
    async with client(env) as c:
        await login(c)
        day = (await c.get(URL)).json()
        assert day["summary"]["total"] == 51 and len(day["recent"]) == 50
        week = (await c.get(URL + "?days=7")).json()
        assert week["summary"]["total"] == 52 and week["summary"]["avg_ms"] == 127
        with env.db.transaction() as conn:
            conn.execute("UPDATE vision_diagnostics SET at=?", (now - 7*vision.DAY - 60,))
        assert (await c.get(URL + "?days=7")).json()["summary"]["total"] == 0
        with closing(env.db.connect()) as conn:
            assert conn.execute("SELECT count(*) FROM vision_diagnostics").fetchone()[0] == 0
