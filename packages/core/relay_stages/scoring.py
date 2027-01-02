"""Shared model health, adaptive batching, retry handling and manual rescoring."""

from __future__ import annotations

import secrets
from contextlib import closing, nullcontext

from ..relay_ai import RelayAIError
from ..relay_delivery import available
from ..relay_ratings import batch_origin
from ..relay_state import config
from ..relay_v2 import (
    OFFLINE_BACKOFF,
    PRIORITY_LIVE,
    PRIORITY_RETRY,
    PROMPT_VERSION,
    QWEN_RETRY_BACKOFF,
)

_SPLITTABLE_CODES = frozenset(("request_too_large", "truncated", "generation_timeout", "first_timeout", "invalid_json", "invalid_fields", "bad_request"))
_OFFLINE_CODES = frozenset(("connect_failed", "connect_timeout", "offline"))


def _model_rows(model, items):
    job = items[0][0]
    level = job.get("input_level", 0) if model == "qwen" else 0
    rows = [dict(item, _qwen_input_level=level) if level else item for _, item, *_ in items]
    if job.get("rule_id", "").startswith("manual:compare:"):
        rows = [dict(row, _compare=True) for row in rows]
    if model == "qwen" and len(rows) == 1 and job.get("last_error_code") in {"invalid_json", "invalid_fields"}:
        rows[0] = dict(rows[0], _qwen_format_retry=max(1, job["attempts"]))
    return level, rows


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


def _size_label(context_limit):
    return "上下文超限" if context_limit else "请求超限（HTTP 413）"


def _retry_delay(attempts: int, backoff: list[int] | tuple[int, ...]) -> int:
    if not backoff:
        backoff = [60, 300, 900]
    return int(backoff[min(max(0, attempts - 1), len(backoff) - 1)])


