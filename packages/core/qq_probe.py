"""QQ readiness probe. Only the short-lived network lease/cache may be written."""
import asyncio
import json
import math
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path

import httpx

from packages.core.config import Settings
from packages.core.napcat import NapCatClient, SendRejected

# The host allows 8s including CLI startup and container orchestration.
PROBE_TIMEOUT_SECONDS = 5
SQLITE_TIMEOUT_SECONDS = 0.1
TRANSPORT_MAX_AGE_SECONDS = 90
NETWORK_TIMEOUT_SECONDS = 3
NETWORK_SUCCESS_TTL = 60
NETWORK_FAILURE_TTL = 10


def _fresh(stamp, now, maximum):
    return (isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
            and math.isfinite(stamp) and -5 <= now - stamp <= maximum)


def _diagnostic(conn, key):
    row = conn.execute("SELECT value FROM state WHERE namespace='diagnostics' AND key=?", (key,)).fetchone()
    value = json.loads(row[0]) if row else {}
    if not isinstance(value, dict):
        raise ValueError("Invalid diagnostics")
    return value


def _cached_network(conn, identity):
    previous = _diagnostic(conn, "qq_network_probe")
    if all(previous.get(k) == v for k, v in identity.items()):
        now = time.time()
        outcome = previous.get("outcome")
        ttl = NETWORK_SUCCESS_TTL if outcome == "ok" else NETWORK_FAILURE_TTL
        if outcome in ("ok", "timeout", "unverified") and _fresh(previous.get("at"), now, ttl):
            return outcome
        if previous.get("lease") and _fresh(previous.get("lease_started_at"), now, NETWORK_TIMEOUT_SECONDS + 2):
            return "pending"
    return None


def _begin_write(conn, deadline):
    # SQLite is synchronous. Cap its busy handler by the remaining probe budget.
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise TimeoutError
    conn.execute(f"PRAGMA busy_timeout={int(1000 * min(remaining, SQLITE_TIMEOUT_SECONDS))}")
    conn.execute("BEGIN IMMEDIATE")


async def _network_check(settings, conn, client, connection_at, deadline):
    """Only claim an expired cache entry, never wait on a writer for a cache hit."""
    target = settings.owner_qq or settings.bot_qq
    identity = {"bot_id": settings.bot_qq, "target_id": target, "connection_at": connection_at}
    if cached := _cached_network(conn, identity):
        return cached
    lease = uuid.uuid4().hex
    with conn:
        _begin_write(conn, deadline)
        if cached := _cached_network(conn, identity):
            return cached
        if _diagnostic(conn, "onebot_connection").get("at", 0) != connection_at:
            return "pending"
        value = {**identity, "lease": lease, "lease_started_at": time.time()}
        conn.execute("INSERT INTO state VALUES('diagnostics','qq_network_probe',?) "
                     "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value", (json.dumps(value),))
    outcome = "unverified"
    try:
        async with asyncio.timeout(NETWORK_TIMEOUT_SECONDS):
            data = await client.call("get_stranger_info", {"user_id": target, "no_cache": True})
        account = data.get("user_id") if isinstance(data, dict) else None
        if not isinstance(account, bool) and str(account) == str(target):
            outcome = "ok"
    except (TimeoutError, httpx.TimeoutException, httpx.NetworkError):
        outcome = "timeout"
    except (httpx.HTTPError, SendRejected, ValueError, TypeError, KeyError):
        # A rejected lookup can be an API/permission problem; do not restart QQ for it.
        outcome = "unverified"
    # Cancellation (including the outer deadline) leaves only an expiring
    # lease. Never publish a shortened lookup as proof of a QQ outage.
    with conn:
        _begin_write(conn, deadline)
        if (_diagnostic(conn, "qq_network_probe").get("lease") != lease
                or _diagnostic(conn, "onebot_connection").get("at", 0) != connection_at):
            return "pending"
        value = {**identity, "at": time.time(), "outcome": outcome}
        conn.execute("UPDATE state SET value=? WHERE namespace='diagnostics' AND key='qq_network_probe'",
                     (json.dumps(value),))
    return outcome


def _result(status, reason, age=None):
    return {"ready": status == "online", "status": status, "reason": reason,
            "heartbeat_age_seconds": age}


