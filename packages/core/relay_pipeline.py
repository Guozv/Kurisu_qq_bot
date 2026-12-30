"""Relay V2 dual-stage persistent evaluation pipeline (Parts B, C, D, E, F).

Round-2 hardened implementation:
- P0-1: Strict image consent (`src["images"]`), blacklist & excluded re-checks before call and commit.
- P0-2: Persistent V2 `enabled_at` + `relay_cutover` + `rule["since"]` guard against old-material auto-send.
- P1-1: Automatic Qwen vision probe & recovery (`waiting_vision` vs permanent `revoked`).
- P1-2: Automatic recovery from GPT intake/outbound quota limits & target hourly limits (`waiting_quota`).
- P1-3: Authoritative Outbox receipt -> V2 state sync (`in_outbox` -> `sending` -> `sent`/`delivery_failed`/`delivery_uncertain`).
- P1-4: Manual rescore honors exact selected model, deduplicates items, never auto-sends.
- P1-5: Full legacy filter parity (`domains`, `repeats`, `in_hours`) & `rule_rev` validation.
- Truncation recovery: detects Qwen truncation and auto-splits multi-item batches in half.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from contextlib import closing
from urllib.parse import urlsplit

from .memory_privacy import _PRIVACY_URL_RE
from .profile_memory import ProfileError
from .relay_ai import RelayAIError
from .relay_context import related
from .relay_delivery import active, available, enqueue, material
from .relay_preferences import RelayPreferences
from .relay_quota import RelayQuota
from .relay_state import config, in_hours, scope, targets
from .relay_topics import eligible
from .relay_v2 import (
    CATEGORY_TO_PRIMARY,
    OFFLINE_BACKOFF,
    PRIORITY_HISTORY,
    PRIORITY_LIVE,
    PRIORITY_RETRY,
    PROMPT_VERSION,
    REACTION_CATEGORIES,
    STOPPED_CANDIDATE_STATUSES,
    build_cache_key,
    can_reuse_intake_as_outbound,
    category_matches_lane,
    context_fingerprint,
    effective_intake_model,
    effective_outbound_model,
    intake_threshold_for,
    normalize_v2_config,
    outbound_threshold_for,
    primary_score_for,
    standard_version,
)

logger = logging.getLogger(__name__)

INTAKE_ACTIVE_STATUSES = ("pending_intake", "waiting_intake_quota", "waiting_quota", "waiting_vision")
OUTBOUND_ACTIVE_STATUSES = ("pending_outbound", "waiting_outbound_quota", "waiting_quota", "waiting_vision")
DELIVERY_ACTIVE_STATUSES = ("pending_delivery", "waiting_delivery_quota")
_SPLITTABLE_CODES = frozenset(("truncated", "generation_timeout", "invalid_json"))
_OFFLINE_CODES = frozenset(("connect_failed", "offline"))


def _item_body(row: dict) -> str:
    return " ".join(n.get("text", "") for n in row.get("nodes", [])).casefold()


def _has_image(row: dict) -> bool:
    return any(n.get("images") for n in row.get("nodes", []))


def _is_truncated_error(msg: str) -> bool:
    lower = (msg or "").casefold()
    return any(k in lower for k in ("内容不完整", "truncated", "thinking_limit", "incomplete_stream", "截断"))


def _classify_error(exc: RelayAIError) -> str:
    code = getattr(exc, "error_code", "") or ""
    if code:
        return code
    msg = str(exc).casefold()
    if _is_truncated_error(msg):
        return "truncated"
    if "连接" in msg or "connect" in msg:
        return "connect_failed"
    if "首包" in msg or "first_timeout" in msg:
        return "first_timeout"
    if "超时" in msg or "timeout" in msg:
        return "generation_timeout"
    if "格式无效" in msg or "invalid_json" in msg or "json" in msg:
        return "invalid_json"
    if "限流" in msg or "额度" in msg or "rate_limit" in msg:
        return "rate_limit"
    if "忙" in msg or "busy" in msg:
        return "busy"
    if "授权" in msg or "revoked" in msg:
        return "revoked"
    if "离线" in msg or "offline" in msg or "unconfigured" in msg:
        return "offline"
    return "error"


def compute_queue_alerts(workers: dict, metrics: dict, quota: dict, now: float) -> list[dict]:
    """Compute Part G anomaly alerts from real runtime telemetry."""
    alerts: list[dict] = []
    iw = workers.get("intake") or {}
    offline_since = float(iw.get("offline_since") or 0.0)
    if offline_since and (now - offline_since) >= 600:
        alerts.append({"code": "qwen_offline", "level": "error", "message": f"Qwen 已连续离线超过 {int((now - offline_since) // 60)} 分钟"})
    live_waiting = int(iw.get("live_waiting") or 0)
    if live_waiting > 30:
        alerts.append({"code": "live_backlog", "level": "warn", "message": f"实时初评队列积压 {live_waiting} 条"})
    oldest_wait = float(metrics.get("oldest_live_wait_seconds") or 0.0)
    if oldest_wait > 600:
        alerts.append({"code": "high_latency", "level": "warn", "message": f"最老实时素材已等待 {int(oldest_wait // 60)} 分钟"})
    rec_n = int(metrics.get("recent_sample_count") or 0)
    fail_rate = float(metrics.get("recent_failure_rate") or 0.0)
    if rec_n >= 5 and fail_rate > 30.0:
        alerts.append({"code": "model_error_rate", "level": "error", "message": f"最近 {rec_n} 次请求失败率达 {fail_rate:.1f}%"})
    gpt_q = (quota or {}).get("gpt") or {}
    if gpt_q.get("recover_at"):
        alerts.append({
            "code": "gpt_quota_exhausted",
            "level": "warn",
            "message": "GPT 复评额度已达上限，等待自动恢复",
            "recover_at": gpt_q["recover_at"],
        })
    last_prog = float(iw.get("last_progress_at") or 0.0)
    if (
        not iw.get("paused")
        and iw.get("state") not in ("working", "offline", "waiting_quota")
        and live_waiting > 0
        and last_prog > 0
        and (now - last_prog) >= 300
    ):
        alerts.append({"code": "worker_stuck", "level": "error", "message": "存在可执行任务但超过 5 分钟无进展，请检查 Worker"})
    return alerts


def _rule_local_filter(row: dict, rule: dict, *, repeat_counts: Counter | None = None, check_hours: bool = True) -> str:
    """Full parity with V1 `_eligible()` + `_triggers()`. Returns skip code or empty string."""
    if check_hours and not in_hours(rule, row["at"]):
        return "outside_hours"
    if rule.get("include") and row["uid"] not in rule["include"]:
        return "sender"
    if row["uid"] in rule.get("exclude", []):
        return "sender"
    if rule.get("kinds") and row["kind"] not in rule["kinds"]:
        return "kind"
    if rule.get("lane") == "art" and row["kind"] != "image":
        return "kind"
    body = _item_body(row)
    if any(w.casefold() in body for w in rule.get("blocked", [])):
        return "blocked"
    if int(rule.get("repeats", 0) or 0) > 0 and repeat_counts is not None:
        if repeat_counts.get(row.get("fingerprint", ""), 0) < int(rule["repeats"]):
            return "trigger"
    if rule.get("keywords") and not any(w.casefold() in body for w in rule["keywords"]):
        return "trigger"
    if rule.get("domains"):
        hosts = [urlsplit(m[0]).hostname or "" for m in _PRIVACY_URL_RE.finditer(body)]
        if not any(
            h == d.casefold() or h.endswith("." + d.casefold())
            for h in hosts
            for d in rule["domains"]
        ):
            return "trigger"
    return ""


def _needs_context(item: dict, assessment: dict) -> bool:
    if item.get("context_required"):
        return True
    if assessment.get("context_required"):
        return True
    if CATEGORY_TO_PRIMARY.get(assessment.get("category", "")) == "上下文依赖":
        return True
    humor = assessment.get("humor_score")
    if type(humor) is int and humor >= 30 and (assessment.get("context_reason") or "").strip():
        return True
    return False


def _retry_delay(attempts: int, backoff: list[int]) -> int:
    if not backoff:
        backoff = [60, 300, 900]
    return int(backoff[min(max(0, attempts - 1), len(backoff) - 1)])


def _aggregate_outbox_status(per_target: dict[str, str]) -> str:
    """Derive a truthful aggregate status across multiple target groups (P1-4)."""
    if not per_target:
        return "in_outbox"
    vals = set(per_target.values())
    if "pending_delivery" in vals:
        return "pending_delivery"
    if "waiting_delivery_quota" in vals:
        return "waiting_delivery_quota"
    if "delivery_uncertain" in vals:
        return "delivery_uncertain"
    if "sending" in vals:
        return "sending"
    if "in_outbox" in vals:
        return "in_outbox"
    if "sent" in vals:
        if vals & {"delivery_failed", "cancelled"}:
            return "partial_sent"
        return "sent"
    if "delivery_failed" in vals:
        return "delivery_failed"
    if vals == {"duplicate"}:
        return "duplicate"
    if "cancelled" in vals:
        return "cancelled"
    return "in_outbox"


def sync_delivery_statuses(db, cache, owner_key: str) -> int:
    """Synchronize authoritative Outbox / relay_deliveries receipts back into V2 tables.

    P1-2: Honors `retry_after_at` so stale `failed`/`cancelled` rows from an earlier
          attempt never overwrite a fresh retry, while ALWAYS honoring `sent` and
          `uncertain` so we never double-send.
    P2-1: Skips unchanged rows to avoid unnecessary SQLite writes.
    """
    with closing(db.connect()) as c:
        rows = c.execute(
            """SELECT d.id, d.target, d.ids, d.rule, d.receipt, d.at, o.status, o.last_error
               FROM relay_deliveries d
               JOIN outbox o ON o.dedupe_key='relay:'||d.id
               WHERE d.scope=? AND d.rule!=''
               ORDER BY d.at DESC, o.id DESC LIMIT 300""",
            (owner_key,),
        ).fetchall()
    if not rows:
        return 0
    # Latest record per (item_id, rule, target), plus any historical sent/uncertain lock.
    records: dict[tuple[str, str, str], list[tuple[float, str, str]]] = {}
    for row in rows:
        try:
            item_ids = json.loads(row["ids"] or "[]")
        except (TypeError, ValueError):
            continue
        ost = row["status"]
        if ost == "sent" and row["receipt"]:
            mapped = "sent"
        elif ost == "sending":
            mapped = "sending"
        elif ost == "pending":
            mapped = "in_outbox"
        elif ost == "uncertain":
            mapped = "delivery_uncertain"
        elif ost == "cancelled":
            mapped = "cancelled"
        else:
            mapped = "delivery_failed"
        err = str(row["last_error"] or "")[:100]
        at = float(row["at"] or 0.0)
        for iid in item_ids:
            records.setdefault((iid, row["rule"], str(row["target"])), []).append((at, mapped, err))

    pairs = {(iid, rule_id) for iid, rule_id, _ in records}
    updated = 0
    with cache._db(write=True) as conn:
        for iid, rule_id in pairs:
            cand = conn.execute(
                "SELECT status, target_statuses, skip_reason, retry_after_at FROM relay_candidates "
                "WHERE owner=? AND item_id=? AND rule_id=?",
                (cache.owner, iid, rule_id),
            ).fetchone()
            if not cand:
                continue
            retry_after = float(cand["retry_after_at"] or 0.0)
            try:
                existing_ts = json.loads(cand["target_statuses"] or "{}")
                if not isinstance(existing_ts, dict):
                    existing_ts = {}
            except (TypeError, ValueError):
                existing_ts = {}
            merged_ts = dict(existing_ts)
            err = ""
            for (r_iid, r_rule, target), entries in records.items():
                if r_iid != iid or r_rule != rule_id:
                    continue
                # Always respect any authoritative sent / uncertain row regardless of retry_after.
                locked = next((m for _, m, _ in entries if m in ("sent", "delivery_uncertain")), None)
                if locked:
                    merged_ts[target] = locked
                    continue
                # Otherwise only apply attempts at or after retry_after_at (if a retry is active!).
                latest_at, latest_status, latest_err = entries[0]
                if retry_after > 0 and latest_at < retry_after and existing_ts.get(target) in ("pending_delivery", "waiting_delivery_quota"):
                    continue
                merged_ts[target] = latest_status
                if latest_err:
                    err = latest_err
            agg = _aggregate_outbox_status(merged_ts)
            ts_json = json.dumps(merged_ts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            # P0: Manual/consent stop states (cancelled, excluded, revoked) MUST NOT be
            # overwritten by receipt sync! Preserve authoritative sent/uncertain receipts
            # in target_statuses ONLY, while keeping the candidate locked as stopped.
            if cand["status"] in STOPPED_CANDIDATE_STATUSES:
                if cand["target_statuses"] != ts_json:
                    conn.execute(
                        "UPDATE relay_candidates SET target_statuses=? WHERE owner=? AND item_id=? AND rule_id=?",
                        (ts_json, cache.owner, iid, rule_id),
                    )
                    updated += 1
                continue
            if cand["status"] == agg and cand["target_statuses"] == ts_json and (not err or cand["skip_reason"] == err):
                continue
            conn.execute(
                """UPDATE relay_candidates
                   SET status=?, target_statuses=?, skip_reason=CASE WHEN ?!='' THEN ? ELSE skip_reason END
                   WHERE owner=? AND item_id=? AND rule_id=?""",
                (agg, ts_json, err, err, cache.owner, iid, rule_id),
            )
            conn.execute(
                """UPDATE relay_evaluation_jobs
                   SET status=?, skip_reason=CASE WHEN ?!='' THEN ? ELSE skip_reason END
                   WHERE owner=? AND item_id=? AND rule_id=? AND stage IN ('delivery','outbound')
                     AND status NOT IN ('cancelled','excluded','revoked')
                     AND (status!=? OR (? != '' AND skip_reason!=?))""",
                (agg, err, err, cache.owner, iid, rule_id, agg, err, err),
            )
            updated += 1
    return updated


class RelayPipelineV2:
    """Orchestrates V2.1 event-driven persistent queues using existing RelayRuntime components."""

    def __init__(self, runtime):
        self.rt = runtime
        self.cache = runtime.cache
        self.quota = RelayQuota(runtime.cache, clock=runtime.clock)
        self.prefs = RelayPreferences(runtime.cache, clock=runtime.clock)
        self.key = scope(runtime.s)
        # Lazy per-loop asyncio primitives
        self._loop = None
        self._intake_event: asyncio.Event | None = None
        self._outbound_event: asyncio.Event | None = None
        self._delivery_event: asyncio.Event | None = None
        self._stop_event: asyncio.Event | None = None
        self._qwen_sem: asyncio.Semaphore | None = None
        self._qwen_sem_cap: int = 1
        # Fairness & adaptive batching state
        self._intake_last_gid = ""
        self._outbound_last_gid = ""
        self._live_batches_since_history = 0
        self._adaptive_batch_cap = 0  # 0 means use configured intake_batch_size
        self._stable_intake_streak = 0
        self._timeout_intake_streak = 0
        # Offline backoff state (15s -> 30s -> 60s -> 120s -> 300s)
        self._qwen_offline_streak = 0
        self._qwen_offline_since = 0.0
        self._qwen_offline_until = 0.0
        self._outbound_waiting_qwen = 0
        # Live worker telemetry
        self._intake_state = "idle"
        self._intake_active_items = 0
        self._intake_active_images = 0
        self._intake_started_at = 0.0
        self._intake_last_error = ""
        self._outbound_state = "idle"
        self._outbound_last_error = ""
        self._last_progress_at = 0.0
        self._last_runtime_snapshot = None
        self._last_runtime_publish = 0.0
        self._last_enabled_state = None
        self._last_config_version = None
        self._startup_synced = False
        self._seed_pending = False
        self._seed_cursor: tuple[float, str] = (0.0, "")
        self._last_active_intake: dict[str, str] = {}
        self._resume_backfill_gids: set[str] = set()
        self.stopping = False

    def _ensure_events(self):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._loop is not loop or self._intake_event is None:
            self._loop = loop
            self._intake_event = asyncio.Event()
            self._outbound_event = asyncio.Event()
            self._delivery_event = asyncio.Event()
            self._stop_event = asyncio.Event()
            cap = max(1, int(getattr(getattr(self.rt, "s", None), "local_llm_max_concurrency", 1) or 1))
            self._qwen_sem = asyncio.Semaphore(cap)
            self._qwen_sem_cap = cap

    @property
    def intake_event(self) -> asyncio.Event:
        self._ensure_events()
        return self._intake_event

    @property
    def outbound_event(self) -> asyncio.Event:
        self._ensure_events()
        return self._outbound_event

    @property
    def delivery_event(self) -> asyncio.Event:
        self._ensure_events()
        return self._delivery_event

    @property
    def stop_event(self) -> asyncio.Event:
        self._ensure_events()
        return self._stop_event

    @property
    def qwen_semaphore(self) -> asyncio.Semaphore:
        self._ensure_events()
        return self._qwen_sem

    def notify_intake(self, *_args, **_kwargs) -> None:
        if self._intake_event is not None:
            self._intake_event.set()

    def notify_outbound(self, *_args, **_kwargs) -> None:
        if self._outbound_event is not None:
            self._outbound_event.set()

    def notify_delivery(self, *_args, **_kwargs) -> None:
        if self._delivery_event is not None:
            self._delivery_event.set()

    def notify_all(self) -> None:
        self.notify_intake()
        self.notify_outbound()
        self.notify_delivery()

    def request_stop(self) -> None:
        self.stopping = True
        if self._stop_event is not None:
            self._stop_event.set()
        self.notify_all()

    def intake_policy(self, gid: str) -> dict:
        """Called by RelayCapture when persisting a new item to decide atomic intake enqueue."""
        with closing(self.rt.db.connect()) as c:
            cfg = config(c, self.rt.s)
        v2 = self._v2(cfg)
        if not v2.get("enabled"):
            return {"enqueue": False, "paused": False}
        src = cfg["sources"].get(str(gid))
        if not src or not src.get("enabled") or not src.get("models"):
            return {"enqueue": False, "paused": False}
        model = effective_intake_model(v2, str(gid))
        if model not in ("qwen", "gpt"):
            return {"enqueue": False, "paused": True}
        return {"enqueue": True, "paused": False, "model": model, "config_version": int(v2.get("intake_config_version", v2.get("config_version", 1)))}

    def mark_backfill_pending(self, gid: str) -> None:
        """Scene B fix: persist a versioned backfill marker after a paused-policy capture commits.

        If the source resumed and finished scanning between `intake_policy()` and
        `cache.save()`, bumping the marker generation guarantees the next worker pass
        discovers and scores the item (and wakes immediately if already active).
        If the source is still paused, the marker sits silently until resume.
        If source consent was revoked, no marker is written.
        """
        from .relay import _bump_backfill_generations

        g = str(gid)
        should_wake = False
        with self.rt.db.transaction() as c:
            cfg = config(c, self.rt.s)
            v2 = self._v2(cfg)
            src = cfg["sources"].get(g)
            if not v2.get("enabled") or not src or not src.get("enabled") or not src.get("models"):
                return
            _bump_backfill_generations(c, self.key, [g])
            should_wake = (
                not v2.get("paused")
                and not v2.get("intake_paused")
                and effective_intake_model(v2, g) in ("qwen", "gpt")
            )
        if should_wake:
            self.notify_intake()

    def _active_intake_sources(self, cfg: dict, v2: dict) -> list[str]:
        return [
            gid for gid, src in cfg["sources"].items()
            if src["enabled"] and src["models"] and effective_intake_model(v2, gid) != "paused"
        ]

    def _active_outbound_sources(self, cfg: dict) -> list[str]:
        return [
            gid for gid, src in cfg["sources"].items()
            if src["enabled"] and src["models"]
        ]

    def _consume_persisted_backfill(self, cfg: dict, v2: dict) -> int:
        """P1-1 / Scene A: Seed any source gids persisted in `relay_backfill_v2`.

        Uses per-gid monotonic generations (with backwards-compatible legacy list read).
        After scanning, deletes ONLY entries whose generation still matches the snapshot
        we scanned, so a concurrent second resume on the SAME group is never lost.
        """
        from .relay import _parse_backfill_markers

        markers = _parse_backfill_markers(self.rt.db.get_state("relay_backfill_v2", self.key, {}))
        if not markers:
            return 0
        ready_snapshot = {
            g: gen for g, gen in markers.items()
            if g in cfg["sources"]
            and cfg["sources"][g]["enabled"]
            and cfg["sources"][g]["models"]
            and effective_intake_model(v2, g) != "paused"
        }
        if not ready_snapshot:
            return 0
        ready_gids = sorted(ready_snapshot)
        seeded = 0
        after_at, after_id = 0.0, ""
        while True:
            n, after_at, after_id, has_more = self.cache.seed_untracked_batch(
                ready_gids,
                model=v2["intake_model"],
                config_version=int(v2.get("intake_config_version", v2.get("config_version", 1))),
                limit=200,
                after_at=after_at,
                after_id=after_id,
            )
            seeded += n
            if not has_more:
                break
        # Atomically clear ONLY gids whose generation did NOT advance during our scan!
        with self.rt.db.transaction() as c:
            row = c.execute(
                "SELECT value FROM state WHERE namespace='relay_backfill_v2' AND key=?",
                (self.key,),
            ).fetchone()
            current = _parse_backfill_markers(json.loads(row[0]) if row and row[0] else {})
            for g, scanned_gen in ready_snapshot.items():
                if current.get(g) == scanned_gen:
                    current.pop(g, None)
            if current:
                c.execute(
                    "INSERT INTO state(namespace,key,value) VALUES('relay_backfill_v2',?,?) "
                    "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
                    (self.key, json.dumps(current, ensure_ascii=False, sort_keys=True)),
                )
            else:
                c.execute(
                    "DELETE FROM state WHERE namespace='relay_backfill_v2' AND key=?",
                    (self.key,),
                )
        return seeded

    def _detect_resumed_sources(self, cfg: dict, v2: dict) -> list[str]:
        """Track per-source pause->active transitions and queue targeted backfill (P1-4)."""
        current: dict[str, str] = {}
        resumed: list[str] = []
        for gid, src in cfg["sources"].items():
            eff = effective_intake_model(v2, gid) if (src["enabled"] and src["models"]) else "paused"
            current[gid] = eff
            if gid in self._last_active_intake:
                prev = self._last_active_intake[gid]
                if prev == "paused" and eff in ("qwen", "gpt"):
                    resumed.append(gid)
            elif self._startup_synced and eff in ("qwen", "gpt"):
                resumed.append(gid)
        self._last_active_intake = current
        if resumed:
            self._resume_backfill_gids.update(resumed)
        return resumed

    def schedule_source_backfill(self, gids: list[str]) -> None:
        self._resume_backfill_gids.update(str(g) for g in gids if g)
        self.notify_intake()

    def _seed_one_page(self, cfg: dict, v2: dict, *, limit: int = 200) -> int:
        """Run at most one paginated seed batch (for non-blocking startup & source resume)."""
        total_seeded = 0
        # 1) Targeted backfill for any source(s) that resumed from paused!
        if self._resume_backfill_gids:
            gids = sorted(
                g for g in self._resume_backfill_gids
                if g in cfg["sources"]
                and cfg["sources"][g]["enabled"]
                and cfg["sources"][g]["models"]
                and effective_intake_model(v2, g) != "paused"
            )
            self._resume_backfill_gids.clear()
            if gids:
                after_at, after_id = 0.0, ""
                while True:
                    n, after_at, after_id, has_more = self.cache.seed_untracked_batch(
                        gids,
                        model=v2["intake_model"],
                        config_version=int(v2.get("intake_config_version", v2.get("config_version", 1))),
                        limit=limit,
                        after_at=after_at,
                        after_id=after_id,
                    )
                    total_seeded += n
                    if not has_more:
                        break
        # 2) One chunk of startup migration if still pending.
        if self._seed_pending:
            sources = self._active_intake_sources(cfg, v2)
            if not sources:
                return total_seeded
            after_at, after_id = self._seed_cursor
            n, last_at, last_id, has_more = self.cache.seed_untracked_batch(
                sources,
                model=v2["intake_model"],
                config_version=int(v2.get("intake_config_version", v2.get("config_version", 1))),
                limit=limit,
                after_at=after_at,
                after_id=after_id,
            )
            total_seeded += n
            self._seed_cursor = (last_at, last_id)
            self._seed_pending = has_more
            if not has_more:
                self._seed_cursor = (0.0, "")
        return total_seeded

    def startup_sync(self, cfg: dict | None = None, *, max_batches: int = 0) -> int:
        """Run on startup or V2 enable: clean redundant jobs and paginate ALL unscored items at P3.

        When `max_batches=0` (default synchronous call), drains all pages cleanly so
        450+ item backlogs are fully queued. When `max_batches=1` (from async worker),
        queues one page at a time so live P1 items run between migration chunks.
        """
        if cfg is None:
            with closing(self.rt.db.connect()) as c:
                cfg = config(c, self.rt.s)
        v2 = self._v2(cfg)
        if not v2.get("enabled"):
            return 0
        removed = self.cache.migrate_redundant_history_intake_jobs()
        archived_n = self.cache.archive_existing_reaction_stickers()
        sources = self._active_intake_sources(cfg, v2)
        seeded = 0
        if sources:
            if not self._seed_pending:
                self._seed_cursor = (0.0, "")
            self._seed_pending = True
            batches = 0
            while self._seed_pending:
                seeded += self._seed_one_page(cfg, v2, limit=200)
                batches += 1
                if max_batches > 0 and batches >= max_batches:
                    break
        else:
            self._seed_pending = False
            self._seed_cursor = (0.0, "")
        self._startup_synced = True
        self._last_enabled_state = True
        self._last_config_version = int(v2.get("config_version", 1))
        self._last_active_intake = {
            gid: (effective_intake_model(v2, gid) if (src["enabled"] and src["models"]) else "paused")
            for gid, src in cfg["sources"].items()
        }
        if seeded or removed or archived_n:
            logger.info(
                "Relay V2.1 startup sync: cleaned=%d redundant history jobs, archived=%d reaction stickers, seeded=%d unscored items",
                removed, archived_n, seeded,
            )
        if seeded:
            self.notify_intake()
        return seeded

    def _record_qwen_success(self, v2: dict) -> None:
        self._qwen_offline_streak = 0
        self._qwen_offline_since = 0.0
        self._qwen_offline_until = 0.0
        self._intake_last_error = ""
        self._last_progress_at = self.rt.clock()
        self._timeout_intake_streak = 0
        self._stable_intake_streak += 1
        cfg_cap = int(v2.get("intake_batch_size", 4))
        if self._adaptive_batch_cap and self._adaptive_batch_cap < cfg_cap and self._stable_intake_streak >= 3:
            self._adaptive_batch_cap = min(cfg_cap, max(self._adaptive_batch_cap * 2, self._adaptive_batch_cap + 1))
            self._stable_intake_streak = 0

    def _record_qwen_offline(self, error: str) -> float:
        now = self.rt.clock()
        if self._qwen_offline_streak == 0:
            self._qwen_offline_since = now
        self._qwen_offline_streak += 1
        delay = OFFLINE_BACKOFF[min(self._qwen_offline_streak - 1, len(OFFLINE_BACKOFF) - 1)]
        self._qwen_offline_until = now + delay
        self._intake_last_error = error[:120]
        self._intake_state = "offline"
        return self._qwen_offline_until

    def _effective_intake_batch_size(self, v2: dict) -> int:
        cfg_cap = max(1, int(v2.get("intake_batch_size", 4)))
        if self._adaptive_batch_cap > 0:
            return min(cfg_cap, max(1, self._adaptive_batch_cap))
        return cfg_cap

    def _worker_snapshot(self, cfg: dict | None = None) -> dict:
        now = self.rt.clock()
        if cfg is None:
            with closing(self.rt.db.connect()) as c:
                cfg = config(c, self.rt.s)
        v2 = self._v2(cfg)
        quota = self.quota.summary(v2)
        tiers = self.cache.count_runnable_by_tier("intake", INTAKE_ACTIVE_STATUSES)
        out_waiting = self.cache.count_runnable_by_tier("outbound", OUTBOUND_ACTIVE_STATUSES)["total"]
        metrics = self.cache.throughput_metrics(
            window_seconds=600,
            current_batch_size=self._intake_active_items,
        )
        intake_paused = bool(v2.get("paused") or v2.get("intake_paused"))
        outbound_paused = bool(v2.get("paused") or v2.get("outbound_paused"))
        intake_state = "paused" if intake_paused else (
            "offline" if self._qwen_offline_until > now else self._intake_state
        )
        outbound_state = "paused" if outbound_paused else (
            "waiting_quota" if (quota.get("gpt") or {}).get("recover_at") and v2.get("default_outbound_model") == "gpt"
            else self._outbound_state
        )
        elapsed = round(max(0.0, now - self._intake_started_at), 1) if self._intake_started_at else 0.0
        workers = {
            "intake": {
                "model": v2.get("intake_model", "qwen"),
                "state": intake_state,
                "current_batch_items": self._intake_active_items,
                "current_batch_images": self._intake_active_images,
                "elapsed_seconds": elapsed,
                "live_waiting": tiers[0] + tiers[1],
                "retry_waiting": tiers[2],
                "history_waiting": tiers[3],
                "rate_per_min": metrics["intake_per_min"],
                "eta_seconds": metrics["eta_seconds"],
                "offline_since": self._qwen_offline_since,
                "offline_until": self._qwen_offline_until,
                "adaptive_batch_cap": self._effective_intake_batch_size(v2),
                "last_progress_at": self._last_progress_at,
                "last_error": self._intake_last_error,
                "paused": intake_paused,
            },
            "outbound": {
                "model": v2.get("default_outbound_model", "gpt"),
                "state": outbound_state,
                "waiting": out_waiting,
                "hourly_used": (quota.get("gpt") or {}).get("hourly_requests", 0),
                "hourly_limit": (quota.get("gpt") or {}).get("hourly_limit", v2.get("gpt_hourly_limit", 6)),
                "daily_used": (quota.get("gpt") or {}).get("requests", 0),
                "daily_limit": (quota.get("gpt") or {}).get("daily_limit", v2.get("gpt_daily_limit", 30)),
                "avg_seconds": round(float((quota.get("gpt") or {}).get("avg_ms", 0.0)) / 1000.0, 1),
                "recover_at": (quota.get("gpt") or {}).get("recover_at", 0.0),
                "last_error": self._outbound_last_error,
                "paused": outbound_paused,
            },
            "history_paused": bool(v2.get("history_paused")),
            "updated_at": now,
        }
        alerts = compute_queue_alerts(workers, metrics, quota, now)
        return {"workers": workers, "metrics": metrics, "alerts": alerts}

    def publish_runtime_state(self, *, force: bool = False) -> None:
        now = self.rt.clock()
        if not force and (now - self._last_runtime_publish) < 4.0:
            return
        snap = self._worker_snapshot()
        # Compare without volatile updated_at/elapsed_seconds to skip no-op SQLite writes when idle!
        sig = (
            snap["workers"]["intake"]["state"],
            snap["workers"]["intake"]["current_batch_items"],
            snap["workers"]["intake"]["live_waiting"],
            snap["workers"]["intake"]["retry_waiting"],
            snap["workers"]["intake"]["history_waiting"],
            snap["workers"]["intake"]["paused"],
            snap["workers"]["intake"]["offline_until"],
            snap["workers"]["outbound"]["state"],
            snap["workers"]["outbound"]["waiting"],
            snap["workers"]["outbound"]["paused"],
            snap["workers"]["history_paused"],
            len(snap["alerts"]),
        )
        if not force and sig == self._last_runtime_snapshot:
            return
        self._last_runtime_snapshot = sig
        self._last_runtime_publish = now
        self.rt.db.set_state("relay_runtime_v2", self.key, snap)

    def _v2(self, cfg: dict) -> dict:
        return normalize_v2_config(cfg.get("v2"))

    def _ocr_policy(self, cfg: dict, gid: str) -> bool:
        rules = [r for r in cfg["rules"].values() if r["enabled"] and gid in r["sources"]]
        return not rules or any(r.get("image_ocr", True) is not False for r in rules)

    def _auth_scope(self, gid: str) -> str:
        return f"{self.key}:{gid}"

    def _auto_boundary(self, v2: dict, rule: dict | None = None) -> float:
        """P0-2: Old material collected before cutover, V2 enable, or rule creation is review_only."""
        auto_since = float(getattr(self.rt, "_auto_since", 0.0) or 0.0)
        enabled_at = float(v2.get("enabled_at", 0.0) or 0.0)
        rule_since = float((rule or {}).get("since", 0.0) or 0.0)
        return max(auto_since, enabled_at, rule_since)

    def _is_too_old_for_auto(self, item: dict, v2: dict, rule: dict | None, now: float) -> bool:
        at = float(item.get("at", 0))
        if at < self._auto_boundary(v2, rule):
            return True
        max_hours = int((rule or {}).get("max_auto_age_hours") or v2.get("max_auto_age_hours", 6))
        return (now - at) > max_hours * 3600

    def _repeat_counts(self, gid: str) -> Counter:
        rows, _ = self.cache.list(int(gid), limit=500)
        return Counter(r.get("fingerprint", "") for r in rows)

    def _check_source_auth(self, gid: str, rev: int | None = None, *, model: str = "", require_images: bool = False) -> bool:
        with closing(self.rt.db.connect()) as c:
            cfg = config(c, self.rt.s)
            if not active(c, self.rt.s, cfg, gid, rev=rev):
                return False
            src = cfg["sources"].get(gid, {})
            if not src.get("models"):
                return False
            if require_images and not src.get("images"):
                return False
            if model == "gpt" and not self.rt.db.get_state("features", "gpt", self.rt.s.chatgpt_chat_enabled):
                return False
            return True

    def _maybe_probe_vision(self, model: str, src: dict) -> bool:
        """P1-1: Auto-probe Qwen vision capability when authorized and due."""
        return bool(
            model == "qwen"
            and src.get("images")
            and not self.rt.ai.vision_ready
            and self.rt.clock() >= getattr(self.rt, "next_probe", 0)
        )

    def _split_truncated_batch(self, items_to_eval: list, *, stage: str, v2: dict, error_code: str = "truncated") -> bool:
        """P0 / P1-3 / V2.1: Persistently split active items into halves (4 -> 2 -> 1).

        Checks `cancel_generation` and performs atomic conditional updates so a
        cancelled, excluded, or revoked task is NEVER resurrected during a timeout,
        truncation, or invalid-JSON split!
        """
        if len(items_to_eval) < 2:
            return False
        import secrets

        active_pairs = [
            pair for pair in items_to_eval
            if self.cache.job_not_cancelled(pair[0]["id"], pair[0].get("cancel_generation", 0))
        ]
        if not active_pairs:
            # Every job in this batch was cancelled/stopped while in flight.
            return True

        now = self.rt.clock()
        status = "pending_intake" if stage == "intake" else "pending_outbound"
        label = {"generation_timeout": "生成超时", "invalid_json": "JSON 格式错误"}.get(error_code, "输出截断")

        if len(active_pairs) == 1:
            j = active_pairs[0][0]
            grp = f"split:{secrets.token_hex(4)}"
            updated = self.cache.update_job_if_active(
                j["id"],
                j.get("cancel_generation", 0),
                status=status,
                next_attempt_at=now + 1.0,
                lease_owner="",
                lease_until=0,
                batch_group=grp,
                batch_limit=1,
                split_depth=int(j.get("split_depth", 0) or 0) + 1,
                truncation_count=int(j.get("truncation_count", 0) or 0) + (1 if error_code == "truncated" else 0),
                last_error_code=error_code,
                error=f"{label}，同批其余任务已取消，已拆为单件重试",
            )
            if updated and stage == "intake":
                self._adaptive_batch_cap = 1
                self._stable_intake_streak = 0
                self.notify_intake()
            elif updated:
                self.notify_outbound()
            return True

        mid = len(active_pairs) // 2
        left = active_pairs[:mid]
        right = active_pairs[mid:]
        left_group = f"split:{secrets.token_hex(4)}"
        right_group = f"split:{secrets.token_hex(4)}"
        any_updated = False
        for sub, grp in ((left, left_group), (right, right_group)):
            lim = len(sub)
            for pair in sub:
                j = pair[0]
                ok = self.cache.update_job_if_active(
                    j["id"],
                    j.get("cancel_generation", 0),
                    status=status,
                    next_attempt_at=now + 1.0,
                    lease_owner="",
                    lease_until=0,
                    batch_group=grp,
                    batch_limit=lim,
                    split_depth=int(j.get("split_depth", 0) or 0) + 1,
                    truncation_count=int(j.get("truncation_count", 0) or 0) + (1 if error_code == "truncated" else 0),
                    last_error_code=error_code,
                    error=f"{label}，已持久化拆分为 {lim} 条子批",
                )
                any_updated |= ok
        if any_updated and stage == "intake":
            self._adaptive_batch_cap = max(1, min(self._effective_intake_batch_size(v2), len(left)))
            self._stable_intake_streak = 0
            self.notify_intake()
        elif any_updated:
            self.notify_outbound()
        return True

    def _verify_delivery_credential(self, cand: dict, item: dict, rule: dict, v2: dict) -> str:
        """P0-1: Verify an authoritative outbound approval before allowing Outbox enqueue.

        Returns empty string if authorized to send, otherwise clear skip reason.
        """
        out_model = effective_outbound_model(rule, v2)
        lane = rule.get("lane", "fun")
        needs_ctx = bool(item.get("context_required"))
        if out_model == "manual":
            if not int(cand.get("manual_approved") or 0):
                return "尚未获得人工批准发送"
            return ""
        if out_model == "local":
            intake = self.cache.latest_assessment(item["id"], "intake")
            if not intake or intake.get("status") != "completed":
                return "缺少有效的初评结果"
            score = primary_score_for(intake, lane)
            threshold = outbound_threshold_for(intake.get("category", ""), lane, v2, rule)
            if not category_matches_lane(intake.get("category", ""), lane, context_required=needs_ctx):
                return "初评分类与规则不匹配"
            if score is None or score < threshold:
                return f"初评 {score} 分低于门槛 {threshold} 分"
            return ""
        # gpt / qwen outbound mode: require a completed outbound assessment (or exact same-model reuse)
        outbound = self.cache.latest_assessment(item["id"], "outbound", rule_id=rule["id"])
        if outbound and outbound.get("status") == "completed" and outbound.get("model") == out_model:
            if not outbound.get("recommend"):
                return "出库模型未推荐转发"
            score = outbound.get("score")
            threshold = outbound_threshold_for(outbound.get("category", ""), lane, v2, rule)
            if not category_matches_lane(outbound.get("category", ""), lane, context_required=needs_ctx):
                return "复评分类与规则不匹配"
            if type(score) is not int or score < threshold:
                return f"复评 {score} 分低于门槛 {threshold} 分"
            return ""
        # Allow explicit same-model reuse ONLY when intake was scored by the exact same model & prompt!
        intake = self.cache.latest_assessment(item["id"], "intake")
        if intake and intake.get("status") == "completed" and intake.get("model") == out_model and intake.get("prompt_version") == v2["prompt_version"]:
            score = primary_score_for(intake, lane)
            threshold = outbound_threshold_for(intake.get("category", ""), lane, v2, rule)
            if category_matches_lane(intake.get("category", ""), lane, context_required=needs_ctx) and score is not None and score >= threshold:
                return ""
        return f"缺少有效的 {out_model.upper()} 出库复评结果"

    def _handle_model_failure(self, job: dict, item: dict, model: str, v2: dict, error: str, *, deferred: bool = False, retry_at: float = 0.0, invalid: bool = False, error_code: str = ""):
        expected_gen = int(job.get("cancel_generation", 0) or 0)
        if not self.cache.job_not_cancelled(job["id"], expected_gen):
            return
        now = self.rt.clock()
        attempts = int(job["attempts"])
        max_attempts = int(v2.get("max_retries", 3))
        if error_code == "busy":
            # Busy model yields briefly without counting as a failure!
            self.cache.update_job_if_active(
                job["id"],
                expected_gen,
                next_attempt_at=max(now + 2.0, retry_at),
                lease_owner="",
                lease_until=0,
                last_error_code="busy",
                error=error[:180],
            )
            return
        if error_code in _OFFLINE_CODES:
            # Offline model pauses worker via backoff without consuming per-item attempts!
            until = self._record_qwen_offline(error) if model == "qwen" else max(now + 30.0, retry_at)
            self.cache.update_job_if_active(
                job["id"],
                expected_gen,
                next_attempt_at=until,
                lease_owner="",
                lease_until=0,
                last_error_code=error_code,
                error=error[:180],
            )
            return
        if deferred:
            q_status = (
                ("waiting_intake_quota" if job["stage"] == "intake" else "waiting_outbound_quota")
                if ("额度" in error or "限额" in error or error_code == "rate_limit")
                else job["status"]
            )
            self.cache.update_job_if_active(
                job["id"],
                expected_gen,
                status=q_status,
                next_attempt_at=max(now + 15, retry_at),
                lease_owner="",
                lease_until=0,
                last_error_code=error_code or "deferred",
                error=error[:180],
            )
            return
        attempts += 1
        # NEVER convert a model failure or invalid JSON into a zero score!
        self.cache.save_assessment(
            item["id"],
            item["gid"],
            {
                "stage": job["stage"] if job["stage"] in ("intake", "outbound", "compare") else "intake",
                "model": model,
                "prompt_version": v2.get("prompt_version", PROMPT_VERSION),
                "status": "invalid_output" if invalid else "failed",
                "score": None,
                "humor_score": None,
                "art_score": None,
                "quality_score": None,
                "error": error[:180],
                "reason": error[:100],
            },
            rule_id=job.get("rule_id", ""),
            config_version=int(v2.get("config_version", 1)),
            allow_excluded=bool(item.get("excluded")),
        )
        if attempts < max_attempts:
            delay = _retry_delay(attempts, v2.get("retry_backoff", [60, 300, 900]))
            next_tier = int(job.get("priority_tier", PRIORITY_LIVE))
            if next_tier == PRIORITY_LIVE:
                next_tier = PRIORITY_RETRY
            self.cache.update_job_if_active(
                job["id"],
                expected_gen,
                attempts=attempts,
                next_attempt_at=now + delay,
                lease_owner="",
                lease_until=0,
                priority_tier=next_tier,
                source_kind="retry" if next_tier == PRIORITY_RETRY else job.get("source_kind", "live"),
                last_error_code=error_code or ("invalid_json" if invalid else "error"),
                error=error[:180],
            )
        else:
            self.cache.update_job_if_active(
                job["id"],
                expected_gen,
                status="model_unavailable",
                attempts=attempts,
                lease_owner="",
                lease_until=0,
                last_error_code=error_code or ("invalid_json" if invalid else "error"),
                skip_reason=error[:120],
                error=error[:180],
            )

    def _route_after_intake(self, item: dict, assessment: dict, intake_id: str, cfg: dict, v2: dict, intake_cache_key: str, *, intake_job: dict | None = None):
        """Evaluate all enabled rules locally using ONE shared intake assessment."""
        now = self.rt.clock()
        gid = item["gid"]
        intake_job_id = intake_job["id"] if intake_job else self.cache.enqueue_job(item["id"], gid, "intake")
        expected_gen = int((intake_job or {}).get("cancel_generation", 0) or 0)
        if not intake_job_id or not self.cache.job_not_cancelled(intake_job_id, expected_gen):
            return
        if item.get("excluded"):
            self.cache.update_job_if_active(intake_job_id, expected_gen, status="excluded", lease_owner="", lease_until=0, skip_reason="人工排除")
            return
        if item.get("archived") or assessment.get("category") in REACTION_CATEGORIES:
            self.cache.archive_reaction_item(item["id"], reason="reaction")
            self.cache.update_job_if_active(
                intake_job_id, expected_gen, status="category_mismatch",
                lease_owner="", lease_until=0, skip_reason="表情包已归档（仅用于模型测试）",
            )
            return
        needs_ctx = _needs_context(item, assessment)
        if not self.cache.update_job_if_active(
            intake_job_id,
            expected_gen,
            status="intake_done",
            lease_owner="",
            lease_until=0,
            context_required=int(needs_ctx),
            priority_score=int(assessment.get("score") or 0),
        ):
            return
        # Historical backfill OR pre-cutover/pre-V2 items stay review_only!
        if item.get("historical"):
            self.cache.update_job_if_active(intake_job_id, expected_gen, status="review_only", skip_reason="历史补拉仅供审阅")
            return
        if float(item.get("at", 0)) < self._auto_boundary(v2, None):
            self.cache.update_job_if_active(intake_job_id, expected_gen, status="review_only", skip_reason="V2 启用前采集，仅供审阅")
            return

        rules = [r for r in cfg["rules"].values() if r["enabled"] and gid in r["sources"]]
        if not rules:
            if needs_ctx:
                self.cache.enqueue_job(
                    item["id"], gid, "context", status="pending_context", context_required=True,
                    config_version=v2["config_version"],
                )
            else:
                self.cache.update_job_if_active(intake_job_id, expected_gen, status="review_only", skip_reason="无启用规则")
            return

        repeats = self._repeat_counts(gid)
        matched_any = False
        best_skip = "category_mismatch"
        for rule in rules:
            if self._is_too_old_for_auto(item, v2, rule, now):
                best_skip = "review_only"
                reason = "规则或 V2 启用前采集，仅供审阅" if float(item.get("at", 0)) < self._auto_boundary(v2, rule) else "超过自动投递时限，仅供审阅"
                self.cache.upsert_candidate(
                    item["id"], gid, rule["id"], status="review_only",
                    intake_assessment_id=intake_id, skip_reason=reason,
                    priority_score=int(primary_score_for(assessment, rule["lane"]) or 0),
                )
                continue
            local_skip = _rule_local_filter(item, rule, repeat_counts=repeats)
            if local_skip:
                best_skip = local_skip
                self.cache.upsert_candidate(
                    item["id"], gid, rule["id"], status="category_mismatch",
                    intake_assessment_id=intake_id, skip_reason=f"本地过滤：{local_skip}",
                )
                continue
            lane = rule.get("lane", "fun")
            if needs_ctx and rule.get("context_enabled", True) and item["kind"] == "image" and lane != "art":
                matched_any = True
                self.cache.upsert_candidate(
                    item["id"], gid, rule["id"], status="pending_context",
                    intake_assessment_id=intake_id, context_status="pending",
                    context_reason=assessment.get("context_reason", "") or "需要关联讨论",
                    priority_score=int(assessment.get("humor_score") or 0),
                )
                self.cache.enqueue_job(
                    item["id"], gid, "context", rule_id=rule["id"], rule_rev=rule["rev"],
                    status="pending_context", context_required=True,
                    config_version=v2["config_version"],
                    priority_score=int(assessment.get("humor_score") or 0),
                )
                continue

            if not category_matches_lane(assessment["category"], lane, context_required=needs_ctx):
                best_skip = "category_mismatch"
                self.cache.upsert_candidate(
                    item["id"], gid, rule["id"], status="category_mismatch",
                    intake_assessment_id=intake_id,
                    skip_reason=f"分类不匹配：{assessment['category']}",
                )
                continue
            score = primary_score_for(assessment, lane)
            threshold = intake_threshold_for(assessment["category"], lane, v2, rule)
            if score is None or score < threshold:
                best_skip = "intake_below"
                self.cache.upsert_candidate(
                    item["id"], gid, rule["id"], status="intake_below",
                    intake_assessment_id=intake_id,
                    priority_score=int(score or 0),
                    skip_reason=f"初评 {score} 分低于门槛 {threshold} 分",
                )
                continue
            matched_any = True
            out_model = effective_outbound_model(rule, v2)
            out_status = "waiting_manual" if out_model == "manual" else "pending_outbound"
            self.cache.upsert_candidate(
                item["id"], gid, rule["id"], status=out_status,
                intake_assessment_id=intake_id, priority_score=int(score),
            )
            self.cache.enqueue_job(
                item["id"], gid, "outbound", rule_id=rule["id"], rule_rev=rule["rev"],
                model=out_model, status=out_status, config_version=v2["config_version"],
                priority_score=int(score),
            )
        if not matched_any:
            final_status = "review_only" if best_skip == "review_only" else (
                "intake_below" if best_skip == "intake_below" else "category_mismatch"
            )
            self.cache.update_job_if_active(intake_job_id, expected_gen, status=final_status, skip_reason=best_skip)
        else:
            # Wake outbound worker immediately when any candidate needs context or outbound review.
            self.notify_outbound()

    async def step_intake(self, *, seed: bool = True) -> bool:
        """Process one Stage-1 intake batch with priority tiers, fair group RR, and adaptive sizing."""
        with closing(self.rt.db.connect()) as c:
            cfg = config(c, self.rt.s)
        v2 = self._v2(cfg)
        if v2.get("paused") or v2.get("intake_paused"):
            return False
        self._detect_resumed_sources(cfg, v2)
        await asyncio.to_thread(self._consume_persisted_backfill, cfg, v2)
        if self._resume_backfill_gids:
            await asyncio.to_thread(self._seed_one_page, cfg, v2, limit=200)
        now = self.rt.clock()
        sources = self._active_intake_sources(cfg, v2)
        if not sources:
            self._intake_state = "paused" if cfg["sources"] else "idle"
            return False
        # P1-2: Isolate Qwen offline backoff to Qwen tasks ONLY; keep GPT sources and
        # manual GPT rescore jobs running without ever auto-switching Qwen jobs to GPT!
        qwen_offline = self._qwen_offline_until > now
        gpt_only_gids = (
            [gid for gid in sources if effective_intake_model(v2, gid) == "gpt"]
            if qwen_offline
            else None
        )
        if seed:
            await asyncio.to_thread(
                self.cache.seed_untracked_items,
                sources,
                model=v2["intake_model"],
                config_version=int(v2.get("intake_config_version", v2.get("config_version", 1))),
            )
        prefer_history = (
            not v2.get("history_paused")
            and self._live_batches_since_history >= 4
        )
        eff_limit = self._effective_intake_batch_size(v2)
        jobs = await asyncio.to_thread(
            self.cache.lease_jobs,
            "intake",
            INTAKE_ACTIVE_STATUSES,
            limit=eff_limit,
            lease_owner="intake",
            last_gid=self._intake_last_gid,
            prefer_history=prefer_history,
            exclude_history=bool(v2.get("history_paused")),
            allowed_gids=sources,
            gpt_only_gids=gpt_only_gids,
        )
        if not jobs:
            self._intake_state = "idle"
            self._live_batches_since_history = 0
            return False
        gid = jobs[0]["gid"]
        self._intake_last_gid = gid
        if int(jobs[0].get("priority_tier", PRIORITY_LIVE)) == PRIORITY_HISTORY:
            self._live_batches_since_history = 0
        elif int(jobs[0].get("priority_tier", PRIORITY_LIVE)) in (0, 1):
            self._live_batches_since_history += 1
        is_manual = str(jobs[0].get("rule_id", "")).startswith("manual:")
        src = cfg["sources"].get(gid)
        if not src or not src["enabled"] or not src["models"]:
            for j in jobs:
                self.cache.update_job(j["id"], status="revoked", lease_owner="", lease_until=0, skip_reason="来源授权已撤销")
            return True
        # P1-4: Manual rescore honors the exact model stored on the job!
        model = jobs[0]["model"] if (is_manual and jobs[0]["model"] in ("qwen", "gpt")) else effective_intake_model(v2, gid)
        if model == "paused":
            for j in jobs:
                self.cache.update_job(j["id"], lease_owner="", lease_until=0)
            return False
        if model == "qwen" and self._qwen_offline_until > now:
            for j in jobs:
                self.cache.update_job(j["id"], next_attempt_at=self._qwen_offline_until, lease_owner="", lease_until=0)
            return False
        # P1-1: Auto-probe Qwen vision capability if due!
        if self._maybe_probe_vision(model, src):
            await self.rt._probe()
        rev = src["rev"]
        ocr = self._ocr_policy(cfg, gid)
        preview_limit = int(v2.get("intake_preview_limit", 5))
        has_img_consent = bool(src.get("images"))
        vision = has_img_consent and (model == "gpt" or self.rt.ai.vision_ready)

        items_to_eval = []
        cache_keys = {}
        seen_item_ids = set()
        now = self.rt.clock()
        for j in jobs:
            if j["item_id"] in seen_item_ids:
                self.cache.update_job(j["id"], status="duplicate", lease_owner="", lease_until=0, skip_reason="同批去重")
                continue
            seen_item_ids.add(j["item_id"])
            item = self.cache.get(j["item_id"])
            if not item:
                self.cache.update_job(j["id"], status="expired", lease_owner="", lease_until=0)
                continue
            if item.get("excluded"):
                self.cache.update_job(j["id"], status="excluded", lease_owner="", lease_until=0, skip_reason="人工排除")
                continue
            if not eligible(item):
                self.cache.update_job(j["id"], status="category_mismatch", lease_owner="", lease_until=0, skip_reason="素材不完整")
                continue
            # P0-1 vs P1-1: distinguish unauthorized images (`revoked`) vs temporary vision wait (`waiting_vision`)!
            if _has_image(item):
                if not has_img_consent:
                    self.cache.update_job(j["id"], status="revoked", lease_owner="", lease_until=0, skip_reason="来源未授权图片外发")
                    continue
                if not vision:
                    next_try = max(now + 30, getattr(self.rt, "next_probe", 0))
                    self.cache.update_job(j["id"], status="waiting_vision", next_attempt_at=next_try, lease_owner="", lease_until=0, skip_reason="等待 Qwen 视觉探测恢复")
                    continue
            with closing(self.rt.db.connect()) as c:
                if not available(c, self.rt.s, gid, item["uid"]):
                    self.cache.update_job(j["id"], status="revoked", lease_owner="", lease_until=0, skip_reason="发言人被屏蔽")
                    continue
            pref_ver = int(v2.get("preference_version", 0)) if v2.get("use_preferences", True) else 0
            ckey = build_cache_key(
                content_fp=item.get("fingerprint", ""),
                model=model,
                stage="intake",
                prompt_version=v2["prompt_version"],
                rule_standard_ver=standard_version("intake", ""),
                preview_limit=preview_limit,
                image_ocr=ocr,
                context_fp=context_fingerprint(item.get("context")),
                preference_version=pref_ver,
                auth_scope=self._auth_scope(gid),
            )
            cached = None if is_manual else self.cache.lookup_assessment_cache(ckey, gid=gid)
            if cached:
                self.quota.record_cache_hit(model=model, stage="intake", gid=gid)
                self._route_after_intake(item, cached, cached["id"], cfg, v2, ckey)
                self._last_progress_at = self.rt.clock()
                continue
            cache_keys[item["id"]] = ckey
            items_to_eval.append((j, item))

        if not items_to_eval:
            return True

        if model == "gpt":
            async with self.quota.gpt_semaphore:
                decision = self.quota.reserve(model="gpt", stage="intake", gid=gid, v2=v2)
                if not decision.allowed:
                    for j, _ in items_to_eval:
                        self.cache.update_job(
                            j["id"], status="waiting_intake_quota", next_attempt_at=decision.recover_at,
                            lease_owner="", lease_until=0, skip_reason=decision.reason,
                        )
                    return True
                return await self._exec_intake_batch(gid, rev, model, ocr, vision, preview_limit, v2, cfg, items_to_eval, cache_keys)

        # Shared physical Qwen concurrency gate (Part D 6.3): yield briefly if outbound Qwen is waiting.
        if self._outbound_waiting_qwen > 0:
            await asyncio.sleep(0)
        async with self.qwen_semaphore:
            self.quota.reserve(model=model, stage="intake", gid=gid, v2=v2)
            return await self._exec_intake_batch(gid, rev, model, ocr, vision, preview_limit, v2, cfg, items_to_eval, cache_keys)

    async def _exec_intake_batch(self, gid, rev, model, ocr, vision, preview_limit, v2, cfg, items_to_eval, cache_keys):
        rows = [item for _, item in items_to_eval]
        batch_has_images = any(_has_image(r) for r in rows)
        reserved_at = self.rt.clock()
        pref_text = self.prefs.retrieve_examples(gid=gid) if v2.get("use_preferences", True) else ""
        expected_intake_ver = int(v2.get("intake_config_version", v2.get("config_version", 1)))
        req_timeout = int(v2.get("qwen_timeout", 90) if model == "qwen" else v2.get("gpt_timeout", 90))
        self._intake_state = "working"
        self._intake_active_items = len(rows)
        self._intake_active_images = min(preview_limit, sum(len(n.get("images", [])) for r in rows for n in r.get("nodes", [])))
        self._intake_started_at = reserved_at

        def auth_ok():
            return self._check_source_auth(gid, rev, model=model, require_images=batch_has_images)

        def intake_ver_ok():
            with closing(self.rt.db.connect()) as c:
                current = config(c, self.rt.s)
            cur_v2 = self._v2(current)
            return (
                not cur_v2.get("paused")
                and int(cur_v2.get("intake_config_version", cur_v2.get("config_version", 1))) == expected_intake_ver
            )

        # P1-1: Pausing outbound review (or even stage-local intake_paused after a batch
        # started) MUST NOT revoke or kill an in-flight intake batch! Global pause or an
        # intake config version change discards stale output and keeps the job resumable
        # as pending_intake (NEVER permanently revoked). Only consent revocation revokes.
        def allowed():
            return intake_ver_ok() and auth_ok()

        try:
            try:
                results, rejected, meta = await self.rt.ai.evaluate_intake(
                    model,
                    rows,
                    allowed,
                    vision=vision,
                    image_ocr=ocr,
                    preview_limit=preview_limit,
                    preferences=pref_text,
                    reasoning_effort=v2.get("gpt_reasoning_effort", "medium"),
                    timeout=req_timeout,
                    prompt_version=v2["prompt_version"],
                )
            except RelayAIError as exc:
                msg = str(exc)
                err_code = _classify_error(exc)
                invalid = err_code == "invalid_json" or "格式无效" in msg
                self.quota.complete(
                    model=model, stage="intake", gid=gid, failed=(not exc.deferred and err_code != "busy"),
                    error=msg, reserved_at=reserved_at,
                )
                if err_code in _OFFLINE_CODES and model == "qwen":
                    until = self._record_qwen_offline(msg)
                    for j, _ in items_to_eval:
                        self.cache.update_job_if_active(
                            j["id"], j.get("cancel_generation", 0),
                            next_attempt_at=until, lease_owner="", lease_until=0,
                            last_error_code=err_code, error=msg[:180],
                        )
                    return True
                if err_code in _SPLITTABLE_CODES and self._split_truncated_batch(items_to_eval, stage="intake", v2=v2, error_code=err_code):
                    return True
                if err_code == "generation_timeout":
                    self._timeout_intake_streak += 1
                    self._stable_intake_streak = 0
                for j, item in items_to_eval:
                    if err_code == "truncated":
                        self.cache.update_job_if_active(
                            j["id"], j.get("cancel_generation", 0),
                            truncation_count=int(j.get("truncation_count", 0) or 0) + 1,
                        )
                        msg_eff = "单件输出仍被截断" if len(items_to_eval) == 1 else msg
                    else:
                        msg_eff = msg
                    self._handle_model_failure(
                        j, item, model, v2, msg_eff,
                        deferred=exc.deferred, retry_at=exc.retry_at, invalid=invalid, error_code=err_code,
                    )
                return True
        finally:
            self._intake_active_items = 0
            self._intake_active_images = 0
            self._intake_started_at = 0.0
            if self._intake_state == "working":
                self._intake_state = "idle"

        self.quota.complete(
            model=model, stage="intake", gid=gid,
            ms=meta.get("ms", 0.0),
            input_tokens=meta.get("input_tokens"),
            output_tokens=meta.get("output_tokens"),
            reserved_at=reserved_at,
        )
        if model == "qwen":
            self._record_qwen_success(v2)
        else:
            self._last_progress_at = self.rt.clock()
        if not auth_ok():
            for j, _ in items_to_eval:
                self.cache.update_job_if_active(
                    j["id"], j.get("cancel_generation", 0),
                    status="revoked", lease_owner="", lease_until=0, skip_reason="授权已撤销，结果作废",
                )
            return True
        if not intake_ver_ok():
            # Global pause or config change requeues for resume/re-eval, NEVER revokes!
            for j, _ in items_to_eval:
                self.cache.update_job_if_active(
                    j["id"], j.get("cancel_generation", 0),
                    status="pending_intake", lease_owner="", lease_until=0, skip_reason="入库配置已变更或全局暂停，等待恢复",
                )
            return True
        with closing(self.rt.db.connect()) as c:
            fresh_cfg = config(c, self.rt.s)
        for j, item in items_to_eval:
            iid = item["id"]
            expected_gen = int(j.get("cancel_generation", 0) or 0)
            # P0-2: Guard against in-flight cancellation!
            if not self.cache.job_not_cancelled(j["id"], expected_gen):
                continue
            # Re-verify item exclusion & sender blacklist before committing!
            fresh_item = self.cache.get(iid)
            if not fresh_item or fresh_item.get("excluded"):
                self.cache.update_job_if_active(j["id"], expected_gen, status="excluded" if fresh_item else "expired", lease_owner="", lease_until=0, skip_reason="提交前复检已排除")
                continue
            with closing(self.rt.db.connect()) as c:
                if not available(c, self.rt.s, gid, fresh_item["uid"]):
                    self.cache.update_job_if_active(j["id"], expected_gen, status="revoked", lease_owner="", lease_until=0, skip_reason="提交前复检发言人被屏蔽")
                    continue
            if iid in results:
                res = results[iid]
                ckey = cache_keys[iid]
                ctx_fp = context_fingerprint(item.get("context"))
                aid = self.cache.save_assessment(
                    iid, gid, res, allowed=allowed, cache_key=ckey,
                    rule_id=j.get("rule_id", ""),
                    config_version=expected_intake_ver, context_fp=ctx_fp,
                    views=res.get("views", 0),
                    input_tokens=meta.get("input_tokens"),
                    output_tokens=meta.get("output_tokens"),
                    ms=meta.get("ms"),
                )
                if aid:
                    if str(j.get("rule_id", "")).startswith("manual:"):
                        self.cache.update_job_if_active(j["id"], expected_gen, status="intake_done", lease_owner="", lease_until=0, skip_reason="人工重评完成（不自动发送）")
                    else:
                        self._route_after_intake(item, {**res, "context_fp": ctx_fp}, aid, fresh_cfg, v2, ckey, intake_job=j)
                else:
                    self.cache.update_job_if_active(j["id"], expected_gen, status="revoked", lease_owner="", lease_until=0, skip_reason="授权或素材变化")
            elif iid in rejected:
                self.cache.update_job_if_active(
                    j["id"], expected_gen, status="category_mismatch", lease_owner="", lease_until=0,
                    skip_reason=f"本地安全检查未通过：{rejected[iid]}",
                )
            else:
                self.cache.update_job_if_active(j["id"], expected_gen, lease_owner="", lease_until=0)
        return True

    def _is_job_valid(self, job: dict, gid: str, rev: int | None = None, *, rule_id: str = "", rule_rev: int = 0, model: str = "", require_images: bool = False) -> bool:
        """Unified validity check across intake, context, outbound & delivery (P0-1)."""
        if not self.cache.job_not_cancelled(job["id"], job.get("cancel_generation", 0)):
            return False
        if not self._check_source_auth(gid, rev, model=model, require_images=require_images):
            return False
        if rule_id and not str(rule_id).startswith("manual:"):
            with closing(self.rt.db.connect()) as c:
                cur_rule = config(c, self.rt.s)["rules"].get(rule_id)
            if not cur_rule or not cur_rule["enabled"] or (rule_rev and cur_rule["rev"] != rule_rev):
                return False
            with self.cache._db() as conn:
                cand = conn.execute(
                    "SELECT status FROM relay_candidates WHERE owner=? AND item_id=? AND rule_id=?",
                    (self.cache.owner, job["item_id"], rule_id),
                ).fetchone()
                stopped = conn.execute(
                    "SELECT 1 FROM relay_evaluation_jobs WHERE owner=? AND item_id=? "
                    "AND ((stage='intake' AND rule_id='') OR (stage IN ('context','outbound','delivery') AND rule_id=?)) "
                    "AND status IN ('cancelled','excluded','revoked') LIMIT 1",
                    (self.cache.owner, job["item_id"], rule_id),
                ).fetchone()
            if (cand and cand["status"] in ("cancelled", "revoked", "excluded")) or stopped:
                return False
        return True

    async def step_context(self) -> bool:
        """Stage-1.5: enrich context-required screenshots with unified cancel guard (P0-1)."""
        jobs = await asyncio.to_thread(
            self.cache.lease_jobs, "context", ("pending_context",), limit=1, lease_owner="context"
        )
        if not jobs:
            return False
        job = jobs[0]
        gid = job["gid"]
        with closing(self.rt.db.connect()) as c:
            cfg = config(c, self.rt.s)
            is_active = active(c, self.rt.s, cfg, gid)
        v2 = self._v2(cfg)
        rule = cfg["rules"].get(job["rule_id"])
        item = self.cache.get(job["item_id"])
        if not item or item.get("excluded"):
            self.cache.update_job(job["id"], status="excluded" if item else "expired", lease_owner="", lease_until=0)
            return True
        if not rule or not rule["enabled"] or not is_active:
            self.cache.update_job(job["id"], status="revoked", lease_owner="", lease_until=0, skip_reason="规则或授权已变更")
            return True
        src_rev = cfg["sources"][gid]["rev"]
        rule_id = rule["id"]
        rule_rev = int(rule.get("rev", 0) or 0)

        def guard():
            return self._is_job_valid(job, gid, src_rev, rule_id=rule_id, rule_rev=rule_rev)

        if not guard():
            self.cache.update_job(job["id"], lease_owner="", lease_until=0)
            return True

        ctx = await related(self.rt.capture, item, guard, rule=rule)
        # Re-verify cancellation, consent, and rule_rev immediately AFTER async related() returns!
        if not guard():
            if self.cache.job_not_cancelled(job["id"], job.get("cancel_generation", 0)):
                self.cache.update_job(job["id"], status="revoked", lease_owner="", lease_until=0, skip_reason="授权或规则已变更")
            return True
        attached = await asyncio.to_thread(self.cache.attach_context, item, ctx) if ctx else False
        # Re-verify once more before creating downstream outbound candidate/job!
        if not guard():
            return True
        if not attached:
            reason = "未找到可核验的同群关联讨论，跳过自动转发"
            self.cache.update_job(job["id"], status="missing_context", lease_owner="", lease_until=0, skip_reason=reason)
            self.cache.upsert_candidate(
                item["id"], gid, rule_id, status="missing_context",
                context_status="missing", context_reason=reason, skip_reason=reason,
            )
            return True
        self.cache.update_job(job["id"], status="intake_done", lease_owner="", lease_until=0, skip_reason="")
        out_model = effective_outbound_model(rule, v2)
        out_status = "waiting_manual" if out_model == "manual" else "pending_outbound"
        self.cache.upsert_candidate(
            item["id"], gid, rule_id, status=out_status,
            context_status="attached", context_reason="已附加匿名关联讨论",
        )
        self.cache.enqueue_job(
            item["id"], gid, "outbound", rule_id=rule_id, rule_rev=rule_rev,
            model=out_model, status=out_status, config_version=v2["config_version"],
            priority_score=int(job.get("priority_score", 0)),
        )
        return True

    async def step_outbound(self) -> bool:
        """Stage-2: independent outbound evaluation with strict image consent, quota, priority & caching."""
        with closing(self.rt.db.connect()) as c:
            cfg = config(c, self.rt.s)
        v2 = self._v2(cfg)
        if v2.get("paused") or v2.get("outbound_paused"):
            return False
        sources = self._active_outbound_sources(cfg)
        if not sources:
            self._outbound_state = "idle"
            return False
        jobs = await asyncio.to_thread(
            self.cache.lease_jobs,
            "outbound",
            OUTBOUND_ACTIVE_STATUSES,
            limit=v2["outbound_batch_size"],
            lease_owner="outbound",
            last_gid=self._outbound_last_gid,
            exclude_history=bool(v2.get("history_paused")),
            allowed_gids=sources,
        )
        if not jobs:
            self._outbound_state = "idle"
            return False
        gid, rule_id = jobs[0]["gid"], jobs[0]["rule_id"]
        self._outbound_last_gid = gid
        is_manual_job = str(rule_id).startswith("manual:")
        same = jobs
        rule = (
            {
                "id": rule_id,
                "rev": 0,
                "lane": "fun",
                "standard": "",
                "enabled": True,
                "image_ocr": True,
                "preferences_enabled": True,
                "outbound_model": jobs[0]["model"] or "gpt",
                "threshold": 75,
                "targets": [],
                "sources": [gid],
            }
            if is_manual_job
            else cfg["rules"].get(rule_id)
        )
        src = cfg["sources"].get(gid)
        if not rule or not rule["enabled"] or not src or not src["enabled"] or not src["models"]:
            for j in same:
                self.cache.update_job(j["id"], status="revoked", lease_owner="", lease_until=0, skip_reason="规则或授权已变更")
            return True
        if not is_manual_job and any(j.get("rule_rev") and j["rule_rev"] != rule["rev"] for j in same):
            for j in same:
                if j.get("rule_rev") and j["rule_rev"] != rule["rev"]:
                    self.cache.update_job(j["id"], status="revoked", lease_owner="", lease_until=0, skip_reason="规则版本已变更")
            same = [j for j in same if not (j.get("rule_rev") and j["rule_rev"] != rule["rev"])]
            if not same:
                return True

        out_model = (jobs[0]["model"] if (is_manual_job and jobs[0]["model"] in ("qwen", "gpt")) else effective_outbound_model(rule, v2))
        if out_model == "manual":
            for j in same:
                self.cache.update_job(j["id"], status="waiting_manual", lease_owner="", lease_until=0)
                self.cache.upsert_candidate(j["item_id"], gid, rule_id, status="waiting_manual")
            return True

        if self._maybe_probe_vision(out_model, src):
            await self.rt._probe()

        now = self.rt.clock()
        lane = rule.get("lane", "fun")
        standard = rule.get("standard", "")
        ocr = rule.get("image_ocr", True) is not False
        preview_limit = int(v2.get("outbound_preview_limit", 5))
        has_img_consent = bool(src.get("images"))
        vision = has_img_consent and (out_model == "gpt" or self.rt.ai.vision_ready)
        pref_ver = int(v2.get("preference_version", 0)) if (v2.get("use_preferences", True) and rule.get("preferences_enabled", True)) else 0
        rev = src["rev"]

        items_to_eval = []
        cache_keys = {}
        seen_ids = set()
        for j in same:
            if j["item_id"] in seen_ids:
                self.cache.update_job(j["id"], status="duplicate", lease_owner="", lease_until=0, skip_reason="同批去重")
                continue
            seen_ids.add(j["item_id"])
            item = self.cache.get(j["item_id"])
            if not item:
                self.cache.update_job(j["id"], status="expired", lease_owner="", lease_until=0)
                continue
            if item.get("excluded"):
                self.cache.update_job(j["id"], status="excluded", lease_owner="", lease_until=0, skip_reason="人工排除")
                if not is_manual_job:
                    self.cache.upsert_candidate(item["id"], gid, rule_id, status="excluded", skip_reason="人工排除")
                continue
            with closing(self.rt.db.connect()) as c:
                if not available(c, self.rt.s, gid, item["uid"]):
                    self.cache.update_job(j["id"], status="revoked", lease_owner="", lease_until=0, skip_reason="发言人被屏蔽")
                    continue
            # P0-1: NEVER send images to GPT OR Qwen without explicit source image consent!
            if _has_image(item) and out_model != "local":
                if not has_img_consent:
                    self.cache.update_job(j["id"], status="revoked", lease_owner="", lease_until=0, skip_reason="来源未授权图片外发")
                    if not is_manual_job:
                        self.cache.upsert_candidate(item["id"], gid, rule_id, status="revoked", skip_reason="来源未授权图片外发")
                    continue
                if not vision:
                    next_try = max(now + 30, getattr(self.rt, "next_probe", 0))
                    self.cache.update_job(j["id"], status="waiting_vision", next_attempt_at=next_try, lease_owner="", lease_until=0, skip_reason="等待 Qwen 视觉探测恢复")
                    continue
            if not is_manual_job and (item.get("historical") or self._is_too_old_for_auto(item, v2, rule, now)):
                reason = (
                    "历史补拉仅供审阅" if item.get("historical")
                    else ("规则或 V2 启用前采集，仅供审阅" if float(item.get("at", 0)) < self._auto_boundary(v2, rule) else "超过自动投递时限，仅供审阅")
                )
                self.cache.update_job(j["id"], status="review_only", lease_owner="", lease_until=0, skip_reason=reason)
                self.cache.upsert_candidate(item["id"], gid, rule_id, status="review_only", skip_reason=reason)
                continue
            intake = self.cache.latest_assessment(item["id"], "intake")
            ctx_fp = context_fingerprint(item.get("context"))
            ckey = build_cache_key(
                content_fp=item.get("fingerprint", ""),
                model=out_model,
                stage="outbound",
                prompt_version=v2["prompt_version"],
                rule_standard_ver=standard_version(lane, standard),
                preview_limit=preview_limit,
                image_ocr=ocr,
                context_fp=ctx_fp,
                preference_version=pref_ver,
                auth_scope=self._auth_scope(gid),
            )
            if not is_manual_job and (
                out_model == "local"
                or (
                    intake
                    and can_reuse_intake_as_outbound(
                        intake,
                        outbound_model=out_model,
                        prompt_version=v2["prompt_version"],
                        input_cache_key=ckey,
                        intake_cache_key=intake.get("cache_key", ""),
                        context_fp=ctx_fp,
                    )
                )
            ):
                self._apply_local_outbound(j, item, intake, rule, v2, reuse_reason="本地规则判定" if out_model == "local" else "同模型同输入复用初评")
                continue
            cached = None if is_manual_job else self.cache.lookup_assessment_cache(ckey, gid=gid)
            if cached:
                self.quota.record_cache_hit(model=out_model, stage="outbound", gid=gid)
                self._apply_outbound_verdict(j, item, cached, cached["id"], rule, v2)
                continue
            cache_keys[item["id"]] = ckey
            items_to_eval.append((j, item, intake))

        if not items_to_eval:
            return True

        if out_model == "gpt":
            async with self.quota.gpt_semaphore:
                decision = self.quota.reserve(model="gpt", stage="outbound", gid=gid, v2=v2)
                if not decision.allowed:
                    for j, item, _ in items_to_eval:
                        self.cache.update_job(
                            j["id"], status="waiting_outbound_quota", next_attempt_at=decision.recover_at,
                            lease_owner="", lease_until=0, skip_reason=decision.reason,
                        )
                        if not is_manual_job:
                            self.cache.upsert_candidate(
                                item["id"], gid, rule_id, status="waiting_outbound_quota",
                                skip_reason="GPT 复评额度达到上限，等待恢复",
                                next_attempt_at=decision.recover_at,
                            )
                    return True
                return await self._exec_outbound_batch(gid, rev, out_model, rule, ocr, vision, preview_limit, v2, items_to_eval, cache_keys)

        if out_model == "qwen":
            self._outbound_waiting_qwen += 1
            try:
                async with self.qwen_semaphore:
                    self.quota.reserve(model=out_model, stage="outbound", gid=gid, v2=v2)
                    return await self._exec_outbound_batch(gid, rev, out_model, rule, ocr, vision, preview_limit, v2, items_to_eval, cache_keys)
            finally:
                self._outbound_waiting_qwen = max(0, self._outbound_waiting_qwen - 1)
        self.quota.reserve(model=out_model, stage="outbound", gid=gid, v2=v2)
        return await self._exec_outbound_batch(gid, rev, out_model, rule, ocr, vision, preview_limit, v2, items_to_eval, cache_keys)

    async def _exec_outbound_batch(self, gid, rev, model, rule, ocr, vision, preview_limit, v2, items_to_eval, cache_keys):
        rows = [item for _, item, _ in items_to_eval]
        batch_has_images = any(_has_image(r) for r in rows)
        reserved_at = self.rt.clock()
        lane = rule.get("lane", "fun")
        standard = rule.get("standard", "")
        pref_text = (
            self.prefs.retrieve_examples(gid=gid)
            if (v2.get("use_preferences", True) and rule.get("preferences_enabled", True))
            else ""
        )
        hints = None
        if not v2.get("independent_review", True):
            hints = {
                item["id"]: {
                    "category": intake["category"],
                    "humor_score": intake["humor_score"],
                    "art_score": intake["art_score"],
                    "reason": intake["reason"],
                }
                for _, item, intake in items_to_eval
                if intake and intake.get("status") == "completed"
            }
        expected_outbound_ver = int(v2.get("outbound_config_version", v2.get("config_version", 1)))
        rule_id = rule["id"]
        expected_rule_rev = int(rule.get("rev", 0) or 0)
        is_manual_job = str(rule_id).startswith("manual:")
        req_timeout = int(v2.get("qwen_timeout", 90) if model == "qwen" else v2.get("gpt_timeout", 90))
        self._outbound_state = "working"

        def auth_ok():
            with closing(self.rt.db.connect()) as c:
                current = config(c, self.rt.s)
            cur_rule = current["rules"].get(rule_id)
            rule_ok = is_manual_job or bool(
                cur_rule and cur_rule["enabled"] and (not expected_rule_rev or cur_rule["rev"] == expected_rule_rev)
            )
            return rule_ok and self._check_source_auth(gid, rev, model=model, require_images=batch_has_images)

        def outbound_ver_ok():
            with closing(self.rt.db.connect()) as c:
                current = config(c, self.rt.s)
            cur_v2 = self._v2(current)
            return (
                not cur_v2.get("paused")
                and int(cur_v2.get("outbound_config_version", cur_v2.get("config_version", 1))) == expected_outbound_ver
            )

        # P1-1: Pausing intake (or stage-local outbound_paused after a batch started)
        # MUST NOT revoke or kill this batch! Global pause or an outbound config version
        # change discards stale output and keeps the job resumable as pending_outbound.
        def allowed():
            return outbound_ver_ok() and auth_ok()

        try:
            try:
                results, rejected, meta = await self.rt.ai.evaluate_outbound(
                    model,
                    rows,
                    allowed,
                    lane=lane,
                    standard=standard,
                    vision=vision,
                    image_ocr=ocr,
                    preview_limit=preview_limit,
                    preferences=pref_text,
                    reasoning_effort=v2.get("gpt_reasoning_effort", "medium"),
                    timeout=req_timeout,
                    prompt_version=v2["prompt_version"],
                    intake_hints=hints,
                )
            except RelayAIError as exc:
                msg = str(exc)
                err_code = _classify_error(exc)
                invalid = err_code == "invalid_json" or "格式无效" in msg
                self._outbound_last_error = msg[:120]
                self.quota.complete(
                    model=model, stage="outbound", gid=gid, failed=(not exc.deferred and err_code != "busy"),
                    error=msg, reserved_at=reserved_at,
                )
                if err_code in _OFFLINE_CODES and model == "qwen":
                    until = self._record_qwen_offline(msg)
                    for j, _, _ in items_to_eval:
                        self.cache.update_job_if_active(
                            j["id"], j.get("cancel_generation", 0),
                            next_attempt_at=until, lease_owner="", lease_until=0,
                            last_error_code=err_code, error=msg[:180],
                        )
                    return True
                if err_code in _SPLITTABLE_CODES and self._split_truncated_batch(items_to_eval, stage="outbound", v2=v2, error_code=err_code):
                    return True
                if v2.get("auto_fallback") and not invalid and not exc.deferred:
                    alt = "qwen" if model == "gpt" else "gpt"
                    for j, _item, _ in items_to_eval:
                        self.cache.update_job_if_active(
                            j["id"], j.get("cancel_generation", 0),
                            model=alt, lease_owner="", lease_until=0, last_error_code=err_code, error=f"降级自 {model}: {msg}",
                        )
                    return True
                for j, item, _ in items_to_eval:
                    if err_code == "truncated":
                        self.cache.update_job_if_active(
                            j["id"], j.get("cancel_generation", 0),
                            truncation_count=int(j.get("truncation_count", 0) or 0) + 1,
                        )
                        msg_eff = "单件输出仍被截断" if len(items_to_eval) == 1 else msg
                    else:
                        msg_eff = msg
                    self._handle_model_failure(
                        j, item, model, v2, msg_eff,
                        deferred=exc.deferred, retry_at=exc.retry_at, invalid=invalid, error_code=err_code,
                    )
                return True
        finally:
            if self._outbound_state == "working":
                self._outbound_state = "idle"

        self._outbound_last_error = ""
        self.quota.complete(
            model=model, stage="outbound", gid=gid,
            ms=meta.get("ms", 0.0),
            input_tokens=meta.get("input_tokens"),
            output_tokens=meta.get("output_tokens"),
            reserved_at=reserved_at,
        )
        if not auth_ok():
            for j, _, _ in items_to_eval:
                self.cache.update_job_if_active(
                    j["id"], j.get("cancel_generation", 0),
                    status="revoked", lease_owner="", lease_until=0, skip_reason="规则或授权已变更，结果作废",
                )
            return True
        if not outbound_ver_ok():
            for j, _, _ in items_to_eval:
                self.cache.update_job_if_active(
                    j["id"], j.get("cancel_generation", 0),
                    status="pending_outbound", lease_owner="", lease_until=0, skip_reason="出库配置已变更或全局暂停，等待恢复",
                )
            return True

        for j, item, _ in items_to_eval:
            iid = item["id"]
            expected_gen = int(j.get("cancel_generation", 0) or 0)
            # P0-2: Guard against in-flight cancellation!
            if not self.cache.job_not_cancelled(j["id"], expected_gen):
                continue
            fresh_item = self.cache.get(iid)
            if not fresh_item or fresh_item.get("excluded"):
                self.cache.update_job_if_active(j["id"], expected_gen, status="excluded" if fresh_item else "expired", lease_owner="", lease_until=0, skip_reason="提交前复检已排除")
                continue
            with closing(self.rt.db.connect()) as c:
                if not available(c, self.rt.s, gid, fresh_item["uid"]):
                    self.cache.update_job_if_active(j["id"], expected_gen, status="revoked", lease_owner="", lease_until=0, skip_reason="提交前复检发言人被屏蔽")
                    continue
            if iid in results:
                res = results[iid]
                aid = self.cache.save_assessment(
                    iid, gid, res, allowed=allowed, cache_key=cache_keys[iid],
                    rule_id=rule_id, config_version=expected_outbound_ver,
                    context_fp=context_fingerprint(item.get("context")),
                    views=res.get("views", 0),
                    input_tokens=meta.get("input_tokens"),
                    output_tokens=meta.get("output_tokens"),
                    ms=meta.get("ms"),
                )
                if aid:
                    if is_manual_job:
                        self.cache.update_job_if_active(j["id"], expected_gen, status="outbound_done", lease_owner="", lease_until=0, skip_reason="人工复评完成（不自动发送）")
                    else:
                        self._apply_outbound_verdict(j, item, res, aid, rule, v2)
                else:
                    self.cache.update_job_if_active(j["id"], expected_gen, status="revoked", lease_owner="", lease_until=0, skip_reason="授权或素材变化")
            elif iid in rejected:
                self.cache.update_job_if_active(
                    j["id"], expected_gen, status="category_mismatch", lease_owner="", lease_until=0,
                    skip_reason=f"本地安全检查未通过：{rejected[iid]}",
                )
            else:
                self.cache.update_job_if_active(j["id"], expected_gen, lease_owner="", lease_until=0)
        return True

    def _apply_local_outbound(self, job: dict, item: dict, intake: dict | None, rule: dict, v2: dict, *, reuse_reason: str):
        if not intake or intake.get("status") != "completed":
            self.cache.update_job(job["id"], status="model_unavailable", lease_owner="", lease_until=0, skip_reason="缺少初评结果")
            return
        lane = rule.get("lane", "fun")
        score = primary_score_for(intake, lane)
        threshold = outbound_threshold_for(intake.get("category", ""), lane, v2, rule)
        cat_ok = category_matches_lane(intake.get("category", ""), lane, context_required=bool(item.get("context_required")))
        recommend = bool(cat_ok and score is not None and score >= threshold)
        verdict = {
            "category": intake.get("category", "无法分类"),
            "score": int(score or 0),
            "recommend": recommend,
            "reason": f"{reuse_reason}：{intake.get('reason', '')}"[:100],
            "confidence": intake.get("confidence", 0.5),
        }
        self._apply_outbound_verdict(job, item, verdict, intake.get("id", ""), rule, v2)

    def _apply_outbound_verdict(self, job: dict, item: dict, verdict: dict, out_id: str, rule: dict, v2: dict):
        gid, rule_id = item["gid"], rule["id"]
        if item.get("archived") or verdict.get("category") in REACTION_CATEGORIES:
            self.cache.archive_reaction_item(item["id"], reason="reaction")
            self.cache.update_job_if_active(
                job["id"], job.get("cancel_generation", 0),
                status="category_mismatch", lease_owner="", lease_until=0,
                skip_reason="表情包已归档（仅用于模型测试）",
            )
            return
        lane = rule.get("lane", "fun")
        needs_ctx = bool(item.get("context_required"))
        score = verdict.get("score")
        threshold = outbound_threshold_for(verdict.get("category", ""), lane, v2, rule)
        if not category_matches_lane(verdict.get("category", ""), lane, context_required=needs_ctx):
            reason = f"复评分类不匹配：{verdict.get('category', '')}"
            self.cache.update_job(job["id"], status="category_mismatch", lease_owner="", lease_until=0, skip_reason=reason)
            self.cache.upsert_candidate(item["id"], gid, rule_id, status="category_mismatch", outbound_assessment_id=out_id, skip_reason=reason)
            return
        if not verdict.get("recommend") or score is None or score < threshold:
            reason = verdict.get("reason") or f"复评 {score} 分低于门槛 {threshold} 分"
            self.cache.update_job(job["id"], status="outbound_below", lease_owner="", lease_until=0, skip_reason=reason[:120], priority_score=int(score or 0))
            self.cache.upsert_candidate(item["id"], gid, rule_id, status="outbound_below", outbound_assessment_id=out_id, priority_score=int(score or 0), skip_reason=reason[:120])
            return
        if needs_ctx and not item.get("context"):
            reason = "缺少可核验的关联讨论"
            self.cache.update_job(job["id"], status="missing_context", lease_owner="", lease_until=0, skip_reason=reason)
            self.cache.upsert_candidate(item["id"], gid, rule_id, status="missing_context", outbound_assessment_id=out_id, skip_reason=reason)
            return
        self.cache.update_job(job["id"], status="pending_delivery", lease_owner="", lease_until=0, priority_score=int(score), skip_reason="")
        self.cache.upsert_candidate(item["id"], gid, rule_id, status="pending_delivery", outbound_assessment_id=out_id, priority_score=int(score), skip_reason="")
        self.cache.enqueue_job(
            item["id"], gid, "delivery", rule_id=rule_id, rule_rev=rule.get("rev", 0),
            status="pending_delivery", priority_score=int(score),
            manual_boost=int(job.get("manual_boost", 0)), config_version=v2["config_version"],
        )
        self.notify_delivery()

    def _next_target_slot(self, c, target_list: list[str], now: float) -> float:
        """Estimate earliest time a rolling 3600s target quota frees up."""
        earliest = 0.0
        for t in target_list:
            row = c.execute(
                "SELECT min(coalesce(d.attempted,d.at)) FROM relay_deliveries d "
                "JOIN outbox o ON o.dedupe_key='relay:'||d.id "
                "WHERE d.scope=? AND d.target=? AND o.status IN ('pending','sending','sent','uncertain') "
                "AND coalesce(d.attempted,d.at)>?",
                (self.key, str(t), now - 3600),
            ).fetchone()
            if row and row[0]:
                candidate_at = float(row[0]) + 3600.0 + 1.0
                earliest = min(earliest or candidate_at, candidate_at)
        return max(now + 60.0, earliest)

    async def step_delivery(self) -> bool:
        """Priority-queue dispatch with strict credential check & per-target states (P0-1, P0-2, P1-5)."""
        sync_delivery_statuses(self.rt.db, self.cache, self.key)
        now = self.rt.clock()
        with closing(self.rt.db.connect()) as c:
            cfg = config(c, self.rt.s)
        v2 = self._v2(cfg)
        with self.cache._db() as conn:
            # P0-1: ONLY lease delivery-stage candidates, NEVER waiting_outbound_quota / waiting_intake_quota!
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM relay_candidates WHERE owner=? "
                    "AND status IN ('pending_delivery','waiting_delivery_quota') "
                    "AND (next_attempt_at<=? OR next_attempt_at=0) "
                    "ORDER BY manual_boost DESC, priority_score DESC, enqueued_at ASC LIMIT 20",
                    (self.cache.owner, now),
                ).fetchall()
            ]
        if not rows:
            return False
        for cand in rows:
            rule = cfg["rules"].get(cand["rule_id"])
            if not rule or not rule["enabled"]:
                continue
            if not in_hours(rule, now):
                continue
            # P0: Final hard check for cancelled, excluded, or revoked associated jobs!
            if cand["status"] in STOPPED_CANDIDATE_STATUSES:
                continue
            with self.cache._db() as conn:
                stopped_job = conn.execute(
                    "SELECT status FROM relay_evaluation_jobs WHERE owner=? AND item_id=? "
                    "AND ((stage='intake' AND rule_id='') OR (stage IN ('context','outbound','delivery') AND rule_id=?)) "
                    "AND status IN ('cancelled','excluded','revoked') LIMIT 1",
                    (self.cache.owner, cand["item_id"], cand["rule_id"]),
                ).fetchone()
            if stopped_job:
                self.cache.upsert_candidate(
                    cand["item_id"], cand["gid"], cand["rule_id"],
                    status=stopped_job["status"], skip_reason="任务已停止",
                )
                continue
            item = self.cache.get(cand["item_id"])
            if not item:
                self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status="expired", skip_reason="素材已过期")
                continue
            if item.get("excluded"):
                self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status="excluded", skip_reason="人工排除")
                continue
            if item.get("archived"):
                self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status="excluded", skip_reason="表情包已归档（仅用于模型测试）")
                continue
            # P0-2: Final hard guard against historical or pre-cutover/pre-rule material!
            if item.get("historical") or self._is_too_old_for_auto(item, v2, rule, now):
                reason = "规则或 V2 启用前采集，停止自动投递" if float(item.get("at", 0)) < self._auto_boundary(v2, rule) else "超过自动投递时限，停止自动投递"
                self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status="review_only", skip_reason=reason)
                dj = self.cache.enqueue_job(item["id"], cand["gid"], "delivery", rule_id=rule["id"])
                if dj:
                    self.cache.update_job(dj, status="review_only", lease_owner="", lease_until=0, skip_reason=reason)
                continue
            # P0-1: Mandatory outbound credential check! NEVER send without valid approval.
            cred_err = self._verify_delivery_credential(cand, item, rule, v2)
            if cred_err:
                out_model = effective_outbound_model(rule, v2)
                wait_st = "waiting_manual" if out_model == "manual" else "waiting_outbound_quota"
                self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status=wait_st, skip_reason=cred_err)
                continue
            if now - float(item["at"]) < rule.get("delay", 60):
                continue
            # P1-5: Determine exact remaining targets (skip targets already in_outbox / sent / duplicate / uncertain).
            try:
                per_target = json.loads(cand.get("target_statuses") or "{}")
                if not isinstance(per_target, dict):
                    per_target = {}
            except (TypeError, ValueError):
                per_target = {}
            # P0-1: Explicit allow-list! Only dispatch targets never tried, explicitly
            # marked pending_delivery, or waiting for rolling hourly quota recovery.
            # Never re-send delivery_failed, cancelled, in_outbox, sent, duplicate, or uncertain.
            remaining_targets = [
                str(t) for t in rule["targets"]
                if per_target.get(str(t)) in (None, "", "pending_delivery", "waiting_delivery_quota")
            ]
            if not remaining_targets:
                agg = _aggregate_outbox_status(per_target)
                self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status=agg, target_statuses=per_target)
                continue
            expected_cand_ver = int(cand.get("candidate_version") or 1)
            expected_cancel_gen = int(cand.get("cancel_generation") or 0)
            expected_rule_rev = int(rule.get("rev", 0) or 0)
            dispatched = []
            outcomes: dict[str, str] = {}
            retry_at = 0.0
            with self.rt.db.transaction() as c:
                # P0 race fix: AFTER acquiring BEGIN IMMEDIATE on bot.sqlite3
                # (same global lock order as RelayStore.action: bot.sqlite3 -> relay_cache),
                # re-read authoritative candidate, jobs, rule version & consent before enqueue()!
                fresh = config(c, self.rt.s)
                fresh_rule = fresh["rules"].get(cand["rule_id"])
                if not fresh_rule or not fresh_rule["enabled"] or int(fresh_rule.get("rev", 0) or 0) != expected_rule_rev:
                    continue
                if not active(c, self.rt.s, fresh, cand["gid"]):
                    self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status="revoked", skip_reason="来源授权已撤销")
                    continue
                with self.cache._db() as rc:
                    fresh_cand = rc.execute(
                        "SELECT status, target_statuses, candidate_version, cancel_generation "
                        "FROM relay_candidates WHERE owner=? AND item_id=? AND rule_id=?",
                        (self.cache.owner, cand["item_id"], cand["rule_id"]),
                    ).fetchone()
                    fresh_stopped = rc.execute(
                        "SELECT status FROM relay_evaluation_jobs WHERE owner=? AND item_id=? "
                        "AND ((stage='intake' AND rule_id='') OR (stage IN ('context','outbound','delivery') AND rule_id=?)) "
                        "AND status IN ('cancelled','excluded','revoked') LIMIT 1",
                        (self.cache.owner, cand["item_id"], cand["rule_id"]),
                    ).fetchone()
                if (
                    not fresh_cand
                    or fresh_cand["status"] in STOPPED_CANDIDATE_STATUSES
                    or fresh_stopped is not None
                    or int(fresh_cand["candidate_version"] or 1) != expected_cand_ver
                    or int(fresh_cand["cancel_generation"] or 0) != expected_cancel_gen
                ):
                    continue
                try:
                    fresh_ts = json.loads(fresh_cand["target_statuses"] or "{}")
                    if not isinstance(fresh_ts, dict):
                        fresh_ts = {}
                except (TypeError, ValueError):
                    fresh_ts = {}
                per_target = fresh_ts
                remaining_targets = [
                    str(t) for t in fresh_rule["targets"]
                    if per_target.get(str(t)) in (None, "", "pending_delivery", "waiting_delivery_quota")
                ]
                if not remaining_targets:
                    continue
                if not set(remaining_targets) <= targets(c, self.rt.s):
                    self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status="revoked", skip_reason="目标群未授权")
                    continue
                try:
                    selected = material(c, self.rt.s, self.cache, [item["id"]], automatic=True)
                except ProfileError as exc:
                    self.cache.upsert_candidate(cand["item_id"], cand["gid"], cand["rule_id"], status="revoked", skip_reason=str(exc)[:100])
                    continue
                skips = set()
                gate_cfg = fresh
                if v2.get("enabled") and not fresh["blind"].get("model"):
                    gate_cfg = {**fresh, "blind": {**fresh["blind"], "model": effective_outbound_model(fresh_rule, v2)}}
                dispatched = enqueue(
                    c, self.rt.s, self.rt.db, gate_cfg, selected, remaining_targets, now,
                    rule=fresh_rule, skipped=skips, outcomes=outcomes,
                )
                quota_targets = [t for t, o in outcomes.items() if o == "hourly_limit"]
                retry_at = self._next_target_slot(c, quota_targets, now) if quota_targets else 0.0
            for t, outcome in outcomes.items():
                if outcome == "queued":
                    per_target[t] = "in_outbox"
                elif outcome == "hourly_limit":
                    per_target[t] = "waiting_delivery_quota"
                elif outcome == "duplicate":
                    per_target[t] = "duplicate"
            agg = _aggregate_outbox_status(per_target)
            reason = (
                "部分目标群达到每小时发送上限，等待恢复" if retry_at
                else ("目标群近七天已有相同或相似内容" if agg == "duplicate" else ("已进入 Outbox，等待发送回执" if dispatched else ""))
            )
            ts_json = json.dumps(per_target, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            # Guard post-enqueue writeback: NEVER overwrite a stop state or newer cancel_generation!
            with self.cache._db(write=True) as wc:
                wc.execute(
                    """UPDATE relay_candidates
                       SET status=?, target_statuses=?, skip_reason=?, next_attempt_at=?,
                           candidate_version=candidate_version+1, updated_at=?
                       WHERE owner=? AND item_id=? AND rule_id=?
                         AND status NOT IN ('cancelled','excluded','revoked')
                         AND cancel_generation=?""",
                    (agg, ts_json, reason[:120], retry_at, now, self.cache.owner, item["id"], cand["rule_id"], expected_cancel_gen),
                )
                wc.execute(
                    """UPDATE relay_evaluation_jobs
                       SET status=?, next_attempt_at=?, lease_owner='', lease_until=0,
                           skip_reason=?, updated_at=?
                       WHERE owner=? AND item_id=? AND rule_id=? AND stage IN ('outbound','delivery')
                         AND status NOT IN ('cancelled','excluded','revoked')
                         AND cancel_generation=?""",
                    (agg, retry_at, reason[:120], now, self.cache.owner, item["id"], cand["rule_id"], expected_cancel_gen),
                )
            if dispatched:
                return True
        return False

    def re_evaluate_local(self, rule: dict, cfg: dict) -> int:
        """Re-apply updated local threshold/targets/schedule WITHOUT calling any model or auto-sending."""
        v2 = self._v2(cfg)
        updated = 0
        with self.cache._db() as conn:
            rows = conn.execute(
                "SELECT DISTINCT item_id, gid FROM relay_assessments "
                "WHERE owner=? AND stage='intake' AND status='completed'",
                (self.cache.owner,),
            ).fetchall()
        repeats_by_gid: dict[str, Counter] = {}
        for row in rows:
            if row["gid"] not in rule.get("sources", []):
                continue
            item = self.cache.get(row["item_id"])
            if not item or item.get("excluded") or item.get("historical"):
                continue
            if self._is_too_old_for_auto(item, v2, rule, self.rt.clock()):
                continue
            intake = self.cache.latest_assessment(item["id"], "intake")
            if not intake:
                continue
            repeats = repeats_by_gid.setdefault(item["gid"], self._repeat_counts(item["gid"]))
            local_skip = _rule_local_filter(item, rule, repeat_counts=repeats)
            lane = rule.get("lane", "fun")
            if local_skip:
                self.cache.upsert_candidate(item["id"], item["gid"], rule["id"], status="category_mismatch", skip_reason=f"本地过滤：{local_skip}")
                updated += 1
                continue
            score = primary_score_for(intake, lane)
            threshold = intake_threshold_for(intake.get("category", ""), lane, v2, rule)
            if not category_matches_lane(intake.get("category", ""), lane, context_required=bool(item.get("context_required"))):
                self.cache.upsert_candidate(item["id"], item["gid"], rule["id"], status="category_mismatch", skip_reason="分类不匹配")
            elif score is not None and score >= threshold:
                self.cache.upsert_candidate(
                    item["id"], item["gid"], rule["id"], status="review_only",
                    intake_assessment_id=intake["id"], priority_score=int(score),
                    skip_reason="规则门槛已更新（仅本地重判，不自动补发旧素材）",
                )
            else:
                self.cache.upsert_candidate(
                    item["id"], item["gid"], rule["id"], status="intake_below",
                    intake_assessment_id=intake["id"], priority_score=int(score or 0),
                    skip_reason=f"本地重判：初评 {score} 分低于新门槛 {threshold} 分",
                )
            updated += 1
        return updated

    def estimate_rescore(self, item_ids: list[str], *, stage: str = "intake", model: str = "qwen", batch_size: int = 4) -> dict:
        valid = [k for k in dict.fromkeys(item_ids) if self.cache.get(k) is not None]
        batches = (len(valid) + max(1, batch_size) - 1) // max(1, batch_size) if valid else 0
        if stage == "compare":
            return {"items": len(valid), "stage": stage, "estimated_requests": batches * 2, "qwen_requests": batches, "gpt_requests": batches}
        return {
            "items": len(valid),
            "stage": stage,
            "model": model,
            "estimated_requests": batches,
            "qwen_requests": batches if model == "qwen" else 0,
            "gpt_requests": batches if model == "gpt" else 0,
        }

    def enqueue_rescore(self, item_ids: list[str], *, stage: str = "intake", model: str = "qwen", config_version: int = 1) -> int:
        count = 0
        for iid in dict.fromkeys(item_ids):
            item = self.cache.get(iid)
            if not item:
                continue
            self.cache.enqueue_job(
                iid, item["gid"], stage if stage in ("intake", "outbound", "rescore", "compare") else "rescore",
                rule_id=f"manual:{stage}:{model}",
                model=model,
                status="pending_intake" if stage == "intake" else "pending_outbound",
                config_version=config_version,
            )
            count += 1
        return count

    async def _wait_event(self, event: asyncio.Event, timeout: float) -> None:
        if self.stopping:
            return
        timeout = max(0.05, float(timeout))
        stop = self.stop_event
        ev_task = asyncio.create_task(event.wait())
        st_task = asyncio.create_task(stop.wait())
        try:
            done, pending = await asyncio.wait(
                (ev_task, st_task),
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
        finally:
            if not ev_task.done():
                ev_task.cancel()
            if not st_task.done():
                st_task.cancel()

    def _next_wait_seconds(
        self,
        stage: str,
        statuses: tuple[str, ...],
        *,
        idle_poll: float,
        exclude_history: bool = False,
        allowed_gids: list[str] | None = None,
        gpt_only_gids: list[str] | None = None,
    ) -> float:
        now = self.rt.clock()
        nxt = self.cache.next_runnable_time(
            stage,
            statuses,
            exclude_history=exclude_history,
            allowed_gids=allowed_gids,
            gpt_only_gids=gpt_only_gids,
        )
        if nxt is None:
            return idle_poll
        if nxt <= now:
            return 0.0
        return min(idle_poll, max(0.05, nxt - now))

    async def intake_worker(self) -> None:
        """Queue A (Part B): persistent event-driven Qwen intake consumer."""
        while not self.stopping:
            self.intake_event.clear()
            with closing(self.rt.db.connect()) as c:
                cfg = config(c, self.rt.s)
            v2 = self._v2(cfg)
            idle_poll = float(v2.get("idle_poll_seconds", 15))
            if not v2.get("enabled") or cfg["blind"].get("running"):
                await self._wait_event(self.intake_event, idle_poll)
                continue
            if not self._startup_synced or self._last_enabled_state is not True:
                await asyncio.to_thread(self.startup_sync, cfg, max_batches=1)
            self._detect_resumed_sources(cfg, v2)
            if v2.get("paused") or v2.get("intake_paused"):
                self._intake_state = "paused"
                self.publish_runtime_state()
                await self._wait_event(self.intake_event, idle_poll)
                continue
            active_sources = self._active_intake_sources(cfg, v2)
            if not active_sources:
                self._intake_state = "paused" if cfg["sources"] else "idle"
                self.publish_runtime_state()
                await self._wait_event(self.intake_event, idle_poll)
                continue
            # P1-1: Always drain persisted resume backfill markers even if the worker
            # missed the pause->resume transition while busy!
            await asyncio.to_thread(self._consume_persisted_backfill, cfg, v2)
            if self._resume_backfill_gids:
                await asyncio.to_thread(self._seed_one_page, cfg, v2, limit=200)
            now = self.rt.clock()
            qwen_offline = self._qwen_offline_until > now
            gpt_only_gids = (
                [gid for gid in active_sources if effective_intake_model(v2, gid) == "gpt"]
                if qwen_offline
                else None
            )
            # Dynamic coalescing (Part B 4.4): wait up to coalesce_seconds ONLY if a single live item awaits with no backlog.
            coalesce = float(v2.get("intake_coalesce_seconds", 2))
            if coalesce > 0:
                tiers = await asyncio.to_thread(
                    self.cache.count_runnable_by_tier,
                    "intake",
                    INTAKE_ACTIVE_STATUSES,
                    exclude_history=bool(v2.get("history_paused")),
                    allowed_gids=active_sources,
                    gpt_only_gids=gpt_only_gids,
                )
                if tiers["total"] == 1 and tiers[1] == 1:
                    self.intake_event.clear()
                    await self._wait_event(self.intake_event, coalesce)
                    if self.stopping:
                        break
            try:
                did = await self.step_intake(seed=False)
            except Exception as exc:
                logger.warning("Relay V2.1 intake worker error (%s)", type(exc).__name__)
                await self._wait_event(self.intake_event, 2.0)
                continue
            # If paginated startup migration still has remaining pages, advance one chunk
            # AFTER giving live P1 items a turn to execute first!
            if self._seed_pending:
                seeded = await asyncio.to_thread(self._seed_one_page, cfg, v2, limit=200)
                if seeded:
                    did = True
            self.publish_runtime_state()
            if did:
                # Immediately drain next batch with zero fixed sleep!
                await asyncio.sleep(0)
                continue
            wait_s = await asyncio.to_thread(
                self._next_wait_seconds,
                "intake",
                INTAKE_ACTIVE_STATUSES,
                idle_poll=idle_poll,
                exclude_history=bool(v2.get("history_paused")),
                allowed_gids=active_sources,
                gpt_only_gids=gpt_only_gids,
            )
            if qwen_offline:
                self._intake_state = "offline"
                wait_s = min(wait_s, max(0.1, self._qwen_offline_until - self.rt.clock()))
            # Never busy-spin with sleep(0) when step_intake made no progress!
            if wait_s <= 0:
                wait_s = min(idle_poll, 0.5)
            await self._wait_event(self.intake_event, wait_s)

    async def outbound_worker(self) -> None:
        """Queue B (Part D): independent GPT/Qwen outbound & context enrichment worker."""
        while not self.stopping:
            self.outbound_event.clear()
            with closing(self.rt.db.connect()) as c:
                cfg = config(c, self.rt.s)
            v2 = self._v2(cfg)
            idle_poll = float(v2.get("idle_poll_seconds", 15))
            if not v2.get("enabled") or cfg["blind"].get("running"):
                await self._wait_event(self.outbound_event, idle_poll)
                continue
            if v2.get("paused") or v2.get("outbound_paused"):
                self._outbound_state = "paused"
                self.publish_runtime_state()
                await self._wait_event(self.outbound_event, idle_poll)
                continue
            active_sources = self._active_outbound_sources(cfg)
            if not active_sources:
                self._outbound_state = "idle"
                self.publish_runtime_state()
                await self._wait_event(self.outbound_event, idle_poll)
                continue
            try:
                did_ctx = await self.step_context()
                did_out = await self.step_outbound()
                did = did_ctx or did_out
            except Exception as exc:
                logger.warning("Relay V2.1 outbound worker error (%s)", type(exc).__name__)
                await self._wait_event(self.outbound_event, 2.0)
                continue
            self.publish_runtime_state()
            if did:
                await asyncio.sleep(0)
                continue
            w_ctx = await asyncio.to_thread(
                self._next_wait_seconds,
                "context",
                ("pending_context",),
                idle_poll=idle_poll,
                allowed_gids=active_sources,
            )
            w_out = await asyncio.to_thread(
                self._next_wait_seconds,
                "outbound",
                OUTBOUND_ACTIVE_STATUSES,
                idle_poll=idle_poll,
                exclude_history=bool(v2.get("history_paused")),
                allowed_gids=active_sources,
            )
            wait_s = min(w_ctx, w_out)
            if wait_s <= 0:
                wait_s = min(idle_poll, 0.5)
            await self._wait_event(self.outbound_event, wait_s)

    async def step_catchup(self) -> bool:
        """Dispatch at most one catch-up item per target group while keeping >= 60s spacing
        and respecting the rule's rolling hourly quota. Zero SQLite writes when idle.
        """
        jobs_map = self.rt.db.get_state("relay_catchup_v2", self.key, {})
        if not isinstance(jobs_map, dict) or not any(isinstance(j, dict) and j.get("active") for j in jobs_map.values()):
            return False
        now = self.rt.clock()
        did_any = False
        changed = False
        with self.rt.db.transaction() as c:
            raw = c.execute(
                "SELECT value FROM state WHERE namespace='relay_catchup_v2' AND key=?",
                (self.key,),
            ).fetchone()
            jobs_map = json.loads(raw[0]) if raw and raw[0] else {}
            if not isinstance(jobs_map, dict):
                return False
            cfg = config(c, self.rt.s)
            for tgt, job in list(jobs_map.items()):
                if not isinstance(job, dict) or not job.get("active"):
                    continue
                q = list(job.get("queue") or [])
                if not q:
                    job["active"] = False
                    job["last_message"] = f"补发完成：已入队 {job.get('sent_count', 0)} 条，跳过 {job.get('skipped_count', 0)} 条。"
                    changed = True
                    continue
                if now < float(job.get("next_dispatch_at") or 0.0):
                    continue
                rule = cfg["rules"].get(job.get("rule_id", ""))
                if not rule or not rule["enabled"]:
                    job["active"] = False
                    job["queue"] = []
                    job["last_message"] = "规则已停用或删除，补发已停止。"
                    changed = True
                    continue
                if not cfg["blind"].get("model"):
                    job["active"] = False
                    job["queue"] = []
                    job["last_message"] = "未选定正式模型，补发已停止。"
                    changed = True
                    continue
                if not in_hours(rule, now):
                    job["next_dispatch_at"] = now + 60.0
                    job["last_message"] = "当前不在规则发送时段，等待进入时段后继续。"
                    changed = True
                    continue
                if str(tgt) not in targets(c, self.rt.s) or str(tgt) not in rule.get("targets", []):
                    job["active"] = False
                    job["queue"] = []
                    job["last_message"] = "目标群已移除或未授权，补发已停止。"
                    changed = True
                    continue
                interval = max(60.0, float(job.get("interval_seconds", 60) or 60))
                # Enforce >= 60s spacing against the actual latest delivery to this target too!
                last_row = c.execute(
                    "SELECT max(coalesce(d.attempted, d.at)) FROM relay_deliveries d "
                    "JOIN outbox o ON o.dedupe_key='relay:'||d.id "
                    "WHERE d.scope=? AND d.target=? AND o.status IN ('pending','sending','sent','uncertain')",
                    (self.key, str(tgt)),
                ).fetchone()
                if last_row and last_row[0] and (now - float(last_row[0])) < interval:
                    job["next_dispatch_at"] = float(last_row[0]) + interval
                    changed = True
                    continue
                hourly = int(rule.get("hourly", job.get("hourly", 6)) or 6)
                job["hourly"] = hourly
                # Pop until one item successfully enqueues, hourly cap is hit, or queue empties.
                while q:
                    iid = q.pop(0)
                    item = self.cache.get(iid)
                    if not item or item.get("excluded") or item.get("archived"):
                        job["skipped_count"] = int(job.get("skipped_count", 0)) + 1
                        changed = True
                        continue
                    with self.cache._db() as rc:
                        stopped = rc.execute(
                            "SELECT 1 FROM relay_candidates WHERE owner=? AND item_id=? AND rule_id=? "
                            "AND status IN ('cancelled','excluded','revoked') LIMIT 1",
                            (self.cache.owner, iid, rule["id"]),
                        ).fetchone() or rc.execute(
                            "SELECT 1 FROM relay_evaluation_jobs WHERE owner=? AND item_id=? "
                            "AND ((stage='intake' AND rule_id='') OR (stage IN ('context','outbound','delivery') AND rule_id=?)) "
                            "AND status IN ('cancelled','excluded','revoked') LIMIT 1",
                            (self.cache.owner, iid, rule["id"]),
                        ).fetchone()
                    if stopped:
                        job["skipped_count"] = int(job.get("skipped_count", 0)) + 1
                        changed = True
                        continue
                    try:
                        selected = material(c, self.rt.s, self.cache, [iid], automatic=False)
                    except ProfileError:
                        job["skipped_count"] = int(job.get("skipped_count", 0)) + 1
                        changed = True
                        continue
                    outcomes: dict[str, str] = {}
                    try:
                        dispatched = enqueue(
                            c, self.rt.s, self.rt.db, cfg, selected, [str(tgt)], now,
                            rule=None, outcomes=outcomes, hourly_limit=hourly,
                        )
                    except ProfileError as exc:
                        err_msg = str(exc)
                        if "每小时" in err_msg:
                            # Put item back and wait until rolling 1-hour slot opens!
                            q.insert(0, iid)
                            job["next_dispatch_at"] = self._next_target_slot(c, [str(tgt)], now)
                            job["last_message"] = f"已达每小时上限（{hourly} 批/小时），等待额度恢复。"
                            changed = True
                            break
                        job["skipped_count"] = int(job.get("skipped_count", 0)) + 1
                        changed = True
                        continue
                    if dispatched:
                        job["sent_count"] = int(job.get("sent_count", 0)) + 1
                        job["last_dispatch_at"] = now
                        job["next_dispatch_at"] = now + interval
                        job["last_message"] = f"已入队 {job['sent_count']} / {job.get('queued_total', job['sent_count'])} 条（间隔 60 秒）。"
                        changed = True
                        did_any = True
                        break
                    job["skipped_count"] = int(job.get("skipped_count", 0)) + 1
                    changed = True
                job["queue"] = q
                if not q and job.get("active"):
                    job["active"] = False
                    job["last_message"] = f"补发完成：已入队 {job.get('sent_count', 0)} 条，跳过 {job.get('skipped_count', 0)} 条。"
                    changed = True
            if changed:
                c.execute(
                    "INSERT INTO state(namespace,key,value) VALUES('relay_catchup_v2',?,?) "
                    "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
                    (self.key, json.dumps(jobs_map, ensure_ascii=False, sort_keys=True)),
                )
        return did_any

    def _next_catchup_wait(self, idle_poll: float) -> float:
        jobs_map = self.rt.db.get_state("relay_catchup_v2", self.key, {})
        if not isinstance(jobs_map, dict):
            return idle_poll
        now = self.rt.clock()
        waits = [
            max(0.2, float(j.get("next_dispatch_at") or 0.0) - now)
            for j in jobs_map.values()
            if isinstance(j, dict) and j.get("active")
        ]
        if not waits:
            return idle_poll
        return min(idle_poll, min(waits))

    async def delivery_worker(self) -> None:
        """Queue C: independent delivery dispatch, catch-up pacing & receipt sync worker."""
        while not self.stopping:
            self.delivery_event.clear()
            with closing(self.rt.db.connect()) as c:
                cfg = config(c, self.rt.s)
            v2 = self._v2(cfg)
            idle_poll = float(v2.get("idle_poll_seconds", 15))
            if not v2.get("enabled") or cfg["blind"].get("running"):
                await self._wait_event(self.delivery_event, idle_poll)
                continue
            try:
                did = await self.step_delivery()
                did_cu = await self.step_catchup()
                did = did or did_cu
            except Exception as exc:
                logger.warning("Relay V2.1 delivery worker error (%s)", type(exc).__name__)
                await self._wait_event(self.delivery_event, 2.0)
                continue
            if did:
                await asyncio.sleep(0)
                continue
            wait_s = await asyncio.to_thread(self._next_catchup_wait, idle_poll)
            await self._wait_event(self.delivery_event, wait_s)

    async def tick(self) -> bool:
        """Synchronous single-step compatibility entrypoint (used by unit tests & fallback).

        Priority order (Part E 7.3): delivery -> outbound -> context -> intake.
        """
        if await self.step_delivery():
            return True
        if await self.step_catchup():
            return True
        if await self.step_outbound():
            return True
        if await self.step_context():
            return True
        if await self.step_intake(seed=True):
            return True
        return False
