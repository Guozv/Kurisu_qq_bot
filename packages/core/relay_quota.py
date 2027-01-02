"""Independent Relay V2 model quota & usage accounting (Beijing day/hour).

Works inside the independent relay material SQLite DB with atomic BEGIN IMMEDIATE
reservations so concurrent requests cannot exceed daily or hourly GPT limits.
Never bypasses the main system's agent_metrics global background limit.
Never fabricates remaining provider account quota percentages.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from dataclasses import dataclass

from .relay_v2 import bj_day_and_hour, next_bj_hour, next_bj_midnight


@dataclass(frozen=True)
class QuotaDecision:
    allowed: bool
    reason: str = ""
    recover_at: float = 0.0
    daily_used: int = 0
    hourly_used: int = 0
    daily_limit: int = 30
    hourly_limit: int = 6
    reserved_at: float = 0.0


def _usage(conn, owner, day, model, origin, *, requests=0, failures=0, hits=0, inputs=0, outputs=0):
    conn.execute(
        """INSERT INTO relay_usage_origins VALUES (?,?,?,?,?,?,?,?,?)
           ON CONFLICT(owner,day,model,origin) DO UPDATE SET
             requests=requests+excluded.requests, failures=failures+excluded.failures, hits=hits+excluded.hits,
             input_tokens=input_tokens+excluded.input_tokens, output_tokens=output_tokens+excluded.output_tokens""",
        (owner, day, model, origin, requests, int(failures), hits, inputs or 0, outputs or 0),
    )


class RelayQuota:
    """Atomic per-owner quota ledger & concurrency gate for Relay V2."""

    def __init__(self, cache, *, clock=time.time):
        self.cache = cache
        self.clock = clock
        self._gpt_sem: asyncio.Semaphore | None = None
        self._gpt_loop = None

    @property
    def gpt_semaphore(self) -> asyncio.Semaphore:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._gpt_sem is None or self._gpt_loop is not loop:
            self._gpt_sem = asyncio.Semaphore(1)
            self._gpt_loop = loop
        return self._gpt_sem

    def reserve(
        self,
        *,
        model: str,
        stage: str,
        gid: str = "",
        v2: dict,
        preview_images: int = 0,
        origin: str = "live",
    ) -> QuotaDecision:
        """Atomically reserve one model request slot before calling the provider."""
        now = self.clock()
        day, hour = bj_day_and_hour(now)
        daily_limit = int(v2.get("gpt_daily_limit", 30)) if model == "gpt" else 0
        hourly_limit = int(v2.get("gpt_hourly_limit", 6)) if model == "gpt" else 0
        owner = self.cache.owner
        with self.cache._db(write=True) as conn:
            daily_used = conn.execute(
                "SELECT coalesce(sum(requests),0) FROM relay_model_usage WHERE owner=? AND day=? AND model=?",
                (owner, day, model),
            ).fetchone()[0]
            hourly_used = conn.execute(
                "SELECT coalesce(sum(requests),0) FROM relay_model_usage WHERE owner=? AND hour_bucket=? AND model=?",
                (owner, hour, model),
            ).fetchone()[0]
            if model == "gpt":
                if daily_limit >= 0 and daily_limit == 0:
                    return QuotaDecision(
                        allowed=False,
                        reason="gpt_daily_limit",
                        recover_at=next_bj_midnight(now),
                        daily_used=daily_used,
                        hourly_used=hourly_used,
                        daily_limit=daily_limit,
                        hourly_limit=hourly_limit,
                    )
                if daily_limit > 0 and daily_used >= daily_limit:
                    return QuotaDecision(
                        allowed=False,
                        reason="gpt_daily_limit",
                        recover_at=next_bj_midnight(now),
                        daily_used=daily_used,
                        hourly_used=hourly_used,
                        daily_limit=daily_limit,
                        hourly_limit=hourly_limit,
                    )
                if hourly_limit == 0 or (hourly_limit > 0 and hourly_used >= hourly_limit):
                    return QuotaDecision(
                        allowed=False,
                        reason="gpt_hourly_limit",
                        recover_at=next_bj_hour(now),
                        daily_used=daily_used,
                        hourly_used=hourly_used,
                        daily_limit=daily_limit,
                        hourly_limit=hourly_limit,
                    )
            conn.execute(
                """INSERT INTO relay_model_usage(
                    owner,day,hour_bucket,stage,model,gid,requests,failures,cache_hits,
                    input_tokens,output_tokens,preview_images,total_ms,last_error,updated_at
                ) VALUES (?,?,?,?,?,?,1,0,0,0,0,?,0,'',?)
                ON CONFLICT(owner,day,hour_bucket,stage,model,gid) DO UPDATE SET
                    requests=requests+1,
                    preview_images=preview_images+excluded.preview_images,
                    updated_at=excluded.updated_at""",
                (owner, day, hour, stage, model, str(gid or ""), int(preview_images or 0), now),
            )
            _usage(conn, owner, day, model, origin, requests=1)
            return QuotaDecision(
                allowed=True,
                reserved_at=now,
                daily_used=daily_used + 1,
                hourly_used=hourly_used + 1,
                daily_limit=daily_limit,
                hourly_limit=hourly_limit,
            )

    def qwen_reservation(self, **kwargs):
        return self.non_gpt_reservation(model="qwen", **kwargs)

    @contextmanager
    def non_gpt_reservation(self, *, model, stage, gid, origin, v2):
        """Undo usage attribution only on confirmed pre-dispatch failure."""
        if model not in ("qwen", "qoder_cn"):
            raise ValueError("Expected a relay provider without a GPT reservation")
        decision = self.reserve(model=model, stage=stage, gid=gid, origin=origin, v2=v2)
        try:
            yield decision
        except Exception as exc:
            if decision.allowed and getattr(exc, "not_sent", False) is True:
                day, hour = bj_day_and_hour(decision.reserved_at)
                with self.cache._db(write=True) as conn:
                    changed = conn.execute(
                        """UPDATE relay_model_usage SET requests=requests-1
                           WHERE owner=? AND day=? AND hour_bucket=? AND stage=? AND model=?
                             AND gid=? AND requests>0""",
                        (self.cache.owner, day, hour, stage, model, str(gid or "")),
                    ).rowcount
                    if changed:
                        conn.execute(
                            """UPDATE relay_usage_origins SET requests=requests-1
                               WHERE owner=? AND day=? AND model=? AND origin=? AND requests>0""",
                            (self.cache.owner, day, model, origin),
                        )
            raise

    def complete(
        self,
        *,
        model: str,
        stage: str,
        gid: str = "",
        ms: float = 0.0,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        failed: bool = False,
        error: str = "",
        reserved_at: float | None = None,
        origin: str = "live",
        preview_images: int = 0,
    ) -> None:
        now = reserved_at if reserved_at is not None else self.clock()
        day, hour = bj_day_and_hour(now)
        owner = self.cache.owner
        with self.cache._db(write=True) as conn:
            conn.execute(
                """INSERT INTO relay_model_usage(
                    owner,day,hour_bucket,stage,model,gid,requests,failures,cache_hits,
                    input_tokens,output_tokens,preview_images,total_ms,last_error,updated_at
                ) VALUES (?,?,?,?,?,?,0,?,0,?,?,?,?,?,?)
                ON CONFLICT(owner,day,hour_bucket,stage,model,gid) DO UPDATE SET
                    failures=failures+excluded.failures,
                    preview_images=preview_images+excluded.preview_images,
                    input_tokens=input_tokens+excluded.input_tokens,
                    output_tokens=output_tokens+excluded.output_tokens,
                    total_ms=total_ms+excluded.total_ms,
                    last_error=CASE WHEN excluded.last_error!='' THEN excluded.last_error ELSE last_error END,
                    updated_at=excluded.updated_at""",
                (
                    owner,
                    day,
                    hour,
                    stage,
                    model,
                    str(gid or ""),
                    int(bool(failed)),
                    int(input_tokens or 0),
                    int(output_tokens or 0),
                    int(preview_images or 0),
                    float(ms or 0.0),
                    str(error or "")[:120],
                    self.clock(),
                ),
            )

            _usage(conn, owner, day, model, origin, failures=failed, inputs=input_tokens, outputs=output_tokens)

    def record_cache_hit(self, *, model: str, stage: str, gid: str = "", origin: str = "live") -> None:
        now = self.clock()
        day, hour = bj_day_and_hour(now)
        owner = self.cache.owner
        with self.cache._db(write=True) as conn:
            conn.execute(
                """INSERT INTO relay_model_usage(
                    owner,day,hour_bucket,stage,model,gid,requests,failures,cache_hits,
                    input_tokens,output_tokens,preview_images,total_ms,last_error,updated_at
                ) VALUES (?,?,?,?,?,?,0,0,1,0,0,0,0,'',?)
                ON CONFLICT(owner,day,hour_bucket,stage,model,gid) DO UPDATE SET
                    cache_hits=cache_hits+1,
                    updated_at=excluded.updated_at""",
                (owner, day, hour, stage, model, str(gid or ""), now),
            )

            _usage(conn, owner, day, model, origin, hits=1)

    def summary(self, v2: dict) -> dict:
        """Return today's Beijing-day usage telemetry (Part E 7.2)."""
        now = self.clock()
        day, hour = bj_day_and_hour(now)
        owner = self.cache.owner
        daily_limit = int(v2.get("gpt_daily_limit", 30))
        hourly_limit = int(v2.get("gpt_hourly_limit", 6))
        with self.cache._db() as conn:
            rows = conn.execute(
                """SELECT model,
                          coalesce(sum(requests),0) AS requests,
                          coalesce(sum(failures),0) AS failures,
                          coalesce(sum(cache_hits),0) AS cache_hits,
                          coalesce(sum(input_tokens),0) AS input_tokens,
                          coalesce(sum(output_tokens),0) AS output_tokens,
                          coalesce(sum(preview_images),0) AS preview_images,
                          coalesce(sum(total_ms),0) AS total_ms
                   FROM relay_model_usage WHERE owner=? AND day=? GROUP BY model""",
                (owner, day),
            ).fetchall()
            by_origin = [dict(r) for r in conn.execute(
                "SELECT model,origin,requests,failures,hits,input_tokens,output_tokens FROM relay_usage_origins "
                "WHERE owner=? AND day=? ORDER BY model,origin", (owner, day)
            )]
            by_model = {}
            for r in rows:
                reqs = r["requests"]
                by_model[r["model"]] = {
                    "requests": reqs,
                    "failures": r["failures"],
                    "cache_hits": r["cache_hits"],
                    "input_tokens": r["input_tokens"],
                    "output_tokens": r["output_tokens"],
                    "preview_images": r["preview_images"],
                    "avg_ms": round(r["total_ms"] / reqs, 1) if reqs else 0.0,
                }
            gpt_hour = conn.execute(
                "SELECT coalesce(sum(requests),0) FROM relay_model_usage WHERE owner=? AND hour_bucket=? AND model='gpt'",
                (owner, hour),
            ).fetchone()[0]
            pending_outbound = conn.execute(
                "SELECT count(*) FROM relay_evaluation_jobs WHERE owner=? AND stage='outbound' "
                "AND status IN ('pending_outbound','waiting_quota','waiting_outbound_quota','waiting_vision','model_unavailable')",
                (owner,),
            ).fetchone()[0]
        gpt = by_model.get(
            "gpt",
            dict(
                requests=0,
                failures=0,
                cache_hits=0,
                input_tokens=0,
                output_tokens=0,
                preview_images=0,
                avg_ms=0.0,
            ),
        )
        qwen = by_model.get(
            "qwen",
            dict(
                requests=0,
                failures=0,
                cache_hits=0,
                input_tokens=0,
                output_tokens=0,
                preview_images=0,
                avg_ms=0.0,
            ),
        )
        recover_at = 0.0
        blocked_reason = ""
        if daily_limit == 0 or (daily_limit > 0 and gpt["requests"] >= daily_limit):
            recover_at = next_bj_midnight(now)
            blocked_reason = "gpt_daily_limit"
        elif hourly_limit == 0 or (hourly_limit > 0 and gpt_hour >= hourly_limit):
            recover_at = next_bj_hour(now)
            blocked_reason = "gpt_hourly_limit"
        return {
            "day": day,
            "hour": hour,
            "gpt": {
                **gpt,
                "hourly_requests": gpt_hour,
                "daily_limit": daily_limit,
                "hourly_limit": hourly_limit,
                "recover_at": recover_at,
                "blocked_reason": blocked_reason,
                "account_remaining_pct": None,  # Never fabricate provider account remaining quota.
            },
            "qwen": qwen,
            "pending_outbound": pending_outbound,
            "by_origin": by_origin,
            "total_cache_hits": sum(m["cache_hits"] for m in by_model.values()),
            "total_requests": sum(m["requests"] for m in by_model.values()),
            "total_failures": sum(m["failures"] for m in by_model.values()),
        }
