"""Read-only QQ observations and a narrowly scoped Docker recovery adapter."""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import math
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx
from dotenv import dotenv_values

from .models import Probe

LOGIN_PHASES = {"ready", "offline", "waiting_qrcode", "reconnecting", "quick_login", "quick_logging_in",
                "logging_in", "initializing", "qrcode_scanned", "generating_qrcode"}
NATIVE_PROGRESS = LOGIN_PHASES - {"ready", "offline", "waiting_qrcode"}
SCAN_IN_PROGRESS = {"qrcode_scanned", "initializing", "logging_in"}
ONEBOT_PROBE_REASONS = {
    "qq_offline", "onebot_timeout", "onebot_connection_failed", "onebot_request_rejected",
    "invalid_onebot_response", "diagnostics_unavailable", "probe_configuration_error",
}


def _probe_fault(onebot):
    # A local probe failure gives no evidence that QQ needs restarting. Do
    # not block on the same database again to fetch heartbeat details.
    if onebot and onebot.get("status") == "network_unverified" and onebot.get("reason") in (
        "diagnostics_busy", "diagnostics_unavailable", "probe_configuration_error", "onebot_timeout",
    ):
        return Probe("unknown", onebot["reason"], details={"onebot_available": True, "onebot_status": onebot["status"]})


def can_manually_recover(status, login_phase):
    return status == "core_unhealthy" and login_phase not in SCAN_IN_PROGRESS


async def sample_after_network_check(probe):
    """A concurrent network probe is provisional; briefly wait for its result."""
    sample = await probe.sample()
    if sample.reason != "qq_network_check_pending":
        return sample
    try:
        async with asyncio.timeout(4):
            while sample.reason == "qq_network_check_pending":
                await asyncio.sleep(0.75)
                sample = await probe.sample()
    except TimeoutError:
        pass
    return sample


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


def _timestamp(value):
    if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return None


def _objects(text):
    """Compose emits either a JSON array or newline-delimited JSON by version."""
    try:
        value = json.loads(text)
        if isinstance(value, list):
            return [entry for entry in value if isinstance(entry, dict)]
        if isinstance(value, dict):
            return [value]
    except ValueError:
        pass
    result = []
    for line in text.splitlines():
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                result.append(item)
        except ValueError:
            continue
    return result


def _login_error_reason(value):
    if not isinstance(value, str):
        return None
    # QR expiry is a routine pre-login event, not session revocation.
    if "二维码" in value and ("过期" in value or "失效" in value):
        return None
    if re.search(r"(?:账号|帐号|用户身份|登录态|登录凭据|登录凭证|会话).{0,18}(?:失效|过期|撤销)", value):
        return "session_invalidated"
    if re.search(r"(?:快速登录|快登).{0,12}(?:失败|拒绝)", value):
        return "quick_login_rejected"
    return None


def system_login_event(text, *, after=0):
    """Recognize backend event lines, returning no original text or identities."""
    latest = None
    ansi = re.compile(r"\x1b\[[0-9;]*m")
    for raw in text.splitlines():
        line = ansi.sub("", raw)
        timestamp = re.match(r"^(\d{4}-\d\d-\d\dT\S+)\s+", line)
        if not timestamp:
            continue
        at = _timestamp(timestamp.group(1))
        if at is None or at < after:
            continue
        reason = None
        # The native quick-login fallback uses console.log rather than the core logger.
        if re.match(r"\[NapCat\]\s*\[WebUi\]\s*自动快速登录失败:", line[timestamp.end():]):
            reason = "session_invalidated" if _login_error_reason(line) == "session_invalidated" else "quick_login_rejected"
        elif re.search(r"\[(?:error|warn|warning)\][^\r\n]*?\|\s*\[", line, re.I):
            # A message merely quoting KickedOffLine is not a system event.
            if re.search(r"\|\s*\[KickedOffLine\]\s*\[", line):
                reason = "session_invalidated" if _login_error_reason(line) else "kicked_offline"
            elif re.search(r"\|\s*\[Core\]\s*\[Login\]", line):
                reason = _login_error_reason(line)
        if reason and (latest is None or at >= latest["at"]):
            latest = {"at": at, "reason": reason}
    return latest


