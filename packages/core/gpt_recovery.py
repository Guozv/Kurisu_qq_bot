"""GPT transport policy and private-turn recovery. Nothing in a trace contains message text."""

from __future__ import annotations

import hashlib
import math
import random
import ssl
import time
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime

import httpx

from packages.core.llm_errors import LLMUnavailable

_ERRORS = {
    "connect": "GPT 网络连接暂时失败，请稍后继续。",
    "rate_limit": "GPT 请求频率受限，请稍后继续。",
    "auth": "GPT 授权不可用，请检查连接管理。",
    "quota": "GPT 额度不足，请检查账户额度。",
    "certificate": "GPT 连接证书校验失败，请检查网络。",
    "provider": "GPT 服务未接受本次请求，请检查服务状态。",
    "timeout": "GPT 响应超时，提交结果待核实。",
    "unknown": "GPT 响应中断，提交结果待核实。",
}
KINDS = frozenset(_ERRORS)
CURRENT = ContextVar("private_gpt_recovery", default=None)
CONNECT_WINDOW = 12.0
BACKOFF = (1.0, 3.0)
_TUNNEL_BACKOFF = (.25, .75)


class GPTFailure(LLMUnavailable):
    def __init__(self, kind: str, *, retry_after: int | None = None):
        self.kind = kind if kind in KINDS else "unknown"
        self.retryable = self.kind in ("connect", "rate_limit")
        self.uncertain = self.kind in ("timeout", "unknown")
        self.retry_after = retry_after
        super().__init__(_ERRORS[self.kind])


def _retry_after(header):
    if not header:
        return None
    try:
        if header.isascii() and header.isdecimal() and len(header) <= 10:
            return int(header)
        return max(0, math.ceil(parsedate_to_datetime(header).timestamp() - time.time()))
    except (ValueError, TypeError, OverflowError, OSError):
        return None


async def status_error(response):
    status = response.status_code
    if status == 429:
        # Some gateways return quota exhaustion as HTTP 429 as well. Never
        # send such a request into the automatic rate-limit retry queue.
        import json

        raw = bytearray()
        try:
            async for part in response.aiter_bytes():
                if len(raw) + len(part) > 65536:
                    break
                raw.extend(part)
            info = json.loads(raw)
            error = info.get("error") if isinstance(info, dict) else None
            if isinstance(error, dict) and any(
                error.get(key) in ("insufficient_quota", "billing_hard_limit_reached", "usage_limit_reached")
                for key in ("type", "code")
            ):
                return GPTFailure("quota")
        except (ValueError, httpx.HTTPError, RecursionError):
            pass
        return GPTFailure("rate_limit", retry_after=_retry_after(response.headers.get("retry-after")))
    if status in (401, 403):
        return GPTFailure("auth")
    if status == 402:
        return GPTFailure("quota")
    return GPTFailure("provider")


def certificate_error(exc):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(exc):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def request_key(key):
    return hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:32]


@dataclass
class Recovery:
    key: str
    enabled: bool
    proxy_url: str | Callable[[], str | None] | None = field(repr=False)
    deferred: bool = False
    failure: GPTFailure | None = None
    closed: bool = False
    login_revision: str = field(default="", repr=False)

    def proxy(self):
        # Re-read the caller's grant only on the last, unsent retry.
        if not self.enabled or self.closed:
            return None
        return self.proxy_url() if callable(self.proxy_url) else self.proxy_url

    def defer(self):
        """The same logical task remains in progress and has no final outcome yet."""
        self.deferred = True


@contextmanager
def scope(key: str, *, enabled=True, proxy_url=None):
    """Wrap the owner's operation inside Metrics.track, including later resumes."""
    from packages.core.agent_metrics import TRACE

    recovery = Recovery(request_key(key), bool(enabled), proxy_url if enabled else None)
    metrics = TRACE.get()
    if metrics is not None:
        metrics[3].recovery = recovery
    token = CURRENT.set(recovery)
    try:
        yield recovery
    finally:
        recovery.closed = True
        CURRENT.reset(token)


def active():
    current = CURRENT.get()
    return current if current and current.enabled and not current.closed else None


class Handshake:
    """Observe HTTP core events; never inspect URLs, headers or stream contents."""

    def __init__(self, deadline, *, route=None, authorize=None):
        self.authorize = authorize
        self.route = route
        self.tunnel = False
        self.deadline = deadline
        self.written = False
        self.timer = None
        self.durations = {}
        self._started = {}

    async def trace(self, name, info):
        # Mark the write conservatively: a failed write may still reach the provider.
        event, _, action = name.rpartition(".")
        phase = event.rpartition(".")[2]
        if phase in ("send_request_headers", "send_request_body") and action == "started":
            # Proxy tunnel establishment does not submit a generation request.
            if getattr(info.get("request"), "method", None) == b"CONNECT":
                self.tunnel = True
            elif not self.written:
                if self.route is not None:
                    from packages.core import ai_egress
                    if ai_egress.route() != self.route:
                        raise GPTFailure("connect")
                if self.authorize is not None and not self.authorize():
                    raise GPTFailure("auth")
                from packages.core.agent_metrics import GUARD
                from packages.core.reasoning_turn import check_allowed
                check_allowed()
                guard = GUARD.get()
                if guard and not guard():
                    from packages.core.agent_store import Stale
                    raise Stale
                self.sent()
        if phase in ("connect_tcp", "start_tls"):
            if action == "started":
                self._started[phase] = time.monotonic()
            elif phase in self._started:
                self.durations[phase] = (time.monotonic() - self._started.pop(phase)) * 1000

    def sent(self):
        if not self.written:
            self.written = True
            if self.timer and not self.timer.expired():
                self.timer.reschedule(None)

    def remaining(self):
        return self.deadline - time.monotonic()

    def attempt_budget(self, failures):
        remaining = self.remaining()
        if remaining <= 0:
            raise GPTFailure("connect")
        if not self.route or not self.route[0] or failures >= len(_TUNNEL_BACKOFF):
            return remaining
        # Budget for all pre-write phases combined, including waiting for CONNECT.
        # Leave four seconds for a final attempt plus jittered backoff.
        left = len(_TUNNEL_BACKOFF) - failures
        reserved = 4 + 1.15 * sum(_TUNNEL_BACKOFF[failures:])
        return min(remaining, max(.1, (remaining - reserved) / left))

    def retry_delay(self, exc, failures):
        if certificate_error(exc):
            raise GPTFailure("certificate") from None
        tunnel_failure = self.tunnel and isinstance(exc, (
            httpx.ProxyError, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError, httpx.TimeoutException
        ))
        if self.written or not (tunnel_failure or isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))):
            raise GPTFailure("timeout" if isinstance(exc, httpx.TimeoutException) else "unknown") from None
        waits = _TUNNEL_BACKOFF if self.route and self.route[0] else BACKOFF
        if failures >= len(waits):
            raise GPTFailure("connect") from None
        delay = waits[failures] * random.uniform(0.85, 1.15)
        if self.remaining() <= delay:
            raise GPTFailure("connect") from None
        return delay
