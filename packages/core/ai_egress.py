"""Single-purpose GPT routing policy and aggregate diagnostics. No upstream secrets."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path

from packages.core.gpt_recovery import GPTFailure

NS = "ai_egress"
PROXY = "http://127.0.0.1:19745"
MARKER = ".dedicated-egress"
_db = None
_required = False


def configure(db, directory):
    """Called once at startup. A missing policy after activation must never enable direct access."""
    global _db, _required
    from packages.core.stability import SCHEMA
    db.execute_script(SCHEMA)
    _db = db
    _required = bool(db.get_state(NS, "policy")) or (Path(directory) / MARKER).exists()


def guard_directory(directory):
    """Standalone CLI clients outside the configured service must not use its grants directly."""
    global _required
    if (Path(directory) / MARKER).exists():
        _required = True


def route():
    global _required
    if _db is None:
        if _required:
            raise GPTFailure("connect")
        return None, 0
    try:
        policy = _db.get_state(NS, "policy")
        if policy is None and not _required:
            return None, 0
        _required = True
        if policy["verified"] is True and policy["paused"] is False:
            return PROXY, int(policy["generation"])
    except (KeyError, ValueError, TypeError, sqlite3.Error, OSError):
        pass
    raise GPTFailure("connect")


def command(db, action):
    from packages.core.personal_delivery import put, state

    if action not in ("test", "restart", "pause", "resume"):
        raise ValueError("无效操作")
    with db.transaction() as c:
        policy = state(c, NS, "policy", {})
        if policy.get("verified") is not True:
            raise ValueError("专线未核验")
        if action in ("pause", "resume"):
            paused = action == "pause"
            if policy["paused"] == paused:
                raise ValueError("线路状态已变化")
            policy.update(paused=paused, generation=policy["generation"] + 1)
            put(c, NS, "policy", policy)
        elif policy["paused"]:
            raise ValueError("专线已暂停")
        previous = state(c, NS, "request", {})
        if previous.get("action") and previous.get("at", 0) > time.time() - 60 and action != "pause":
            raise ValueError("上个请求还在运行")
        put(c, NS, "request", {} if action == "pause" else {"action": action, "at": time.time()})
    return status(db)


def observe(*, ok, reused, tcp_ms=None, tls_ms=None, first_ms=None, kind="", total_ms=None):
    """Count one logical GPT request after all safe pre-write retries."""
    from packages.core.personal_delivery import put, state

    if _db is None:
        return
    now = time.time()
    minute = int(now // 60)
    with _db.transaction() as c:
        key = f"m:{minute % 1440}"
        counts = state(c, NS, key, {})
        if counts.get("minute") != minute:
            counts = dict(minute=minute, requests=0, successes=0, reused=0)
        counts["requests"] += 1
        counts["successes"] += int(ok)
        counts["reused"] += int(reused)
        put(c, NS, key, counts)
        timing = state(c, NS, "timing", {})
        for name, value in (("tcp_ms", tcp_ms), ("tls_ms", tls_ms), ("first_ms", first_ms)):
            if value is not None:
                timing[name] = round(value, 1)
        put(c, NS, "timing", timing)
        from packages.core.stability import observe_gpt
        observe_gpt(c, now, kind if not ok else "ok", reused, tcp_ms, tls_ms, first_ms, total_ms)


def status(db):
    from packages.core.personal_delivery import state

    now = time.time()
    with closing(db.connect()) as c:
        policy = state(c, NS, "policy", {})
        check = state(c, NS, "health", {})
        pending = state(c, NS, "request", {})
        timing = state(c, NS, "timing", {})
        totals = c.execute(
            """SELECT sum(json_extract(value,'$.requests')),sum(json_extract(value,'$.successes')),
                      sum(json_extract(value,'$.reused')) FROM state
               WHERE namespace=? AND key GLOB 'm:*' AND json_extract(value,'$.minute')>?""",
            (NS, int(now // 60) - 1440),
        ).fetchone()
    at = check.get("at", 0)
    paused = policy.get("paused", False)
    action = pending.get("action", "") if pending.get("at", 0) > now - 60 else ""
    return dict(
        mode="dedicated" if policy else "legacy",
        verified=policy.get("verified") is True,
        paused=paused,
        healthy=not paused and at > now - 600 and check.get("ok") is True,
        updated_at=at,
        pending=action if action in ("test", "restart", "resume") else "",
        last_error="" if not at or check.get("ok") else "专线连接检测失败",
        tcp_ms=timing.get("tcp_ms"),
        tls_ms=timing.get("tls_ms"),
        first_ms=timing.get("first_ms"),
        requests=totals[0] or 0,
        successes=totals[1] or 0,
        reused=totals[2] or 0,
    )