class HostProbe:
    def __init__(self, root: Path, db, settings, *, runner=None, transport=None, clock=time.time):
        self.root = Path(root).resolve()
        self.db, self.settings = db, settings
        self.runner, self.transport, self.clock = runner or self._run, transport, clock
        self.compose = ["docker", "compose", "-p", "myllm-qqbot", "-f", str(self.root / "compose.yaml")]
        self._credential = None
        self._login_failure = None
        self._last_authenticated_at = 0
        self._metadata_cid = None
        self._metadata = {}
        self._lifecycle = None

    async def _run(self, args, *, timeout):
        process = await asyncio.create_subprocess_exec(
            *args, cwd=self.root, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except BaseException:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
            raise
        return CommandResult(process.returncode, stdout.decode(errors="replace")[-2_000_000:],
                             stderr.decode(errors="replace")[-2_000_000:])

    async def _containers(self):
        result = await self.runner(self.compose + ["ps", "--all", "--format", "json"], timeout=5)
        if result.returncode:
            return None
        parsed = _objects(result.stdout)
        # Malformed output is unknown, rather than evidence that services stopped.
        if result.stdout.strip() not in {"", "[]"} and not parsed:
            return None
        return {item["Service"]: item for item in parsed if item.get("Service") in {"napcat", "qqbot"}}

    async def _webui(self):
        secret = dotenv_values(self.root / ".env").get("NAPCAT_WEBUI_TOKEN")
        if not secret:
            return None, "webui_not_configured"
        async with httpx.AsyncClient(base_url="http://127.0.0.1:16099", timeout=3,
                                     transport=self.transport, trust_env=False) as client:
            for attempt in range(2):
                if not self._credential:
                    response = await client.post("/api/auth/login", json={
                        "hash": hashlib.sha256((secret + ".napcat").encode()).hexdigest(),
                    })
                    if response.status_code in {401, 403}:
                        return None, "webui_unauthorized"
                    response.raise_for_status()
                    body = response.json()
                    data = body.get("data") if isinstance(body, dict) else None
                    if (not isinstance(body, dict) or body.get("code") != 0
                            or not isinstance(data, dict) or not isinstance(data.get("Credential"), str)):
                        return None, "webui_unauthorized"
                    self._credential = data["Credential"]
                response = await client.post("/api/QQLogin/CheckLoginStatus", json={},
                                             headers={"Authorization": "Bearer " + self._credential})
                if response.status_code in {401, 403}:
                    self._credential = None
                    if attempt == 0:
                        continue
                    return None, "webui_unauthorized"
                response.raise_for_status()
                body = response.json()
                auth_failed = (isinstance(body, dict) and body.get("code") == -1
                               and isinstance(body.get("message"), str)
                               and body["message"] in {"Unauthorized", "Authorization Failed", "Token has been revoked"})
                if auth_failed:
                    self._credential = None
                    if attempt == 0:
                        continue
                    return None, "webui_unauthorized"
                if not isinstance(body, dict) or body.get("code") != 0 or not isinstance(body.get("data"), dict):
                    return None, "webui_invalid_response"
                return body["data"], None
        return None, "webui_unauthorized"

    async def _onebot(self):
        result = await self.runner(self.compose + ["exec", "-T", "qqbot", "python", "-m",
                                                  "packages.core.qq_probe"], timeout=8)
        # CLI may exit nonzero to express not-ready; JSON is still meaningful.
        parsed = _objects(result.stdout)
        if len(parsed) != 1 or parsed[0].get("status") not in {
            "online", "wrong_account", "onebot_unreachable", "transport_stale", "not_configured",
            "network_unresponsive", "network_unverified",
        }:
            return None
        return parsed[0]

    async def _logs(self, container, after):
        cid = container.get("ID", "")
        if not isinstance(cid, str) or not re.fullmatch(r"[a-f0-9]{12,64}", cid):
            return None
        since = datetime.fromtimestamp(max(self.clock() - 86400, after), timezone.utc).isoformat()
        result = await self.runner(["docker", "logs", "--since", since, "--tail", "2000", "--timestamps", cid],
                                   timeout=3)
        if result.returncode:
            return None
        return system_login_event(result.stdout + "\n" + result.stderr, after=after)

    async def _runtime_details(self, container):
        """Read immutable software metadata once per observed container, not each poll."""
        cid = container.get("ID", "")
        if not isinstance(cid, str) or not re.fullmatch(r"[a-f0-9]{12,64}", cid):
            return {}
        if cid == self._metadata_cid:
            return self._metadata
        self._metadata_cid, self._metadata = cid, {}
        tasks = [
            self.runner(["docker", "exec", cid, "head", "-c", "600000", "/app/napcat/napcat.mjs"], timeout=2),
            self.runner(["docker", "exec", cid, "cat", "/opt/QQ/resources/app/package.json"], timeout=2),
        ]
        source, package = await asyncio.gather(*tasks, return_exceptions=True)
        if not isinstance(source, Exception) and source.returncode == 0:
            version = re.search(r'''&&\s*["'](\d+\.\d+\.\d+)["']\s*\|\|\s*["']1\.0\.0-dev["']''', source.stdout)
            if version:
                self._metadata["napcat_version"] = version.group(1)
        if not isinstance(package, Exception) and package.returncode == 0:
            try:
                value = json.loads(package.stdout).get("version")
                if isinstance(value, str) and re.fullmatch(r"\d+\.\d+\.\d+(?:-\d+)?", value):
                    self._metadata["qq_version"] = value
            except (ValueError, AttributeError):
                pass
        return self._metadata

    def _remember_failure(self, event):
        if self._login_failure is None:
            self._login_failure = dict(event)
        else:
            self._login_failure["at"] = min(self._login_failure["at"], event["at"])
            if event["reason"] == "session_invalidated":
                self._login_failure["reason"] = "session_invalidated"

    async def _container_lifecycle(self, container, online):
        cid = container.get("ID", "")
        if not isinstance(cid, str) or not re.fullmatch(r"[a-f0-9]{12,64}", cid):
            return {}
        now = self.clock()
        if self._lifecycle:
            previous_cid, at, was_online, details = self._lifecycle
            if cid == previous_cid and online == was_online and 0 <= now - at < (60 if online else 15):
                return details
        details = {}
        try:
            sample = await self.runner(["docker", "inspect", "--format",
                                        "{{.State.StartedAt}} {{.RestartCount}} {{.State.OOMKilled}}", cid], timeout=2)
            if sample.returncode == 0:
                started, restarts, oom = sample.stdout.split()
                stamp = _timestamp(started)
                if stamp is not None and 0 < stamp <= now + 5:
                    details["napcat_started_at"] = stamp
                if re.fullmatch(r"[0-9]{1,9}", restarts):
                    details["napcat_restart_count"] = int(restarts)
                if oom in {"true", "false"}:
                    details["napcat_oom_killed"] = oom == "true"
        except (OSError, TimeoutError, ValueError):
            pass
        self._lifecycle = cid, now, online, details
        return details

    async def sample(self):
        try:
            return await asyncio.wait_for(self._sample(), timeout=14)
        except (OSError, TimeoutError, ValueError, TypeError, KeyError, httpx.HTTPError):
            # Never attach exception messages, response bodies or raw subprocess output.
            return Probe("unknown", "probe_failed")

    async def _onebot_only_sample(self):
        """Observe the configured OneBot endpoint without using a native recovery adapter."""
        onebot = await self._onebot()
        status = onebot.get("status") if onebot else None
        reason = onebot.get("reason") if onebot else None
        if fault := _probe_fault(onebot):
            return fault
        heartbeat = self.db.get_state("diagnostics", "last_transport_event", {})
        stamp = _timestamp(heartbeat.get("at")) if isinstance(heartbeat, dict) else None
        delta = self.clock() - stamp if stamp is not None else None
        age = max(0, delta) if delta is not None and delta >= -5 else None
        ready = status == "online" and onebot.get("ready") is True
        account_matches = None
        if ready or status == "transport_stale":
            account_matches = True
        elif status == "wrong_account":
            account_matches = False
        details = {"onebot_available": onebot is not None, "onebot_status": status,
                   "heartbeat_age_seconds": age, "account_matches": account_matches,
                   "onebot_online": account_matches is True}
        # Unverified and offline OneBot statuses cannot diagnose a native QR/login
        # problem or warrant automated restarts on this selected backend.
        if status == "wrong_account":
            return Probe("wrong_account", "account_mismatch", details=details)
        if ready and age is not None and age <= 90:
            return Probe("online", "qq_online", source_at=stamp, details=details)
        if ready or status == "transport_stale":
            return Probe("unknown", "heartbeat_stale", source_at=stamp if age is not None else None, details=details)
        if status == "network_unresponsive":
            return Probe("unknown", "qq_network_timeout", details=details)
        if status == "network_unverified":
            return Probe("unknown", "qq_network_check_pending" if reason == "qq_network_check_pending"
                         else "qq_network_unverified", details=details)
        if status == "not_configured":
            return Probe("unknown", "onebot_not_configured", details=details)
        if status == "onebot_unreachable":
            return Probe("unknown", reason if isinstance(reason, str) and reason in ONEBOT_PROBE_REASONS
                         else "onebot_connection_failed", details=details)
        return Probe("unknown", "onebot_probe_unavailable", details=details)

    async def _sample(self):
        if getattr(self.settings, "qq_protocol_backend", "napcat") == "neronet":
            return await self._onebot_only_sample()
        results = await asyncio.gather(self._containers(), self._webui(), self._onebot(), return_exceptions=True)
        containers = results[0] if isinstance(results[0], dict) else None
        webui, webui_error = results[1] if isinstance(results[1], tuple) else (None, "webui_unreachable")
        onebot = results[2] if isinstance(results[2], dict) else None
        if fault := _probe_fault(onebot):
            return fault
        heartbeat = self.db.get_state("diagnostics", "last_transport_event", {})
        last_transport = _timestamp(heartbeat.get("at")) if isinstance(heartbeat, dict) else None
        age = max(0, self.clock() - last_transport) if last_transport is not None else None
        status_code = onebot.get("status") if onebot else None
        account_online = status_code in {"online", "transport_stale"}
        phase = webui.get("loginPhase") if webui else None
        phase = phase if isinstance(phase, str) and phase in LOGIN_PHASES else None
        native_login = webui.get("isLogin") if webui else None
        details = {"webui_available": webui is not None, "onebot_available": onebot is not None,
                   "heartbeat_age_seconds": age,
                   "account_matches": (account_online if onebot else None),
                   "onebot_online": account_online,
                   "core_ready": bool(webui and webui.get("coreReady") is True),
                   "qq_native_login": native_login if isinstance(native_login, bool) else None,
                   "onebot_status": status_code, "login_phase": phase,
                   "native_reconnecting": phase in NATIVE_PROGRESS}
        if containers is not None:
            for service in ("napcat", "qqbot"):
                details[service + "_running"] = containers.get(service, {}).get("State") == "running"
            details["qqbot_healthy"] = containers.get("qqbot", {}).get("Health") == "healthy"
            lifecycle = self._container_lifecycle(containers.get("napcat", {}), status_code == "online")
            if details["napcat_running"]:
                versions, process = await asyncio.gather(self._runtime_details(containers["napcat"]), lifecycle)
                details.update(versions)
            else:
                process = await lifecycle
            details.update(process)
        if account_online:
            self._login_failure = None
            self._last_authenticated_at = self.clock()
        if onebot and onebot.get("status") == "wrong_account":
            return Probe("wrong_account", "account_mismatch", details=details)
        if onebot and onebot.get("status") == "network_unresponsive":
            return Probe("core_unhealthy", "qq_network_timeout", details=details)
        if onebot and onebot.get("status") == "network_unverified":
            reason = "qq_network_check_pending" if onebot.get("reason") == "qq_network_check_pending" else "qq_network_unverified"
            return Probe("unknown", reason, details=details)
        # Trusted OneBot success is authoritative, even if WebUI is temporarily unreachable.
        if onebot and onebot.get("status") == "online" and onebot.get("ready") is True:
            if age is not None and age <= 90:
                return Probe("online", "qq_online", source_at=last_transport, details=details)
            return Probe("transport_down", "heartbeat_stale", source_at=last_transport, details=details)
        if onebot and onebot.get("status") == "transport_stale":
            # This CLI state is emitted only after verifying the expected QQ is online.
            return Probe("transport_down", "heartbeat_stale", source_at=last_transport, details=details)
        if containers is None:
            return Probe("unknown", "docker_probe_failed", details=details)
        if not details["napcat_running"]:
            return Probe("core_unhealthy", "napcat_not_running", details=details)
        if webui is None:
            kind = "unknown" if webui_error in {
                "webui_not_configured", "webui_unauthorized", "webui_invalid_response",
            } else "core_unhealthy"
            return Probe(kind, webui_error, details=details)
        status = self.db.get_state("qq_supervisor", "status", {})
        engine = self.db.get_state("qq_supervisor", "engine", {})
        last_online = max([
            self._last_authenticated_at,
            *(_timestamp(item.get(key)) or 0 for item in (status, engine) if isinstance(item, dict)
              for key in ("last_online_at", "last_authenticated_at")),
        ])
        if self._login_failure and self._login_failure["at"] < last_online:
            self._login_failure = None
        reason = _login_error_reason(webui.get("loginError"))
        if reason and not account_online:
            self._remember_failure({"reason": reason, "at": self.clock()})
        if not account_online:
            # Keep the first confirmed failure through QR refreshes and log-tail rotation.
            after = max(self.clock() - 86400, last_online,
                        (last_transport - 30) if last_transport else self.clock() - 3600)
            event = await self._logs(containers["napcat"], after)
            if event:
                self._remember_failure(event)
        failure = self._login_failure
        if failure:
            details["login_failure_reason"] = failure["reason"]
        if not account_online and phase in NATIVE_PROGRESS:
            return Probe("reconnecting", "native_recovery_in_progress",
                         source_at=failure["at"] if failure else None, details=details)
        if webui.get("isLogin") is True and webui.get("coreReady") is True:
            if not details["qqbot_running"]:
                return Probe("transport_down", "qqbot_not_running", details=details)
            if onebot is None:
                return Probe("unknown", "onebot_probe_unavailable", details=details)
            if onebot.get("status") == "not_configured":
                return Probe("unknown", "onebot_not_configured", details=details)
            return Probe("transport_down", "onebot_connection_failed", source_at=last_transport, details=details)
        if reason:
            return Probe("reauth_required", reason, source_at=failure["at"] if failure else None, details=details)
        # Use the last actual receive time to cover an expired session even after QR
        # expiry clears loginError. Only safe classifications leave this method.
        if failure:
            if self.clock() - failure["at"] < 90:
                return Probe("reconnecting", "native_recovery_in_progress", source_at=failure["at"], details=details)
            return Probe("reauth_required", failure["reason"], source_at=failure["at"], details=details)
        if webui.get("isOffline") is True:
            return Probe("reconnecting", "qq_temporarily_offline", source_at=last_transport, details=details)
        return Probe("unknown", "login_state_unknown", details=details)

    async def restart(self, service: str, *, manual_id=None) -> bool:
        if service not in {"qqbot", "napcat"}:
            raise ValueError("Only project qqbot or napcat may be restarted")
        if getattr(self.settings, "qq_protocol_backend", "napcat") == "neronet":
            return False
        lock = None
        locked = False
        try:
            data = self.root / "data"
            data.mkdir(mode=0o700, exist_ok=True)
            if data.is_symlink():
                return False
            data.chmod(0o700)
            lock = os.open(data / "deploy.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
            os.fchmod(lock, 0o600)
            # Check after acquiring the same lock release/rollback hold: an action
            # queued before deployment may only reach this point after maintenance starts.
            maintenance = self.db.get_state("qq_supervisor", "maintenance", {})
            until = _timestamp(maintenance.get("until", 0)) if isinstance(maintenance, dict) else None
            if until is None or until > self.clock():
                return False
            manual = self.db.get_state('qq_supervisor', 'manual_recovery', {})
            if service == 'napcat' and manual and self.clock() - manual.get('at', 0) < 1800:
                if manual_id is None or manual.get('id') != manual_id:
                    return False
            if manual_id is not None:
                if manual.get('id') != manual_id or manual.get('status') != 'running':
                    return False
                login, _ = await self._webui()
                if login and (login.get('qrLoginAccepted') is True or login.get('loginPhase') in SCAN_IN_PROGRESS):
                    return False
            live = await sample_after_network_check(self) if manual_id is not None else await self.sample()
            phase = live.details.get("login_phase")
            if manual_id is not None:
                if not can_manually_recover(live.kind, phase):
                    return False
            else:
                # The queued probe is not authority to restart after QQ recovered.
                expected = "core_unhealthy" if service == "napcat" else "transport_down"
                if (live.kind != expected or live.reason == "qq_network_timeout"
                        or phase in NATIVE_PROGRESS):
                    return False
            maintenance = self.db.get_state("qq_supervisor", "maintenance", {})
            until = _timestamp(maintenance.get("until", 0)) if isinstance(maintenance, dict) else None
            if until is None or until > self.clock():
                return False
            result = await self.runner(self.compose + ["restart", service], timeout=90)
            return result.returncode == 0
        except (OSError, TimeoutError):
            return False
        finally:
            if lock is not None:
                if locked:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                os.close(lock)
