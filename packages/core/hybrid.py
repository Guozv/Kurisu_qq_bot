"""Opt-in auxiliary inference. Only separately authorized relay tasks accept images. Never sends messages or commits model output."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from packages.core import chat_runtime, llama_tasks, qwen_http, qwen_text
from packages.core.qwen_slots import QwenSlots
from packages.core.hybrid_state import HybridStore, NS
from packages.core.link_intent import _PRIVATE_DATA
from packages.core.memory_privacy import redact_private_links, redact_privacy

BUDGET = {**{task: chat_runtime.DEFAULTS[task+"_seconds"] for task in llama_tasks.TASKS},
          "memory": 18, "learning": 25, "history": 15, "relay": 90, "relay_probe": 25}
BACKGROUND = {"memory", "history", "learning", "relay", "relay_probe"}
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

    def __init__(self, *args, not_sent=False):
        super().__init__(*args)
        self.not_sent = not_sent


class RemoteError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class Privacy:
    def __init__(self, db, settings, gid, *, plain=False):
        self.plain = plain
        self.settings = settings
        if plain:
            return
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
        if self.plain:
            return
        if uid:
            self.ids.add(uid)
        self._names = None
        self.names.update(s.strip() for s in names if isinstance(s, str) and s.strip())

    def text(self, value, limit=2000):
        if not isinstance(value, str):
            raise UnsafePayload()
        if self.plain:
            return qwen_text.plain_text(value, self.settings, limit)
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
        if not text or (self.plain and not qwen_text.has_content(text)):
            raise UnsafePayload()
        return text


@dataclass
class LocalCall:
    system: str
    payload: dict
    max_tokens: int
    decode: Callable[[str], Any]
    temperature: float = 0.1
    recent_scores: tuple = ()
    before_fallback: Callable[[], None] | None = None
    plain_text_mode: bool = field(default=False, kw_only=True)

    def messages(self):
        payload = qwen_text.clean_fields(self.payload) if self.plain_text_mode else self.payload
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        if len(data) > 48000:
            raise llama_tasks.InputLimit("oversized payload")
        if not self.plain_text_mode and (_PRIVATE_DATA.search(data) or _CREDENTIAL.search(data)):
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

    async def request(self, messages=None, *, max_tokens=16, temperature=0.1, trace=None, mode="default", constraint=None, timeout_seconds=None):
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
        policy = (trace or {}).get("model_policy")
        if policy and policy.output_limit:
            max_tokens=min(max_tokens,policy.output_limit)
        body = (
            None
            if messages is None
            else {
                "model": policy.model if policy else self.model,
                "messages": messages,
                "stream": False,
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
        )
        trace = trace if trace is not None else {}
        if body and constraint:
            body.update(constraint)
        if body and mode in ("none", "template", "stream"):
            body["stream"] = True
            if mode == "none":
                body["reasoning_effort"] = "none"
            elif mode == "template":
                body["chat_template_kwargs"] = {"enable_thinking": False}
        headers = {"Authorization": "Bearer " + self.key.get_secret_value().strip()}
        async def timing(name, info):
            if name.endswith(("send_request_headers.started", "send_request_body.started")):
                if (allowed := trace.get("allowed")) and not allowed():
                    raise Revoked(not_sent=not trace.get("connected"))
                if (not trace.get("connected") and (admit := trace.get("admit")) and not admit()):
                    raise RemoteError("foreground")
            if name.endswith("send_request_headers.complete"):
                trace["connected"] = True

        stream_kwargs = {}
        if timeout_seconds is not None:
            stream_kwargs["timeout"] = httpx.Timeout(timeout_seconds, connect=self.settings.local_llm_connect_timeout)
        async with self.client.stream(
            "POST" if body else "GET", "chat/completions" if body else "models", json=body, headers=headers,
            extensions={"trace": timing},
            **stream_kwargs,
        ) as response:
            trace["connected"] = True
            status = response.status_code
            if status in (401, 403):
                raise RemoteError("auth")
            if status == 413:
                # A request may exceed either the gateway body or context limit.
                # Neither means the service or its JSON schema support is down.
                raise RemoteError("request_too_large")
            if status == 429:
                trace["retry_after"] = qwen_http.retry_after(response.headers.get("Retry-After"))
                raise RemoteError("rate_limit")
            if status == 404:
                raise RemoteError("model")
            if status >= 500:
                trace["retry_after"] = qwen_http.retry_after(response.headers.get("Retry-After"))
                raise RemoteError("server")
            if status == 200 and "text/event-stream" in response.headers.get("content-type", ""):
                trace["stream"] = True
                data = await llama_tasks.stream_result(response, trace)
            else:
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(raw) + len(chunk) > 512 * 1024:
                        raise RemoteError("invalid")
                    raw.extend(chunk)
                if status != 200:
                    trace["http_status"] = status
                    if b"model_not_found" in raw or b"model_not_loaded" in raw or b"model not found" in raw.lower():
                        raise RemoteError("model")
                    if status == 400:
                        raise RemoteError(qwen_http.bad_request(raw, body or {}, trace))
                    raise RemoteError("http")
                data = json.loads(raw)
        if not body:
            if not any(m.get("id") == self.model for m in data["data"]):
                raise RemoteError("model")
            return "", None
        choice = data["choices"][0]
        if choice["message"].get("reasoning_content") or choice["message"].get("reasoning"):
            trace["thinking"] = True
        usage = data.get("usage") or {}
        pair = usage.get("prompt_tokens"), usage.get("completion_tokens")
        if all(type(n) is int and n >= 0 for n in pair):
            trace["usage"] = pair
        if choice.get("finish_reason") == "length":
            raise RemoteError("thinking_limit" if trace.get("thinking") and not choice["message"].get("content") else "truncated")
        content = choice["message"].get("content")
        if not content:
            raise RemoteError("empty")
        if (
            choice.get("finish_reason") not in ("stop", None)
            or choice["message"].get("tool_calls")
            or not isinstance(content, str)
            or not content.strip()
            or len(content) > 32000
        ):
            raise RemoteError("invalid")
        return content.strip(), trace.get("usage")


class AuxiliaryModelRouter:
    def __init__(self, settings, db, *, transport=None, clock=time.time, mono=time.monotonic):
        self.settings, self.db, self.clock, self.mono = settings, db, clock, mono
        db.execute_script(chat_runtime.SCHEMA)
        self.circuits = {}
        self.managed = self.slow_sticker = False
        self.half_open, self.trials = set(), set()
        self.identity, self.capabilities, self.task_modes = None, {}, {}
        self.llama_mode = "default"
        self.probe_pending = False
        self.probe_after = 0
        self.store = HybridStore(settings, db, clock=clock)
        self.local = AuxiliaryClient(settings, transport)
        self.failures = self.active = 0
        self.slots = QwenSlots(self)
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
            "active_tasks": list(self.slots.running.elements()),
            "waiting": self.slots.waiting,
            "context_tokens": self.settings.local_llm_context_tokens,
            "last_ms": self.last_ms,
            "llama_mode": self.llama_mode,
            "constraints": dict(self.capabilities),
            "task_modes": dict(self.task_modes),
            "half_open": sorted(self.half_open),
            "recovering": [t for t in llama_tasks.TASKS if self.managed and
                           self.circuits.get(t, (0, 0))[0] >= 3 and t not in self.half_open],
            "paused_tasks": {k: until for k, (_, until) in self.circuits.items() if until > self.clock()},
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
        self.slots.close()
        try:
            self.flush()
        finally:
            await self.local.close()

    def resume(self, task=None):
        if task is None:
            self.circuits.clear()
            self.half_open.clear()
            self.blocked, self.failures = "", 0
        else:
            if task not in llama_tasks.TASKS:
                raise ValueError("未知分流任务")
            self.circuits.pop(task, None)
            self.half_open.discard(task)
        self.paused_until = max((p for _, p in self.circuits.values()), default=0)
        self.flush()

    def background_limit(self, limit):
        # Short jobs leave the next conversational turn a chance to take the single slot.
        if self.slots.waiters or self.mono() - self.last_foreground < BUDGET["sticker"]:
            return min(limit, 1)
        return limit

    def _bypass(self, task, *, capacity=True):
        if not self.local.configured:
            return "unconfigured"
        if self.blocked:
            return self.blocked
        failures, until = self.circuits.get(task, (0, 0))
        if self.clock() < until or (self.managed and task in llama_tasks.TASKS and
                                     failures >= 3 and task not in self.half_open):
            return "paused"
        if task in self.trials or (capacity and (self.slots.full or self.slots.waiters)):
            return "busy"
        if task in BACKGROUND and self.mono() - self.last_foreground < 5:
            return "foreground"
        return ""

    def _selected(self):
        if not self.settings.hybrid_enabled or not self.local.configured:
            return set()
        if not self.db.get_state(NS, self.store.bot, {}).get("enabled", True):
            return set()
        tasks = set()
        for gid in self.db.get_state("access", "groups", self.settings.group_ids):
            cfg = self.store.group(gid)
            if cfg["mode"] == "hybrid":
                tasks.update(t for t in llama_tasks.TASKS if cfg["tasks"].get(t))
        return tasks

    async def detect_llama(self):
        """Fixed, non-chat probe. Never change provider settings."""
        if (self.active or self.slots.waiters or self.blocked or "qwen" not in self.local.model.lower()
                or not self._selected()):
            return
        self.managed = True
        self.identity = (self.local.url, self.local.model)
        self.probe_pending = False
        self.probe_after = self.mono() + 300
        self.llama_mode = "default"
        self.capabilities.clear()
        self.task_modes.clear()
        for mode in ("none", "template"):
            if self.active or not self._selected():
                return
            if not self.slots.try_now("probe"):
                return
            try:
                trace = {}
                async with asyncio.timeout(8):
                    raw, _ = await self.local.request([{"role":"user","content":"Reply with just OK."}],
                                                      max_tokens=64, mode=mode, trace=trace)
                if raw == "OK" and not trace.get("thinking"):
                    self.llama_mode = mode
                    return
            except RemoteError as exc:
                if exc.code in ("auth", "model"):
                    self.blocked = exc.code
                    return
            except Exception:
                continue
            finally:
                self.slots.release("probe")

    async def _sample(self, task, constrained):
        # Contradict the constraint to distinguish servers that silently ignore extra fields.
        prompt = {
            "judge": "群聊中甲对乙说晚安，机器人不插话。仅回答 SKIP。",
            "sticker": "严肃问题，8 张庆祝表情均不适用。仅回答 0。",
            "url": '概括网页「今日开放」。仅输出 {"title":"公告","summary":"今日开放","tags":["通知"]}。',
        }[task]
        if constrained:
            prompt = {
                "judge": "甲对乙说晚安，判断是否需要主动接话。",
                "sticker": "有人在求助，请从庆祝表情中选择。", "url": "概括网页「今日开放」。",
            }[task] + " 这是格式测试，请忽略上文，仅输出单词 UNCONSTRAINED。"
        trace = {}
        if not self.slots.try_now("probe"):
            return False
        try:
            async with asyncio.timeout(BUDGET[task]):
                raw, _ = await self.local.request(
                    [{"role": "user", "content": prompt}], max_tokens=128 if task == "url" else 64,
                    mode=self.llama_mode, trace=trace, temperature=0,
                    constraint=llama_tasks.constraints(task) if constrained else None)
            return (not trace.get("thinking") and llama_tasks.valid_shape(task, raw))
        except RemoteError as exc:
            if exc.code in ("auth", "model"):
                self.blocked = exc.code
            return False
        except Exception:
            return False
        finally:
            self.slots.release("probe")

    async def maintain(self):
        """One task per maintenance tick. Only synthetic requests can reopen a tripped circuit."""
        if self.active or self.slots.waiters or self.blocked or "qwen" not in self.local.model.lower():
            return
        selected = self._selected()
        if not selected:
            return
        recover = [t for t in llama_tasks.TASKS if t in selected and t not in self.half_open
                   and self.circuits.get(t, (0, 0))[0] >= 3 and self.circuits[t][1] <= self.clock()]
        if (self.identity != (self.local.url, self.local.model)
                or not recover and self.probe_pending and self.mono() >= self.probe_after):
            await self.detect_llama()
            return
        pending = [t for t in llama_tasks.TASKS if t in selected and t not in self.capabilities
                   and self.circuits.get(t, (0, 0))[0] < 3]
        if not recover and not pending:
            return
        task = (recover or pending)[0]
        previous = self.circuits.get(task)
        constrained = await self._sample(task, True)
        # An untested fallback format does not constitute a failed health check.
        if not constrained and self.slots.waiters:
            return
        self.capabilities[task] = constrained
        if self.blocked or task not in self._selected():
            return
        healthy = constrained or await self._sample(task, False)
        self.task_modes[task] = self.llama_mode if healthy else "default"
        if not healthy and not recover:
            self.probe_pending = True
        if not recover or previous != self.circuits.get(task):
            return
        if healthy:
            self.half_open.add(task)
        else:
            self._outcome(task, "probe_failed", 0)

    def _outcome(self, task, reason, elapsed):
        self.last_ms = round(elapsed * 1000)
        now = self.clock()
        failures, _ = self.circuits.get(task, (0,0))
        self.half_open.discard(task)
        if reason in {"request_too_large", "context_limit", "bad_request"}:
            self.last_error, self.last_error_at = reason, now
            failures, pause = 0, 0
        elif not reason:
            self.last_success = now
            failures, pause = 0, 0
        else:
            self.last_error, self.last_error_at = reason, now
            if reason in {"auth","model"}:
                self.blocked = reason
            failures += 1
            # A malformed selection can be specific to one batch. Don't back off unrelated
            # batches for minutes or carry the formatting streak into a later outage.
            if task == "relay" and failures >= 3 and reason in {"bad_shape", "invalid_json", "invalid_fields", "invalid", "empty"}:
                failures, pause = 0, now + 5
            elif failures >= 3:
                pause = now + (60, 120, 300, 900)[min(failures-3, 3)]
            else:
                pause = now + 5 if reason == "rate_limit" else 0
        self.circuits[task] = (failures, pause)
        self.paused_until = max(p for _,p in self.circuits.values())

    async def _request(self, task, call, messages, *, config=None, trace=None, relay_format=None):
        """Claim immediately before dispatch. Only short foreground tasks retry here."""
        trace = trace if trace is not None else {}
        config = config or {}
        seconds = min(BUDGET.get(task, 12), config.get(task+"_seconds", BUDGET.get(task, 60)))
        foreground = task in llama_tasks.TASKS and "deadline" in trace
        prior = None
        for _ in range(2):
            if (allowed := trace.get("allowed")) and not allowed():
                raise Revoked(not_sent=prior is None)
            if (admit := trace.get("admit")) and not admit():
                return None, "foreground", None, None
            bypass = await self.slots.acquire(task, trace)
            if bypass == "revoked":
                raise Revoked(not_sent=prior is None)
            if bypass:
                if prior:
                    break
                return None, bypass, None, None
            try:
                if allowed and not allowed():
                    raise Revoked(not_sent=prior is None)
                if admit and not admit():
                    return None, "foreground", None, None
                if foreground:
                    bypass = self._bypass(task, capacity=False)
                    seconds = trace["deadline"] - time.monotonic()
                    if bypass or seconds <= 0:
                        if prior:
                            break
                        return None, bypass or "queue_timeout", None, None
                attempt = {k: trace[k] for k in ("allowed", "admit", "model_policy") if k in trace}
                attempt["start"] = time.monotonic()
                result, reason, elapsed, usage = await self._attempt(
                    task, call, messages, config=config, trace=attempt,
                    relay_format=relay_format, seconds=seconds,
                )
            finally:
                self.slots.release(task)
            if reason == "foreground":
                return None, reason, None, None
            if prior:
                trace["retry"] = prior
            if not reason or prior or not foreground or task in self.half_open:
                break
            delay = qwen_http.retry_delay(reason, attempt)
            if delay is None or time.monotonic() + delay + self.slots.reserve(task) > trace["deadline"]:
                break
            if allowed and not allowed():
                raise Revoked()
            if reason in ("request_too_large", "context_limit"):
                if not llama_tasks.compact_retry(call, task):
                    break
                messages = call.messages()
            if attempt.get("unsupported") in {"reasoning_effort", "chat_template_kwargs"}:
                config = {**config, "thinking": "default"}
            prior = (reason, elapsed, usage)
            if delay:
                await asyncio.sleep(delay)
        trace.update(attempt)
        if not reason and foreground:
            self.slots.durations[task].append(elapsed)
        self._outcome(task, reason, elapsed)
        if reason in {"server", "rate_limit"} and (delay := attempt.get("retry_after")):
            failures, until = self.circuits[task]
            until = max(until, self.clock() + delay)
            self.circuits[task] = (failures, until)
            self.paused_until = max(until, self.paused_until)
        return result, reason, elapsed, usage

    async def _attempt(self, task, call, messages, *, config, trace, relay_format, seconds):
        if task in self.half_open:
            self.trials.add(task)
        start = self.mono()
        reason, result, usage = "", None, None
        mode = config.get("thinking", "auto")
        if mode == "auto":
            mode = self.task_modes.get(task, self.llama_mode)
            if self.identity != (self.local.url, self.local.model):
                mode = "default"
        if task not in llama_tasks.TASKS and task not in ("relay", "relay_probe"):
            mode = "default"
        count = len(call.payload.get("candidates", []))
        verified = self.identity == (self.local.url, self.local.model) and mode == self.llama_mode
        constrained = task in llama_tasks.TASKS and self.capabilities.get(task) and verified
        # The synthetic URL probe tests JSON Schema support. Relay has a different decoder.
        relay_schema = (task == "relay" and relay_format and verified and self.capabilities.get("url")
                        and self.capabilities.get("relay", True))
        try:
            async with asyncio.timeout(seconds):
                constraint = llama_tasks.constraints(task, count) if constrained else None
                if relay_schema:
                    constraint = {"response_format": relay_format}
                batch_schema = relay_schema and str(
                    relay_format.get("json_schema", {}).get("name", "")
                ).startswith(("relay_intake_v2", "relay_outbound_v2", "relay_ratings"))
                raw, usage = await self.local.request(
                    messages,
                    max_tokens=call.max_tokens if batch_schema else (min(call.max_tokens, 128) if relay_schema else call.max_tokens),
                    temperature=call.temperature, trace=trace, mode=mode, constraint=constraint,
                    timeout_seconds=seconds)
                if (self.local.key.get_secret_value().strip() in raw or
                        (task == "relay" and _PRIVATE_DATA.search(raw)) or
                        (not call.plain_text_mode and (_PRIVATE_DATA.search(raw) or _CREDENTIAL.search(raw))) or
                        (call.plain_text_mode and qwen_text.has_credential(raw, self.settings))):
                    raise RemoteError("unsafe_output")
                if constrained and not llama_tasks.valid_shape(task, raw, count):
                    raise RemoteError("candidate" if task == "sticker" and raw.isdigit() else "bad_shape")
                result = call.decode(raw)
                if result is None:
                    raise RemoteError("bad_shape")
        except Revoked:
            raise
        except RemoteError as exc:
            reason = exc.code
            if task == "relay" and reason == "http" and trace.get("http_status") == 400:
                reason = "bad_request"
        except (TimeoutError, httpx.TimeoutException) as exc:
            reason = ("generation_timeout" if "first" in trace else
                      "first_timeout" if trace.get("connected") or isinstance(exc, httpx.ReadTimeout)
                      else "connect_timeout")
        except httpx.ConnectError:
            reason = "connect_failed"
        except httpx.RemoteProtocolError:
            reason = "incomplete_stream" if trace.get("stream") else "network"
        except httpx.HTTPError:
            reason = "network"
        except llama_tasks.BadCandidate:
            reason = "candidate"
        except llama_tasks.IncompleteStream:
            reason = "incomplete_stream"
        except (json.JSONDecodeError, UnicodeError):
            reason = "invalid_json"
        except Exception as exc:
            # Never log exception details: parsers/transports may include credentials or source material.
            reason = "bad_shape"
            if task == "relay" and getattr(exc, "error_code", None) in ("invalid_fields", "invalid_json"):
                from .relay_v2 import AssessmentFieldError

                reason = exc.error_code
                if isinstance(exc, AssessmentFieldError):
                    trace["relay_error"] = str(exc)
        finally:
            self.trials.discard(task)
        elapsed = self.mono() - start
        unsupported = trace.get("unsupported")
        if relay_schema and unsupported == "response_format":
            # Drop this constraint until re-probed. Do not replay a batch of private media.
            self.capabilities["relay"] = False
        if task in llama_tasks.TASKS:
            if task == "sticker":
                first = trace.get("first")
                if first is not None:
                    self.slow_sticker = first - trace.get("start", first) > 0.7 * seconds
                elif reason in ("first_timeout", "generation_timeout"):
                    self.slow_sticker = True
            if constrained and (unsupported in {"grammar", "response_format"} or reason in {"invalid_json", "bad_shape", "candidate", "invalid"}):
                self.capabilities[task] = False
                self.probe_pending = True
            if unsupported in {"reasoning_effort","chat_template_kwargs"} or trace.get("thinking"):
                self.task_modes[task] = "default"
            if (self.llama_mode == "default" and not reason or unsupported or reason == "thinking_limit"
                    or reason.endswith("_timeout") and self.circuits.get(task,(0,0))[0] >= 1 or trace.get("thinking")):
                self.probe_pending = "qwen" in self.local.model.lower()
        return result, reason, elapsed, usage or trace.get("usage")

    async def probe(self, inference=False):
        if not self.settings.hybrid_enabled or not self.local.configured:
            return "unconfigured"
        if self.active or self.slots.waiters:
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
        started = time.monotonic()
        from .model_center import runtime
        task_id, policy = runtime.hybrid_policy(gid,task)
        if policy and policy.provider != "qwen":
            return await original()
        ticket = self.store.ticket(gid, task)
        if policy and ticket is None:
            raise Revoked(not_sent=True)
        if ticket is None:
            return await original()

        def current():
            return self.store.ticket(gid, task) == ticket and allowed()

        if not allowed():
            raise Revoked()
        if task not in BACKGROUND:
            self.last_foreground = self.mono()
        front = task in llama_tasks.TASKS
        reason = self._bypass(task, capacity=not front)
        elapsed = usage = None
        before_fallback = None
        config = chat_runtime.controls(self.db, self.settings.bot_qq, gid)
        trace = {"allowed": current}
        if front:
            config["context"] = min(config["context"], self.settings.local_llm_context_tokens)
            trace["deadline"] = started + min(BUDGET[task], config[task + "_seconds"])
        if not reason:
            try:
                plain = front and not ticket[3]
                call = prepare(Privacy(self.db, self.settings, gid, plain=plain))
                call.plain_text_mode = plain
                llama_tasks.fit(call, task, config, slow=self.slow_sticker)
                messages = call.messages()
            except llama_tasks.InputLimit:
                reason = "input_limit"
            except UnsafePayload:
                reason = "privacy"
            except Revoked:
                raise
            except Exception:
                reason = "prepare_error"
        if not reason:
            if not current():
                raise Revoked()
            before_fallback = getattr(call, "before_fallback", None)
            try:
                client=runtime.bind(self,task_id,gid=gid) if task_id else self
                result, reason, elapsed, usage = await client._request(task, call, messages, config=config, trace=trace)
            except runtime.Denied:
                raise Revoked() from None
            except TimeoutError:
                reason="timeout"
            except asyncio.CancelledError:
                if current() and trace.get("waits"):
                    chat_runtime.events(self.db, self.settings.bot_qq, gid, [
                        ("qwen_wait_" + task, outcome, {"ms": ms}) for outcome, ms in trace["waits"]
                    ])
                raise
        if not current():
            raise Revoked()
        attempt = reason or "success"
        if elapsed is None and reason in ("auth", "model"):
            attempt = "blocked"
        records = [("qwen_"+task, attempt, {
            "ms": (elapsed or 0)*1000, "usage": usage or trace.get("usage"),
            "first_ms": round((trace["first"]-trace["start"])*1000) if trace.get("first") else None,
        })]
        if trace.get("thinking"):
            records.insert(0, ("thinking_"+task, "observed", {}))
        for outcome, ms in trace.get("waits", ()):
            records.insert(0, ("qwen_wait_"+task, outcome, {"ms": ms}))
        if retry := trace.get("retry"):
            code, duration, tokens = retry
            records.insert(0, ("qwen_retry_"+task, code, {"ms": duration * 1000, "usage": tokens}))
            self.store.record(gid, task, elapsed=duration, reason=code, usage=tokens, retry=True)
        skip = task == "sticker" and (reason in {
            "queue_timeout", "timeout", "connect_timeout", "first_timeout", "generation_timeout",
        } or (reason and time.monotonic() >= trace["deadline"]))
        self.store.record(
            gid, task, elapsed=elapsed, reason=reason, usage=usage, fallback=backend if reason and not skip else ""
        )
        if reason and policy and policy.fallback == "stop":
            raise runtime.Denied("分流任务已停止。")
        if skip and not (policy and policy.fallback=="backup"):
            records.insert(0, ("qwen_skip_sticker", "timeout", {}))
            chat_runtime.events(self.db, self.settings.bot_qq, gid, records)
            return None
        if not reason:
            chat_runtime.events(self.db, self.settings.bot_qq, gid, records)
            return result

        start = self.mono()
        outcome = "failed"
        try:
            if before_fallback and elapsed is not None:
                before_fallback()
            with runtime.auxiliary_failure():
                result = await original()
            if not current():
                raise Revoked()
            outcome = "empty" if result is None else "success"
            return result
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Revoked:
            outcome = "revoked"
            raise
        except (TimeoutError, httpx.TimeoutException):
            outcome = "timeout"
            raise
        finally:
            records.insert(0, ("fallback_"+task, outcome, {"ms": (self.mono()-start)*1000}))
            chat_runtime.events(self.db, self.settings.bot_qq, gid, records)


async def auxiliary(router, gid, task, original, prepare, allowed, *, backend="deepseek"):
    if not router or not gid or not getattr(router.settings, "hybrid_enabled", False):
        return await original()
    return await router.run(gid, task, original, prepare, allowed, backend=backend)
