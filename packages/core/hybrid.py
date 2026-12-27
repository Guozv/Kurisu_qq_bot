"""Opt-in text-only auxiliary inference. Never sends messages or commits model output."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

from packages.core.hybrid_state import HybridStore, NS
from packages.core.link_intent import _PRIVATE_DATA
from packages.core.memory_privacy import redact_private_links, redact_privacy

BUDGET = {"judge": 4, "sticker": 2, "url": 12, "memory": 18, "learning": 25, "history": 15}
BACKGROUND = {"memory", "history", "learning"}
# Strip contact data before truncating text. Do not send any URLs, files or raw segment objects.
_CONTACT = re.compile(
    r"(?i)(?:https?://|www\.)[^\s<>]+|[\w.+-]+@[\w.-]+\.[a-z]{2,}|"
    r"(?:\+?\d[\s().-]*){7,}|(?:qq|群号|账号|微信号?)\s*[:：=]?\s*[\w.-]+|"
    r"\[CQ:[^\]]*\]|@[^\s，。！？,;:]+"
)
_CREDENTIAL = re.compile(
    r"(?i)(?:bearer\s+\S+|(?:api[_ -]?key|token|password|passwd|secret|cookie|sessionid|"
    r"验证码|密码|口令|授权码|私钥|密钥|身份证|住址|收货地址)\s*[:：=是为]?\s*\S+|"
    r"(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)[\w-]+|-----BEGIN .*PRIVATE KEY)"
)


class UnsafePayload(ValueError):
    pass


class Revoked(Exception):
    """Do not fall back or commit a stale result after a permission change."""


class RemoteError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class Privacy:
    def __init__(self, db, settings, gid):
        members = db.get_state("group_profiles", str(gid), {}).get("members", {})
        self.ids = {gid, settings.bot_qq, settings.owner_qq}
        self.names = set()
        self._names = None
        directory = db.get_state("admin_workspace", f"{settings.bot_qq}:members:{gid}", {})
        for row in directory.get("items", []):
            self.add(row.get("id"), row.get("name"), row.get("nickname"), row.get("card"))
        for uid, profile in members.items():
            self.add(uid, profile.get("nickname"), profile.get("card"), *profile.get("aliases", []))

    def add(self, uid, *names):
        if uid:
            self.ids.add(uid)
        self._names = None
        self.names.update(s.strip() for s in names if isinstance(s, str) and s.strip())

    def text(self, value, limit=2000):
        if not isinstance(value, str):
            raise UnsafePayload()
        value = redact_private_links(value)
        if _CREDENTIAL.search(value):
            raise UnsafePayload()
        value = _CONTACT.sub(" ", _PRIVATE_DATA.sub(" ", value))
        if self.names and self._names is None:
            self._names = re.compile(
                "|".join(map(re.escape, sorted(self.names, key=len, reverse=True))), re.I
            )
        if self._names:
            value = self._names.sub("某成员", value)
        # Do not compile one pattern per group member for every line in a batch.
        value = re.sub(r"\d+", lambda m: "" if m[0] in self.ids or int(m[0]) in self.ids else m[0], value)
        return redact_privacy(value, limit=limit)

    def required(self, value, limit=2000):
        text = self.text(value, limit)
        if not text:
            raise UnsafePayload()
        return text


@dataclass
class LocalCall:
    system: str
    payload: dict
    max_tokens: int
    decode: Callable[[str], Any]
    temperature: float = 0.1

    def messages(self):
        data = json.dumps(self.payload, ensure_ascii=False, allow_nan=False)
        if len(data) > 48000 or _PRIVATE_DATA.search(data) or _CREDENTIAL.search(data):
            raise UnsafePayload()
        return [{"role": "system", "content": self.system}, {"role": "user", "content": data}]


def json_object(raw):
    value = json.loads(raw.strip().removeprefix("\x60\x60\x60json").removesuffix("\x60\x60\x60"))
    if not isinstance(value, dict):
        raise ValueError("expected object")
    return value


class AuxiliaryClient:
    def __init__(self, settings, transport=None):
        self.settings, self.transport = settings, transport
        self.client = None
        self.url = getattr(settings, "local_llm_base_url", "").strip().rstrip("/")
        self.model = getattr(settings, "local_llm_model", "").strip()
        self.key = getattr(settings, "local_llm_api_key", None)

    @property
    def configured(self):
        try:
            url = httpx.URL(self.url)
            return bool(
                self.model
                and self.key
                and self.key.get_secret_value().strip()
                and url.scheme == "https"
                and url.host
                and not url.userinfo
                and not url.query
                and not url.fragment
                and url.path.endswith("/v1")
            )
        except (ValueError, httpx.InvalidURL):
            return False

    async def close(self):
        if self.client:
            await self.client.aclose()
            self.client = None

    async def request(self, messages=None, *, max_tokens=16, temperature=0.1):
        if not self.configured:
            raise RemoteError("unconfigured")
        if self.client is None:
            self.client = httpx.AsyncClient(
                base_url=self.url + "/",
                transport=self.transport,
                follow_redirects=False,
                trust_env=False,
                timeout=httpx.Timeout(30, connect=self.settings.local_llm_connect_timeout),
                limits=httpx.Limits(max_connections=self.settings.local_llm_max_concurrency),
            )
        body = (
            None
            if messages is None
            else {
                "model": self.model,
                "messages": messages,
                "stream": False,
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
        )
        headers = {"Authorization": "Bearer " + self.key.get_secret_value().strip()}
        async with self.client.stream(
            "POST" if body else "GET", "chat/completions" if body else "models", json=body, headers=headers
        ) as response:
            status = response.status_code
            if status in (401, 403):
                raise RemoteError("auth")
            if status == 429:
                raise RemoteError("rate_limit")
            if status == 404:
                raise RemoteError("model")
            if status >= 500:
                raise RemoteError("server")
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                if len(raw) + len(chunk) > 512 * 1024:
                    raise RemoteError("invalid")
                raw.extend(chunk)
            if status != 200:
                if (
                    b"model_not_found" in raw
                    or b"model_not_loaded" in raw
                    or b"model not found" in raw.lower()
                ):
                    raise RemoteError("model")
                raise RemoteError("http")
            data = json.loads(raw)
        if not body:
            if not any(m.get("id") == self.model for m in data["data"]):
                raise RemoteError("model")
            return "", None
        choice = data["choices"][0]
        content = choice["message"]["content"]
        if (
            choice.get("finish_reason") not in ("stop", None)
            or choice["message"].get("tool_calls")
            or not isinstance(content, str)
            or not content.strip()
            or len(content) > 32000
        ):
            raise RemoteError("invalid")
        usage = data.get("usage") or {}
        values = usage.get("prompt_tokens"), usage.get("completion_tokens")
        return content.strip(), values if all(type(n) is int and n >= 0 for n in values) else None


class AuxiliaryModelRouter:
    def __init__(self, settings, db, *, transport=None, clock=time.time, mono=time.monotonic):
        self.settings, self.db, self.clock, self.mono = settings, db, clock, mono
        self.store = HybridStore(settings, db, clock=clock)
        self.local = AuxiliaryClient(settings, transport)
        self.failures = self.active = 0
        self.paused_until = self.last_success = self.last_error_at = 0
        self.last_foreground = -float("inf")
        self.blocked = self.last_error = ""
        self.last_ms = None
        self._published = None

    def snapshot(self):
        return {
            "available": getattr(self.settings, "hybrid_enabled", False),
            "configured": self.local.configured,
            "model": self.local.model,
            "key_present": bool(self.local.key and self.local.key.get_secret_value().strip()),
            "active": self.active,
            "last_ms": self.last_ms,
            "last_success": self.last_success,
            "last_error": self.last_error,
            "last_error_at": self.last_error_at,
            "blocked": self.blocked,
            "paused_until": self.paused_until,
        }

    def flush(self):
        self.store.flush()
        snapshot = self.snapshot()
        if snapshot != self._published:
            self.db.set_state(NS, self.store.bot + ":runtime", snapshot)
            self._published = snapshot

    async def close(self):
        try:
            self.flush()
        finally:
            await self.local.close()

    def resume(self):
        self.blocked, self.failures, self.paused_until = "", 0, 0
        self.flush()

    def _bypass(self, task):
        if not self.local.configured:
            return "unconfigured"
        if self.blocked:
            return self.blocked
        if self.clock() < self.paused_until:
            return "paused"
        if self.active >= self.settings.local_llm_max_concurrency or (self.paused_until and self.active):
            return "busy"
        if task in BACKGROUND and self.mono() - self.last_foreground < 5:
            return "foreground"
        return ""

    def _outcome(self, reason, elapsed):
        self.last_ms = round(elapsed * 1000)
        now = self.clock()
        if not reason:
            self.last_success = now
            self.failures = self.paused_until = 0
            return
        self.last_error, self.last_error_at = reason, now
        if reason in {"auth", "model"}:
            self.blocked = reason
        if reason in {"network", "timeout", "server"}:
            self.failures += 1
            if self.failures >= 3:
                self.paused_until = now + 60
        else:
            self.failures = 0
            self.paused_until = now + 5 if reason == "rate_limit" else 0

    async def _request(self, task, call, messages):
        # No wait queue. The check and reservation happen on the qqbot loop without yielding.
        self.active += 1
        start = self.mono()
        reason, result, usage = "", None, None
        try:
            async with asyncio.timeout(BUDGET.get(task, 12)):
                raw, usage = await self.local.request(
                    messages, max_tokens=call.max_tokens, temperature=call.temperature
                )
                if (
                    _PRIVATE_DATA.search(raw)
                    or _CREDENTIAL.search(raw)
                    or self.local.key.get_secret_value().strip() in raw
                ):
                    raise RemoteError("invalid")
                result = call.decode(raw)
                if result is None:
                    raise RemoteError("invalid")
        except RemoteError as exc:
            reason = exc.code
        except (TimeoutError, httpx.TimeoutException):
            reason = "timeout"
        except httpx.HTTPError:
            reason = "network"
        except Exception:
            # Never log exception details: parsers/transports may include credentials or source material.
            reason = "invalid"
        finally:
            self.active -= 1
        elapsed = self.mono() - start
        self._outcome(reason, elapsed)
        return result, reason, elapsed, usage

    async def probe(self, inference=False):
        if not self.settings.hybrid_enabled or not self.local.configured:
            return "unconfigured"
        if self.active:
            return "busy"
        call = LocalCall("Reply with just OK.", {"ping": "OK"}, 32, lambda text: text == "OK" or None)
        if not inference:
            call.decode = lambda _: True
        _, reason, _, _ = await self._request("probe", call, call.messages() if inference else None)
        if not reason:
            self.blocked = ""
        self.flush()
        return reason

    async def run(self, gid, task, original, prepare, allowed, *, backend="deepseek"):
        ticket = self.store.ticket(gid, task)
        if ticket is None:
            return await original()

        def current():
            return self.store.ticket(gid, task) == ticket and allowed()

        if not allowed():
            raise Revoked()
        if task not in BACKGROUND:
            self.last_foreground = self.mono()
        reason = self._bypass(task)
        elapsed = usage = None
        if not reason:
            try:
                call = prepare(Privacy(self.db, self.settings, gid))
                messages = call.messages()
            except Exception:
                reason = "privacy"
        if not reason:
            if not current():
                raise Revoked()
            result, reason, elapsed, usage = await self._request(task, call, messages)
        if not current():
            raise Revoked()
        self.store.record(
            gid, task, elapsed=elapsed, reason=reason, usage=usage, fallback=backend if reason else ""
        )
        if not reason:
            return result
        result = await original()
        if not current():
            raise Revoked()
        return result


async def auxiliary(router, gid, task, original, prepare, allowed, *, backend="deepseek"):
    if not router or not gid or not getattr(router.settings, "hybrid_enabled", False):
        return await original()
    return await router.run(gid, task, original, prepare, allowed, backend=backend)
