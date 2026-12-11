"""Durable incident state; QQ's own reconnection always gets the first chance."""
import asyncio
import json
import math
import re
import time
import uuid
from datetime import datetime, timedelta, timezone

from .models import Probe, SupervisorPolicy

SCHEMA = """
CREATE TABLE IF NOT EXISTS qq_observations (
 id INTEGER PRIMARY KEY, at REAL NOT NULL, kind TEXT NOT NULL, reason TEXT NOT NULL,
 source_at REAL, details TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS qq_observations_time ON qq_observations(at);
CREATE TABLE IF NOT EXISTS qq_incidents (
 id TEXT PRIMARY KEY, started_at REAL NOT NULL, confirmed_at REAL NOT NULL,
 updated_at REAL NOT NULL, closed_at REAL, status TEXT NOT NULL, reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS qq_recovery_events (
 id INTEGER PRIMARY KEY, at REAL NOT NULL, incident_id TEXT, service TEXT NOT NULL,
 result TEXT NOT NULL
);
"""


def safe_code(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,80}", value) else "unknown"


def safe_details(details):
    allowed = {"napcat_running", "qqbot_running", "qqbot_healthy", "account_matches", "onebot_online",
               "transport_age_seconds", "heartbeat_age_seconds", "napcat_version", "qq_version",
               "login_phase", "core_ready", "native_reconnecting", "login_failure_reason",
               "webui_available", "onebot_available", "qq_native_login", "onebot_status",
               "napcat_started_at", "napcat_restart_count", "napcat_oom_killed"}
    clean = {}
    for key, value in details.items():
        if key not in allowed:
            continue
        if isinstance(value, bool) or value is None:
            clean[key] = value
        elif isinstance(value, (float, int)) and math.isfinite(value):
            clean[key] = value
        elif isinstance(value, str) and safe_code(value) != "unknown":
            clean[key] = value
    return clean


