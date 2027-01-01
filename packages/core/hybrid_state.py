"""Group opt-in and bounded, content-free auxiliary model measurements."""

from __future__ import annotations

import json
import math
import time
import uuid
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone

TASKS = {
    "judge": "自动接话判断",
    "sticker": "表情选择",
    "url": "链接自动概括",
    "memory": "群聊记忆压缩",
    "learning": "动态画像学习",
    "history": "历史画像压缩",
}
DEFAULT_TASKS = {name: name in {"judge", "sticker", "url"} for name in TASKS}
ZONE = timezone(timedelta(hours=8))
NS = "hybrid"
STATS = "hybrid_stats"


def _get(conn, ns, key, default):
    row = conn.execute("SELECT value FROM state WHERE namespace=? AND key=?", (ns, key)).fetchone()
    return json.loads(row[0]) if row else default


def _put(conn, ns, key, value):
    conn.execute("INSERT OR REPLACE INTO state VALUES(?,?,?)", (ns, key, json.dumps(value)))


def _date(stamp, offset=0):
    return (datetime.fromtimestamp(stamp, ZONE).date() + timedelta(days=offset)).isoformat()


def validate_changes(changes):
    if not isinstance(changes, dict) or not changes or changes.keys() - (TASKS.keys() | {"mode","redact_text"}):
        raise ValueError("混合设置包含未知任务。")
    for name, value in changes.items():
        if name == "mode":
            if value not in ("original", "hybrid"):
                raise ValueError("请选择原模式或混合模式。")
        elif type(value) is not bool:
            raise ValueError("任务开关值无效。")


def _merge(target, incoming):
    for task, counts in incoming.items():
        merged = Counter(target.get(task, {}))
        merged.update(counts)
        target[task] = dict(merged)


def _summary(tasks):
    counts = Counter()
    for values in tasks.values():
        counts.update(values)
    n = counts["attempts"]
    bins = sorted((int(k[3:]), v) for k, v in counts.items() if k.startswith("ms:"))
    remaining = math.ceil(n * 0.95)
    p95 = None
    for ms, frequency in bins:
        remaining -= frequency
        if remaining <= 0:
            p95 = ms
            break
    return {
        "attempts": n,
        "success": counts["success"],
        "failed": counts["failed"],
        "gpt": counts["gpt"],
        "deepseek": counts["deepseek"],
        "busy": counts["why:busy"],
        "avg_ms": round(counts["latency"] / n) if n else None,
        "p95_ms": p95,
        "input": counts["input"] if counts["usage"] else None,
        "output": counts["output"] if counts["usage"] else None,
        "usage": counts["usage"],
        "reasons": {k[4:]: v for k, v in counts.items() if k.startswith("why:")},
        "tasks": {
            k: {"success": v.get("success", 0), "total": v.get("eligible", 0)} for k, v in tasks.items()
        },
    }