async def _check(settings, conn, client, deadline):
    # Check schema availability before attempting any OneBot call.
    transport = _diagnostic(conn, "last_transport_event")
    now = time.time()
    stamp = transport.get("at")
    age = None
    if type(stamp) in (int, float) and math.isfinite(stamp) and now - stamp >= -5:
        age = round(max(0, now - stamp), 2)
    if asyncio.get_running_loop().time() >= deadline:
        raise TimeoutError
    try:
        # Both local OneBot calls share the original deadline. A hung local
        # endpoint is distinct from an incomplete forced QQ network lookup.
        async with asyncio.timeout_at(deadline):
            login = await client.call("get_login_info", {})
            status = await client.call("get_status", {})
        if not isinstance(login, dict) or not isinstance(status, dict):
            return _result("onebot_unreachable", "invalid_onebot_response", age)
        account = login.get("user_id")
        if isinstance(account, bool) or int(account or 0) != settings.bot_qq:
            return _result("wrong_account", "unexpected_qq_account", age)
        if status.get("online") is not True:
            return _result("onebot_unreachable", "qq_offline", age)
    except (TimeoutError, httpx.TimeoutException):
        return _result("onebot_unreachable", "onebot_timeout", age)
    except httpx.HTTPError:
        return _result("onebot_unreachable", "onebot_connection_failed", age)
    except SendRejected:
        return _result("onebot_unreachable", "onebot_request_rejected", age)
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return _result("onebot_unreachable", "invalid_onebot_response", age)
    connection = _diagnostic(conn, "onebot_connection")
    if connection.get("connected") is False:
        return _result("transport_stale", "onebot_disconnected", age)
    if age is None:
        return _result("transport_stale", "qq_transport_not_observed")
    if age > TRANSPORT_MAX_AGE_SECONDS:
        return _result("transport_stale", "qq_transport_stale", age)
    # Heartbeats prove only that the local socket is alive.
    connection_at = connection.get("at", 0)
    if type(connection_at) not in (int, float) or not math.isfinite(connection_at):
        raise ValueError("Invalid connection time")
    incoming = _diagnostic(conn, "last_message_event")
    if (incoming.get("bot_id") == settings.bot_qq and _fresh(incoming.get("at"), now, NETWORK_SUCCESS_TTL)
            and incoming["at"] >= connection_at):
        return _result("online", "qq_online", age)
    async with asyncio.timeout_at(deadline):
        network = await _network_check(settings, conn, client, connection_at, deadline)
    if network == "timeout":
        return _result("network_unresponsive", "qq_network_timeout", age)
    if network != "ok":
        reason = "qq_network_check_pending" if network == "pending" else "qq_network_unverified"
        return _result("network_unverified", reason, age)
    return _result("online", "qq_online", age)


async def probe(settings, db=None):
    if not settings.bot_qq or not settings.onebot_access_token.get_secret_value() or not settings.napcat_http_url:
        return _result("not_configured", "missing_qq_configuration")
    client = None
    loop = asyncio.get_running_loop()
    deadline = loop.time() + PROBE_TIMEOUT_SECONDS
    try:
        # Avoid Database initialization, migrations, directory creation and
        # the normal 30s busy timeout, including for the in-process /readyz.
        path = Path(db.path if db is not None else settings.database_path)
        uri = path.resolve().as_uri() + "?mode=rw"
        timeout = min(SQLITE_TIMEOUT_SECONDS, PROBE_TIMEOUT_SECONDS)
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None, timeout=timeout)) as conn:
            client = NapCatClient(settings)
            return await _check(settings, conn, client, deadline)
    except TimeoutError:
        return _result("network_unverified", "onebot_timeout")
    except sqlite3.Error as exc:
        busy = (getattr(exc, "sqlite_errorcode", 0) & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        return _result("network_unverified", "diagnostics_busy" if busy else "diagnostics_unavailable")
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return _result("network_unverified", "diagnostics_unavailable")
    finally:
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            try:
                async with asyncio.timeout_at(min(deadline, loop.time() + 0.25)):
                    await close_fn()
            except (TimeoutError, httpx.HTTPError, OSError):
                pass


def supervisor_status(db):
    """Select diagnostics only; no alert bodies, credentials or arbitrary state fields."""
    raw = db.get_state("qq_supervisor", "status", {})
    if not isinstance(raw, dict) or not raw:
        return {"status": "not_started"}
    allowed = {"status", "reason", "since", "at", "last_recovered_at", "mail_status",
               "recovery_counts", "consecutive_failures", "incident_id", "observation_started_at"}
    result = {}
    for key, value in raw.items():
        if key not in allowed:
            continue
        if key == "mail_status" and isinstance(value, dict):
            value = value.get("status", "unconfigured")
        if key == "recovery_counts":
            if isinstance(value, dict):
                result[key] = {name: value[name] for name in ("qqbot", "napcat")
                               if isinstance(value.get(name), int) and not isinstance(value[name], bool)
                               and value[name] >= 0}
        elif isinstance(value, str) and len(value) <= 100 and all(c.isalnum() or c in "_-" for c in value):
            result[key] = value
        elif isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            result[key] = value
    return result or {"status": "not_started"}


def main():
    try:
        settings = Settings()
        result = asyncio.run(probe(settings))
    except Exception:
        result = _result("network_unverified", "probe_configuration_error")
    # Host monitoring consumes the structured status even for unavailable QQ.
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
