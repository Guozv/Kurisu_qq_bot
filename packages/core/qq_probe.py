"""Read-only QQ readiness probe with a bounded deadline and fixed safe outputs."""
import asyncio
import json
import math
import time
import uuid

import httpx

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import NapCatClient, SendRejected

PROBE_TIMEOUT_SECONDS = 5
TRANSPORT_MAX_AGE_SECONDS = 90
NETWORK_TIMEOUT_SECONDS = 3
NETWORK_SUCCESS_TTL = 60
NETWORK_FAILURE_TTL = 10


def _fresh(stamp, now, maximum):
    return (isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
            and math.isfinite(stamp) and -5 <= now - stamp <= maximum)


async def _network_check(settings, db, client, connection_at):
    """A read-only forced network lookup; persist only bounded diagnostic codes."""
    now = time.time()
    target = settings.owner_qq or settings.bot_qq
    identity = {"bot_id": settings.bot_qq, "target_id": target, "connection_at": connection_at}
    lease = uuid.uuid4().hex
    with db.transaction() as conn:
        row = conn.execute("SELECT value FROM state WHERE namespace='diagnostics' AND key='qq_network_probe'").fetchone()
        previous = json.loads(row[0]) if row else {}
        matches = isinstance(previous, dict) and all(previous.get(k) == v for k, v in identity.items())
        if matches:
            ttl = NETWORK_SUCCESS_TTL if previous.get("outcome") == "ok" else NETWORK_FAILURE_TTL
            if previous.get("outcome") in {"ok", "timeout", "unverified"} and _fresh(previous.get("at"), now, ttl):
                return previous["outcome"]
            if _fresh(previous.get("lease_started_at"), now, NETWORK_TIMEOUT_SECONDS + 2):
                return "pending"
        value = {**identity, "lease": lease, "lease_started_at": now}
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
    finally:
        with db.transaction() as conn:
            row = conn.execute("SELECT value FROM state WHERE namespace='diagnostics' AND key='qq_network_probe'").fetchone()
            current = json.loads(row[0]) if row else {}
            if current.get("lease") == lease:
                value = {**identity, "at": time.time(), "outcome": outcome}
                conn.execute("UPDATE state SET value=? WHERE namespace='diagnostics' AND key='qq_network_probe'",
                             (json.dumps(value),))
    return outcome


async def probe(settings, db):
    now = time.time()
    try:
        transport = db.get_state("diagnostics", "last_transport_event", {})
        connection = db.get_state("diagnostics", "onebot_connection", {})
    except Exception:
        return {"ready": False, "status": "onebot_unreachable", "reason": "diagnostics_unavailable",
                "heartbeat_age_seconds": None}
    stamp = transport.get("at") if isinstance(transport, dict) else None
    age = None
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and math.isfinite(stamp):
        delta = now - stamp
        if delta >= -5:
            age = round(max(0, delta), 2)

    def result(status, reason):
        return {"ready": status == "online", "status": status, "reason": reason,
                "heartbeat_age_seconds": age}

    if not settings.bot_qq or not settings.onebot_access_token.get_secret_value() or not settings.napcat_http_url:
        return result("not_configured", "missing_qq_configuration")
    client = NapCatClient(settings)
    try:
        try:
            async with asyncio.timeout(PROBE_TIMEOUT_SECONDS):
                login = await client.call("get_login_info", {})
                status = await client.call("get_status", {})
            if not isinstance(login, dict) or not isinstance(status, dict):
                return result("onebot_unreachable", "invalid_onebot_response")
            account = login.get("user_id")
            if isinstance(account, bool) or int(account or 0) != settings.bot_qq:
                return result("wrong_account", "unexpected_qq_account")
            if status.get("online") is not True:
                return result("onebot_unreachable", "qq_offline")
        except TimeoutError:
            return result("onebot_unreachable", "onebot_timeout")
        except httpx.HTTPError:
            return result("onebot_unreachable", "onebot_connection_failed")
        except SendRejected:
            return result("onebot_unreachable", "onebot_request_rejected")
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            return result("onebot_unreachable", "invalid_onebot_response")
        if isinstance(connection, dict) and connection.get("connected") is False:
            return result("transport_stale", "onebot_disconnected")
        if age is None:
            return result("transport_stale", "qq_transport_not_observed")
        if age > TRANSPORT_MAX_AGE_SECONDS:
            return result("transport_stale", "qq_transport_stale")
        # Heartbeats prove only the local OneBot socket is alive. A recent actual
        # QQ message or a successful non-cached lookup is required for business readiness.
        connection_at = connection.get("at", 0) if isinstance(connection, dict) else 0
        incoming = db.get_state("diagnostics", "last_message_event", {})
        if (isinstance(incoming, dict) and incoming.get("bot_id") == settings.bot_qq
                and _fresh(incoming.get("at"), now, NETWORK_SUCCESS_TTL)
                and incoming["at"] >= connection_at):
            return result("online", "qq_online")
        network = await _network_check(settings, db, client, connection_at)
        if network == "timeout":
            return result("network_unresponsive", "qq_network_timeout")
        if network != "ok":
            return result("network_unverified", "qq_network_check_pending" if network == "pending" else "qq_network_unverified")
        return result("online", "qq_online")
    finally:
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            await close_fn()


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
        result = asyncio.run(probe(settings, Database(settings.database_path)))
    except Exception:
        result = {"ready": False, "status": "onebot_unreachable", "reason": "probe_configuration_error",
                  "heartbeat_age_seconds": None}
    # Host monitoring consumes the structured status even for unavailable QQ.
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