class ScoringStage:
    def _background_limit(self, limit):
        app = getattr(self.rt, "app", None) or getattr(self.rt.ai, "app", None)
        resize = getattr(getattr(app, "hybrid", None), "background_limit", None)
        cap = resize(limit) if callable(resize) else limit
        return cap if type(cap) is int and 0 < cap <= limit else limit

    def _background_wait(self):
        ai = self.rt.ai
        metrics = getattr(ai, "metrics", None)
        slots = getattr(metrics, "bg_slots", None)
        if self.stopping or getattr(metrics, "foreground", False) or (slots and slots.locked()):
            return True
        wait = getattr(ai, "_qwen_wait", None)
        return wait("relay") if wait else None

    def _qwen_batch(self, items):
        # Foreground demand may change while awaiting the shared physical slot.
        # Release any unsubmitted jobs under their generation, preserving the
        # split group, priority, retry budget and original eligibility time.
        if wait := self._background_wait():
            due = max(self.rt.clock() + 2, getattr(wait, "retry_at", 0))
            for job, *_ in items:
                self.cache.update_leased_job(job, lease_owner="", lease_until=0, next_attempt_at=due)
            return []
        cap = self._background_limit(len(items))
        for job, *_ in items[cap:]:
            self.cache.update_leased_job(job, lease_owner="", lease_until=0)
        return items[:cap]

    def _provider_reservation(self, model, stage, gid, items, v2):
        # GPT has already reserved its hourly/daily quota at the semaphore.
        if model == "gpt":
            return nullcontext()
        return self.quota.non_gpt_reservation(model=model, stage=stage, gid=gid, origin=batch_origin(items), v2=v2)

    def _record_qwen_success(self, v2: dict, *, stage="intake") -> None:
        if self._qwen_offline_streak:
            # Include work that arrived while disconnected, even when it wasn't leased yet.
            now = self.rt.clock()
            with self.cache._db(write=True) as c:
                c.execute(
                    """UPDATE relay_evaluation_jobs SET qwen_retry=1,
                       next_attempt_at=CASE WHEN last_error_code IN ('connect_failed','connect_timeout','offline')
                                            THEN min(next_attempt_at, ?) ELSE next_attempt_at END
                       WHERE owner=? AND stage IN ('intake','outbound') AND model='qwen'
                         AND status IN ('pending_intake','pending_outbound','waiting_vision','model_unavailable')
                         AND (status!='model_unavailable' OR qwen_retry=1) AND enqueued_at<=?""",
                    (now, self.cache.owner, now),
                )
            self.rt.db.set_state("relay_qwen_backoff_v22", self.key, {"recovered_at": now})
            self.notify_all()
        self._qwen_offline_streak = 0
        self._qwen_offline_since = 0.0
        self._qwen_offline_until = 0.0
        self._intake_last_error = ""
        self._last_progress_at = self.rt.clock()
        if stage != "intake":
            return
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
        self.rt.db.set_state("relay_qwen_backoff_v22", self.key, {
            "since": self._qwen_offline_since, "until": self._qwen_offline_until,
            "streak": self._qwen_offline_streak, "error": self._intake_last_error,
        })
        return self._qwen_offline_until

    def _effective_intake_batch_size(self, v2: dict) -> int:
        cfg_cap = max(1, int(v2.get("intake_batch_size", 4)))
        if self._adaptive_batch_cap > 0:
            return min(cfg_cap, max(1, self._adaptive_batch_cap))
        return cfg_cap

    def _maybe_probe_vision(self, model: str, src: dict) -> bool:
        """P1-1: Auto-probe Qwen vision capability when authorized and due."""
        return bool(
            model == "qwen"
            and src.get("images")
            and not self.rt.ai.vision_ready
            and self.rt.clock() >= getattr(self.rt, "next_probe", 0)
        )

    def _defer_offline(self, jobs, until, code="offline", message="Qwen 离线，等待自动恢复"):
        for job in jobs:
            self.cache.update_leased_job(
                job, model="qwen", qwen_retry=1, max_attempts=0,
                next_attempt_at=until, lease_owner="", lease_until=0,
                last_error_code=code, error=message[:180],
            )

    def _batch_ready(self, items, stage, model, allowed):
        # Another worker may have discovered an outage, or the owner may have
        # paused/revoked work while this batch waited for a physical model slot.
        jobs = [pair[0] for pair in items]
        if model == "qwen" and self._qwen_offline_until > self.rt.clock():
            self._defer_offline(jobs, self._qwen_offline_until)
            return False
        with closing(self.rt.db.connect()) as c:
            v2 = config(c, self.rt.s)["v2"]
        if v2.get(stage + "_paused") or not allowed():
            for job in jobs:
                self.cache.update_leased_job(job, lease_owner="", lease_until=0, next_attempt_at=self.rt.clock() + 1)
            return False
        return True

    def _batch_active(self, items):
        with closing(self.rt.db.connect()) as c:
            return all(
                self.cache.job_not_cancelled(j["id"], j["cancel_generation"])
                and available(c, self.rt.s, j["gid"], item["uid"])
                and self.rt.clock() < item["at"] + 72 * 3600
                for j, item, *_ in items
            )

    def _submitted_jobs(self, leased, exc: RelayAIError):
        """A batch may include items that didn't fit in the actual model request."""
        if exc.submitted_ids is None:
            return leased
        submitted = []
        for pair in leased:
            if pair[1]["id"] in exc.submitted_ids:
                submitted.append(pair)
            else:
                self.cache.update_leased_job(pair[0], lease_owner="", lease_until=0)
        return submitted

    def _split_truncated_batch(self, items_to_eval: list, *, stage: str, v2: dict,
                               error_code: str = "truncated", context_limit=False) -> bool:
        """Persist both halves in one transaction. Never merge a child batch back into its siblings."""
        if len(items_to_eval) < 2:
            return False
        now = self.rt.clock()
        label = {"request_too_large": _size_label(context_limit), "generation_timeout": "生成超时", "first_timeout": "首包超时",
                 "invalid_json": "JSON 格式错误", "invalid_fields": "评分字段或编号无效",
                 "bad_request": "请求参数被拒绝（HTTP 400）"}.get(error_code, "输出截断")
        with self.cache._db(write=True) as c:
            active = [
                j for j, *_ in items_to_eval
                if c.execute(
                    """SELECT 1 FROM relay_evaluation_jobs WHERE owner=? AND id=? AND cancel_generation=?
                       AND paused=0 AND lease_owner!='' AND lease_until>?
                       AND status NOT IN ('cancelled','excluded','revoked')""",
                    (self.cache.owner, j["id"], j["cancel_generation"], now),
                ).fetchone()
            ]
            if not active:
                return True
            mid = max(1, len(active) // 2)
            for half in (active[:mid], active[mid:]):
                group = "split:" + secrets.token_hex(8)
                for j in half:
                    c.execute(
                        """UPDATE relay_evaluation_jobs SET
                           status=?, next_attempt_at=?, lease_owner='', lease_until=0, batch_group=?, batch_limit=?,
                           split_depth=split_depth+1, truncation_count=truncation_count+?,
                           qwen_retry=(model='qwen'), last_error_code=?, error=?, updated_at=?
                           WHERE owner=? AND id=?""",
                        ("pending_" + stage, now + 1, group, len(half), int(error_code == "truncated"),
                         error_code, f"{label}，已拆成每批 {len(half)} 件重试", now, self.cache.owner, j["id"]),
                    )
        if stage == "intake" and error_code != "request_too_large":
            self._adaptive_batch_cap = min(self._effective_intake_batch_size(v2), mid)
            self._stable_intake_streak = 0
        if stage == "intake":
            self.notify_intake()
        else:
            self.notify_outbound()
        return True

    def _handle_model_failure(
        self, job: dict, item: dict, model: str, v2: dict, error: str, *,
        deferred: bool = False, retry_at: float = 0.0, invalid: bool = False,
        error_code: str = "", precompacted: bool = False, context_limit: bool = False,
    ):
        expected_gen = int(job.get("cancel_generation", 0) or 0)
        if not self.cache.job_not_cancelled(job["id"], expected_gen):
            return
        now = self.rt.clock()
        attempts = int(job["attempts"])
        max_attempts = int(v2.get("max_retries", 3))
        if error_code == "request_too_large" and model == "qwen":
            level = max(int(job.get("input_level", 0)), int(precompacted))
            images = sum(len(node.get("images", ())) for node in item.get("nodes", ()))
            # Only reduce the sample count once a smaller full set has failed.
            # Keep the item isolated even if the worker restarts.
            if level < (3 if images else 1):
                next_level = level + 1
                hint = ("缩小预览并精简可选文字" if images else "精简可选文字",
                        "最多使用 2 张预览", "只用 1 张预览")[level]
                self.cache.update_leased_job(
                    job, status="pending_" + job["stage"], input_level=next_level,
                    batch_group="fit:" + job["id"], batch_limit=1, qwen_retry=1,
                    max_attempts=0, last_error_code=error_code,
                    error=f"{_size_label(context_limit)}，下次{hint}", next_attempt_at=now + 1,
                    lease_owner="", lease_until=0,
                )
                return
            error = f"Qwen {_size_label(context_limit)}，已使用最小输入，稍后单独重试"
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
            job=job,
        )
        if model == "qwen" or attempts < max_attempts:
            # The former terminal status is retained for older dashboards. Only
            # explicitly flagged Qwen rows continue automatically beyond it.
            schedule = QWEN_RETRY_BACKOFF if model == "qwen" else v2.get("retry_backoff", [60, 300, 900])
            delay = _retry_delay(attempts, schedule)
            next_tier = int(job.get("priority_tier", PRIORITY_LIVE))
            if next_tier == PRIORITY_LIVE:
                next_tier = PRIORITY_RETRY
            # Keep a malformed result isolated without retrying its valid siblings.
            isolate = error_code in {"invalid_fields", "bad_request"} or (
                model == "qwen" and error_code == "invalid_json"
            )
            separate = {"batch_group": "field:" + job["id"], "batch_limit": 1} if isolate else {}
            self.cache.update_job_if_active(
                job["id"],
                expected_gen,
                **separate,
                attempts=attempts, model=model, max_attempts=0 if model == "qwen" else max_attempts,
                qwen_retry=int(model == "qwen"),
                status=("model_unavailable" if model == "qwen" and attempts >= 3 else "pending_" + job["stage"]),
                skip_reason="", next_attempt_at=now + delay,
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