class HybridStore:
    def __init__(self, settings, db, *, clock=time.time):
        self.settings, self.db, self.clock = settings, db, clock
        self.bot = str(settings.bot_qq)
        self.pending = {}
        self._pruned_day = None

    def key(self, gid):
        return f"{self.bot}:group:{int(gid)}"

    def group(self, gid):
        cfg = self.db.get_state(NS, self.key(gid), {})
        return {
            "mode": cfg.get("mode", "original"),
            "redact_text": cfg.get("redact_text", False) is not False,
            "tasks": {**DEFAULT_TASKS, **cfg.get("tasks", {})},
            "revision": cfg.get("revision"),
        }

    def update(self, gid, changes):
        validate_changes(changes)
        with self.db.transaction() as conn:
            if gid not in _get(conn, "access", "groups", self.settings.group_ids):
                raise ValueError("该群未授权。")
            key = self.key(gid)
            cfg = _get(conn, NS, key, {})
            tasks = {**DEFAULT_TASKS, **cfg.get("tasks", {})}
            tasks.update({k: v for k, v in changes.items() if k in TASKS})
            _put(
                conn,
                NS,
                key,
                {
                    "mode": changes.get("mode", cfg.get("mode", "original")),
                    "redact_text": changes.get("redact_text", cfg.get("redact_text", False)),
                    "tasks": tasks,
                    "revision": uuid.uuid4().hex,
                },
            )

    def set_enabled(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("开关值无效。")
        self.db.set_state(NS, self.bot, {"enabled": enabled, "revision": uuid.uuid4().hex})

    def ticket(self, gid, task):
        """Snapshot of group consent and reset markers, not a substitute for business checks."""
        if not gid or not getattr(self.settings, "hybrid_enabled", False):
            return None
        with closing(self.db.connect()) as conn:
            global_cfg = _get(conn, NS, self.bot, {})
            cfg = _get(conn, NS, self.key(gid), {})
            if (
                not global_cfg.get("enabled", True)
                or cfg.get("mode") != "hybrid"
                or not cfg.get("tasks", {}).get(task, False)
                or gid not in _get(conn, "access", "groups", self.settings.group_ids)
            ):
                return None
            resets = tuple(
                conn.execute(
                    "SELECT key,value FROM state WHERE (namespace='group_context_reset' AND key=?) "
                    "OR (namespace='group_member_reset' AND key LIKE ?) ORDER BY key",
                    (self.key(gid), self.key(gid) + ":%"),
                )
            )
            return global_cfg.get("revision"), cfg["revision"], resets, cfg.get("redact_text", False) is not False

    def clear_group(self, gid):
        self.pending.pop(gid, None)
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM state WHERE namespace IN (?,?) AND key=?", (NS, STATS, self.key(gid)))

    def record(self, gid, task, *, elapsed=None, reason="", fallback="", usage=None, retry=False):
        # A logical auxiliary task counts once, including bypasses. Only actual HTTP attempts have latency.
        day = _date(self.clock())
        row = self.pending.setdefault(gid, {}).setdefault(day, {}).setdefault(task, Counter())
        row["retries" if retry else "eligible"] += 1
        if elapsed is not None:
            ms = max(0, round(elapsed * 1000))
            row["attempts"] += 1
            row["latency"] += ms
            row["ms:" + str(min(30000, math.ceil(ms / 100) * 100))] += 1
            row["failed" if reason else "success"] += 1
            if usage:
                row["input"] += usage[0]
                row["output"] += usage[1]
                row["usage"] += 1
        if reason:
            row["why:" + reason] += 1
        if fallback:
            row[fallback] += 1

    def flush(self):
        today = _date(self.clock())
        cutoff = _date(self.clock(), -29)
        if today != self._pruned_day:
            # Also expire daily buckets for groups that no longer receive requests.
            with closing(self.db.connect()) as conn:
                rows = conn.execute(
                    "SELECT key, value FROM state WHERE namespace=? AND key LIKE ?",
                    (STATS, self.bot + ":group:%"),
                ).fetchall()
            stale = [k for k, v in rows if any(d < cutoff for d in json.loads(v)["days"])]
            if stale:
                with self.db.transaction() as conn:
                    for key in stale:
                        saved = _get(conn, STATS, key, None)
                        if saved:
                            saved["days"] = {d: v for d, v in saved["days"].items() if d >= cutoff}
                            _put(conn, STATS, key, saved)
            self._pruned_day = today
        if not self.pending:
            return
        with self.db.transaction() as conn:
            allowed = _get(conn, "access", "groups", self.settings.group_ids)
            for gid, buckets in self.pending.items():
                if gid not in allowed:
                    continue
                key = self.key(gid)
                group = _get(conn, STATS, key, {"days": {}, "all": {}})
                for day, tasks in buckets.items():
                    _merge(group["all"], tasks)
                    _merge(group["days"].setdefault(day, {}), tasks)
                group["days"] = {d: v for d, v in group["days"].items() if d >= cutoff}
                _put(conn, STATS, key, group)
        self.pending.clear()

    def view(self, gid=None):
        today = _date(self.clock())
        daily, total = {}, {}
        with closing(self.db.connect()) as conn:
            runtime = _get(conn, NS, self.bot + ":runtime", {})
            enabled = _get(conn, NS, self.bot, {}).get("enabled", True)
            allowed = _get(conn, "access", "groups", self.settings.group_ids)
            groups = allowed if gid is None else [gid] if gid in allowed else []
            for group in groups:
                saved = _get(conn, STATS, self.key(group), {})
                _merge(daily, saved.get("days", {}).get(today, {}))
                _merge(total, saved.get("all", {}))
        return {
            "runtime": runtime,
            "enabled": enabled,
            "labels": TASKS,
            "today": _summary(daily),
            "total": _summary(total),
            "date": today,
            **(self.group(gid) if gid is not None else {}),
        }
