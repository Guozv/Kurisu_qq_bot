"""Read-only QQ readiness probe with a bounded deadline and fixed safe outputs."""
import asyncio
import json
import math
import time

import httpx

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import NapCatClient, SendRejected

PROBE_TIMEOUT_SECONDS = 5
TRANSPORT_MAX_AGE_SECONDS = 90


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
    return result("online", "qq_online")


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
