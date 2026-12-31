"""Relay V2 queue coordinator and compatibility API for the runtime and admin service."""

from __future__ import annotations

import asyncio
import logging
from contextlib import closing

from .relay_context import related
from .relay_preferences import RelayPreferences
from .relay_quota import RelayQuota
from .relay_stages.collection import CollectionStage
from .relay_stages.delivery import (
    DELIVERY_ACTIVE_STATUSES,
    DeliveryStage,
    _aggregate_outbox_status,
    sync_delivery_statuses,
)
from .relay_stages.intake import INTAKE_ACTIVE_STATUSES, IntakeStage
from .relay_stages.materials import MaterialStage, _has_image, _item_body, _needs_context
from .relay_stages.outbound import OUTBOUND_ACTIVE_STATUSES, OutboundStage
from .relay_stages.reassessment import step_reassessment
from .relay_stages.rules import RuleStage, _rule_local_filter
from .relay_stages.scoring import ScoringStage, _classify_error, _is_truncated_error, _retry_delay
from .relay_state import config, scope
from .relay_v2 import effective_intake_model, normalize_v2_config

__all__ = [
    "RelayPipelineV2",
    "INTAKE_ACTIVE_STATUSES",
    "OUTBOUND_ACTIVE_STATUSES",
    "DELIVERY_ACTIVE_STATUSES",
    "compute_queue_alerts",
    "sync_delivery_statuses",
    # Keep the original helper imports available to existing callers.
    "_aggregate_outbox_status",
    "_classify_error",
    "_has_image",
    "_is_truncated_error",
    "_item_body",
    "_needs_context",
    "_retry_delay",
    "_rule_local_filter",
]

logger = logging.getLogger(__name__)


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


class RelayPipelineV2(
    CollectionStage,
    MaterialStage,
    ScoringStage,
    RuleStage,
    IntakeStage,
    OutboundStage,
    DeliveryStage,
):
    """Orchestrates V2.1 event-driven persistent queues using existing RelayRuntime components."""

    def __init__(self, runtime):
        self.rt = runtime
        self.cache = runtime.cache
        self.quota = RelayQuota(runtime.cache, clock=runtime.clock)
        self.prefs = RelayPreferences(runtime.cache, clock=runtime.clock, db=runtime.db, settings=runtime.s)
        self.key = scope(runtime.s)
        # Lazy per-loop asyncio primitives
        self._loop = None
        self._intake_event: asyncio.Event | None = None
        self._outbound_event: asyncio.Event | None = None
        self._delivery_event: asyncio.Event | None = None
        self._stop_event: asyncio.Event | None = None
        self._qwen_sem: asyncio.Semaphore | None = None
        self._review_turns: asyncio.Semaphore | None = None
        self._qwen_sem_cap: int = 1
        # Fairness & adaptive batching state
        self._intake_last_gid = ""
        self._outbound_last_gid = ""
        self._adaptive_batch_cap = 0  # 0 means use configured intake_batch_size
        self._stable_intake_streak = 0
        self._timeout_intake_streak = 0
        # Offline backoff state (15s -> 30s -> 60s -> 120s -> 300s)
        backoff = runtime.db.get_state("relay_qwen_backoff_v22", self.key, {}) or {}
        self._qwen_offline_streak = int(backoff.get("streak", 0))
        self._qwen_offline_since = float(backoff.get("since", 0))
        self._qwen_offline_until = float(backoff.get("until", 0))
        self._outbound_waiting_qwen = 0
        # Live worker telemetry
        self._intake_state = "idle"
        self._intake_active_items = 0
        self._intake_active_images = 0
        self._intake_started_at = 0.0
        self._intake_last_error = backoff.get("error", "")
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
            # Queue a due image precheck behind the current audit, ahead of
            # the next one. Never reserve the model itself for downloading.
            self._review_turns = asyncio.Semaphore(cap)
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

    def review_turns(self) -> asyncio.Semaphore:
        self._ensure_events()
        return self._review_turns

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

    async def step_context(self) -> bool:
        """Look up the context provider at call time so runtime overrides still apply."""
        return await self._resolve_context(related)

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
            skip_qwen=stage == "outbound" and self._qwen_offline_until > now,
        )
        if stage == "outbound" and self._qwen_offline_until > now:
            idle_poll = min(idle_poll, self._qwen_offline_until - now)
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
                if not did and not self._seed_pending and not qwen_offline:
                    # Historical comparisons share the physical Qwen slot, but
                    # must always give ready live reviews the first turn.
                    due = await asyncio.to_thread(
                        self.cache.next_runnable_time, "outbound", OUTBOUND_ACTIVE_STATUSES,
                        allowed_gids=self._active_outbound_sources(cfg),
                    )
                    if due is None or due > self.rt.clock():
                        did = await step_reassessment(self)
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