class RecoveryController:
    def __init__(self, db, adapter, mail, *, clock=time.time, policy=None, recovery_enabled=True, native_login=True):
        self.db, self.adapter, self.mail, self.clock = db, adapter, mail, clock
        self.policy = policy or SupervisorPolicy()
        self.native_login = native_login
        self.recovery_enabled = recovery_enabled and native_login
        db.execute_script(SCHEMA)
        self.engine = db.get_state("qq_supervisor", "engine", {})
        self.engine.setdefault("failures", 0)
        self.engine.setdefault("recoveries", {})
        self.engine.setdefault("observation_started_at", clock())
        self.action_task = None
        self.action_service = None
        self.last_prune = 0
        # A process restart never refunds a consumed recovery attempt.
        if not self.native_login:
            for field in ("reauth_latched", "reauth_reason", "blocked_kind", "reauth_pending"):
                self.engine.pop(field, None)
        if self.engine.pop("pending_action", None):
            self.engine["last_action_result"] = "interrupted_or_unknown"
            self._save_engine()

    def _save_engine(self):
        self.db.set_state("qq_supervisor", "engine", self.engine)

    def _record_observation(self, sample, now):
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO qq_observations(at,kind,reason,source_at,details) VALUES(?,?,?,?,?)",
                         (now, sample.kind, safe_code(sample.reason), sample.source_at,
                          json.dumps(safe_details(sample.details), ensure_ascii=False)))
            if now - self.last_prune >= 3600:
                cutoff = now - self.policy.retention
                conn.execute("DELETE FROM qq_observations WHERE at < ?", (cutoff,))
                conn.execute("DELETE FROM qq_recovery_events WHERE at < ?", (cutoff,))
                conn.execute("DELETE FROM qq_incidents WHERE closed_at IS NOT NULL AND closed_at < ?", (cutoff,))
                self.last_prune = now

    def _publish(self, status, reason, now, **extra):
        e = self.engine
        mail = self.mail.status()
        row = {
            "at": now, "status": status, "reason": safe_code(reason),
            "since": e.get("first_failure_at", now), "incident_id": e.get("incident_id"),
            "failure_count": e["failures"], "last_online_at": e.get("last_online_at"),
            "last_recovered_at": e.get("last_recovered_at"),
            "recovery_counts": {k: v.get("count", 0) for k, v in e["recoveries"].items()},
            "pending_action": self.action_service,
            "mail_status": (mail.get("status", "unknown") if mail.get("configured")
                            else mail.get("config_status", "unconfigured")),
            "mail_configured": bool(mail.get("configured")),
            "observation_started_at": e["observation_started_at"],
            "observation_age_seconds": max(0, now - e["observation_started_at"]),
            **extra,
        }
        self.db.set_state("qq_supervisor", "status", row)
        self.db.set_state("health", "qq_supervisor", {"at": now, "status": status})
        return row

    def _update_incident(self, kind, reason, now):
        if not self.engine.get("incident_id"):
            self.engine["incident_id"] = uuid.uuid4().hex
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO qq_incidents VALUES(?,?,?,?,NULL,?,?) ON CONFLICT(id) DO UPDATE SET "
                "updated_at=excluded.updated_at,status=excluded.status,reason=excluded.reason",
                (self.engine["incident_id"], self.engine["first_failure_at"], now, now, kind, safe_code(reason)),
            )

    def _alert(self, kind, reason, now):
        incident = self.engine["incident_id"]
        elapsed = max(0, int(now - self.engine["first_failure_at"]))
        fault_time = datetime.fromtimestamp(self.engine["first_failure_at"], timezone(timedelta(hours=8)))
        text = ("Kurisu QQ Bot 登录与连接提醒\n机器人 QQ：3772656164\n"
                f"故障时间：{fault_time:%Y-%m-%d %H:%M:%S} UTC+8\n已持续：{elapsed} 秒。\n")
        if kind == "reauth_required":
            text += "当前登录需要重新确认。请用机器人 QQ 扫描邮件中的二维码，再在手机上确认登录。\n"
        elif self.native_login:
            text += "QQ 连接暂时异常，监管服务正在检查并尝试有限恢复；恢复后会另发通知。\n"
        else:
            text += "NeroNet 的 OneBot 收发尚未就绪。请核对 QQ 客户端及 NeroNet，仅在客户端要求时重新登录。\n"
        self.mail.enqueue(incident, kind, text)

    async def _drain_action(self, now):
        if self.action_task is None or not self.action_task.done():
            return
        try:
            ok = self.action_task.result()
            result = "completed" if ok else "failed"
        except Exception:
            result = "failed"
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO qq_recovery_events(at,incident_id,service,result) VALUES(?,?,?,?)",
                         (now, self.engine.get("incident_id"), self.action_service, result))
        self.engine["last_action_result"] = result
        self.engine.pop("pending_action", None)
        self.action_task = None
        self.action_service = None

    def _start_action(self, service, now):
        if not self.recovery_enabled:
            return
        if self.action_task is not None:
            return
        manual = self.db.get_state('qq_supervisor', 'manual_recovery', {})
        if manual and now - manual.get('at', 0) < self.policy.restart_cooldown and (service == 'napcat' or manual.get('status') == 'running'):
            return
        maintenance = self.db.get_state("qq_supervisor", "maintenance", {})
        if maintenance.get("until", 0) > now:
            return
        if now < self.engine.get("recovery_settle_until", 0):
            return
        previous = self.engine["recoveries"].get(service, {})
        last = previous.get("last_attempt_at")
        if last is not None and now - last < self.policy.restart_cooldown:
            return
        self.engine["recoveries"][service] = {"last_attempt_at": now, "count": previous.get("count", 0) + 1}
        self.engine["pending_action"] = service
        self.engine["recovery_settle_until"] = now + self.policy.native_grace
        # Commit the budget before issuing any side effect, even if the process dies.
        self._save_engine()
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO qq_recovery_events(at,incident_id,service,result) VALUES(?,?,?,?)",
                         (now, self.engine.get("incident_id"), service, "requested"))
        self.action_service = service
        self.action_task = asyncio.create_task(self.adapter.restart(service))

    async def tick(self):
        now = self.clock()
        await self._drain_action(now)
        maintenance = self.db.get_state("qq_supervisor", "maintenance", {})
        if maintenance.get("until", 0) > now:
            self.engine["failures"] = 0
            if not self.engine.get("incident_id"):
                self.engine.pop("first_failure_at", None)
            self._save_engine()
            return self._publish("maintenance", "deployment", now, maintenance_until=maintenance["until"])
        try:
            sample = await asyncio.wait_for(self.adapter.sample(), timeout=self.policy.probe_timeout)
            if not isinstance(sample, Probe):
                raise ValueError("Invalid probe result")
        except Exception:
            sample = Probe("unknown", "probe_failed")
        self._record_observation(sample, now)
        self.engine["last_probe_at"] = now
        if sample.kind == "online":
            incident = self.engine.get("incident_id")
            if incident:
                with self.db.transaction() as conn:
                    conn.execute("UPDATE qq_incidents SET closed_at=?,updated_at=?,status='recovered' WHERE id=?",
                                 (now, now, incident))
                elapsed = max(0, int(now - self.engine["first_failure_at"]))
                self.mail.enqueue(incident, "recovered", f"Kurisu QQ Bot 已恢复在线。\n故障编号：{incident}\n中断持续：{elapsed} 秒。")
                self.engine["last_recovered_at"] = now
            self.engine.update(failures=0, last_online_at=now)
            for key in ("first_failure_at", "incident_id", "reauth_latched", "reauth_reason", "blocked_kind", "reauth_pending"):
                self.engine.pop(key, None)
            self._save_engine()
            return self._publish("online", "qq_connected", now)
        self.engine.setdefault("first_failure_at", now)
        self.engine["failures"] += 1
        account_online = (sample.details.get("account_matches") is True
                          and sample.details.get("onebot_online") is True)
        if account_online:
            if self.engine.get("reauth_latched") or self.engine.get("reauth_pending"):
                # Successful QQ authentication may precede the reverse WS reconnect.
                self.engine["recovery_settle_until"] = now + self.policy.native_grace
            self.engine["last_authenticated_at"] = now
            for key in ("reauth_latched", "reauth_reason", "blocked_kind", "reauth_pending"):
                self.engine.pop(key, None)
        source_reason = sample.details.get("login_failure_reason")
        source_at = sample.source_at
        if (not account_online and source_reason in {"session_invalidated", "quick_login_rejected", "kicked_offline"}
                and isinstance(source_at, (int, float)) and math.isfinite(source_at)
                and source_at > max(self.engine.get("last_online_at", 0), self.engine.get("last_authenticated_at", 0))
                and source_at <= now + 5):
            self.engine["reauth_pending"] = {"at": source_at, "reason": source_reason}
        pending = self.engine.get("reauth_pending")
        if pending and not account_online and now - pending["at"] >= self.policy.native_grace:
            self.engine.update(reauth_latched=True, reauth_reason=pending["reason"], blocked_kind="reauth_required")
        if self.native_login and sample.kind in {"reauth_required", "wrong_account"}:
            self.engine.update(reauth_latched=True, reauth_reason=safe_code(sample.reason), blocked_kind=sample.kind)
        if self.engine.get("reauth_latched"):
            sample = Probe(self.engine.get("blocked_kind", "reauth_required"),
                           self.engine.get("reauth_reason", "authorization_required"))
        confirmed = self.engine["failures"] >= self.policy.confirmations
        if not confirmed:
            self._save_engine()
            return self._publish("suspect", sample.reason, now, probe_status=sample.kind)
        self._update_incident(sample.kind, sample.reason, now)
        age = now - self.engine["first_failure_at"]
        if self.native_login and sample.kind in {"reauth_required", "wrong_account"}:
            self._alert("reauth_required", sample.reason, now)
        elif age >= self.policy.alert_after:
            self._alert("offline", sample.reason, now)
        if age >= self.policy.native_grace and not self.engine.get("reauth_latched"):
            if sample.kind == "transport_down":
                self._start_action("qqbot", now)
            elif sample.kind == "core_unhealthy" and sample.reason != "qq_network_timeout":
                # A forced profile lookup can time out while the QQ process and
                # heartbeat remain alive. It is not sufficient evidence to tear
                # down the native login session. Keep diagnostics and alerts.
                self._start_action("napcat", now)
        self._save_engine()
        return self._publish(sample.kind, sample.reason, now, probe_status=sample.kind)

    async def close(self):
        if self.action_task is not None and not self.action_task.done():
            self.action_task.cancel()
            await asyncio.gather(self.action_task, return_exceptions=True)
