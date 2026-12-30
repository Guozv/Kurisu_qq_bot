"""Shared model health, adaptive batching, retry handling and manual rescoring."""

from __future__ import annotations

from ..relay_ai import RelayAIError
from ..relay_v2 import (
    OFFLINE_BACKOFF,
    PRIORITY_LIVE,
    PRIORITY_RETRY,
    PROMPT_VERSION,
)

_SPLITTABLE_CODES = frozenset(("truncated", "generation_timeout", "invalid_json"))
_OFFLINE_CODES = frozenset(("connect_failed", "offline"))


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


def _retry_delay(attempts: int, backoff: list[int]) -> int:
    if not backoff:
        backoff = [60, 300, 900]
    return int(backoff[min(max(0, attempts - 1), len(backoff) - 1)])


class ScoringStage:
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
