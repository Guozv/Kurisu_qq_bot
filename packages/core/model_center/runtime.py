"""Bind logical operations at their existing dispatch boundaries, before any tool runs."""

from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import replace
from functools import wraps
import hashlib
import time
from typing import Protocol

import httpx

from packages.core.llm_errors import LLMUnavailable

from . import changes, meter, pins, policy
from .qoder import QoderClient
from .routing import Snapshot, ModelPolicy, packed
from .tasks import TASKS


class ModelProvider(Protocol):
    @property
    def configured(self) -> bool: ...
    async def complete(self, messages, **params) -> str: ...
    async def complete_message(self, messages, **params) -> dict: ...


_active = ContextVar("model_router", default=None)
_turn = ContextVar("model_turn", default=None)
_attempt = ContextVar("model_attempt", default=None)
_one_shot = ContextVar("model_command", default=False)
_primary_failed = ContextVar("model_primary_failed", default=False)
_HYBRID = {s.default.split(".")[1]: s.id for s in TASKS.values() if s.default.startswith("hybrid.")}
_CHAT = {"chat.direct", "chat.automatic", "chat.post", "chat.vision", "chat.tools"}


class Denied(LLMUnavailable):
    """A changed grant must not trigger a second dispatch."""


def router_for(client=None):
    rt = _active.get()
    if rt is None and client is not None:
        rt = getattr(client, "_kurisu_models", None)
    return rt if isinstance(rt, ModelRouter) else None


class ModelRouter:
    def __init__(self, settings, db, *, app=None, original=None, qoder=None):
        self.s, self.db, self.app = settings, db, app
        self.bot = settings.bot_qq
        self.original = original
        self.qoder = qoder or QoderClient()

    def install(self):
        """Background workers inherit this context when the process starts."""
        _active.set(self)

    @contextmanager
    def activate(self, *, once=False, new_turn=False):
        active = _active.set(self)
        command = _one_shot.set(once)
        turn = _turn.set({} if new_turn else None)
        try:
            if new_turn and pins.current() is None:
                with closing(self.db.connect()) as c:
                    c.execute("BEGIN")
                    rev = pins.freeze(c, self.bot)
                    # Cache the selected task keys once. Legacy defaults and all grants remain live.
                    _turn.get()["keys"] = (
                        rev,
                        {
                            (task, scope)
                            for task, scope in c.execute(
                                "SELECT task,scope FROM model_routes WHERE bot=?", (self.bot,)
                            )
                        },
                    )
                with pins.pinned(rev):
                    yield
            else:
                yield
        finally:
            _turn.reset(turn)
            _one_shot.reset(command)
            _active.reset(active)

    def read(self, *, live=False):
        with closing(self.db.connect()) as c:
            c.execute("BEGIN")
            snap = Snapshot(c, self.s)
            return snap if live else changes.historical(c, snap, pins.current())

    def selected(self, task, scope, *, original=False):
        """Fast path for unconfigured tasks. Cache only the choice, never authorization."""
        spec = TASKS[task]
        if original or (_one_shot.get() and task in _CHAT | {"private.chat", "private.vision"}):
            return None
        if spec.scope == "private":
            scope = "private"
        elif spec.scope == "global":
            scope = "global"
        elif scope.partition(":")[0] != spec.scope:
            return None
        cache = _turn.get()
        revision = pins.current()
        key = (revision, task, scope)
        if cache is not None and key in cache:
            return cache[key]
        if cache and "keys" in cache and cache["keys"][0] == revision:
            keys = cache["keys"][1]
            if (task, "global") not in keys and (task, scope) not in keys:
                return None
        with closing(self.db.connect()) as c:
            c.execute("BEGIN")
            if (revision is None or pins.freeze(c, self.bot) == revision) and not c.execute(
                "SELECT 1 FROM model_routes WHERE bot=? AND task=? AND scope IN ('global',?) LIMIT 1",
                (self.bot, task, scope),
            ).fetchone():
                result = None
            else:
                snap = changes.historical(c, Snapshot(c, self.s), revision)
                route = snap.resolve(spec, scope)
                result = route.policy if route.managed else None
                if result is None and revision is not None and revision < pins.freeze(c, self.bot):
                    # An old run may pre-date the route editor. Its legacy backend still belongs to that run.
                    current = Snapshot(c, self.s).legacy(spec, scope)[0]
                    if (current.provider, current.model) != (
                        route.policy.provider,
                        route.policy.model,
                    ) and route.policy.provider in spec.providers:
                        result = replace(route.policy, effort="")
                        return result
                if result:
                    # Empty values mean to inherit the caller's existing reasoning policy.
                    raw = snap.routes.get((scope, task)) or snap.routes.get(("global", task))
                    if not raw.get("effort"):
                        result = replace(result, effort="")
        if cache is not None:
            cache[key] = result
        return result

    def legacy_provider(self, client):
        if client is not None and client is getattr(getattr(self.app, "chat", None), "gpt_llm", None):
            return "gpt"
        if client is self.qoder:
            return "qoder_cn"
        if getattr(client, "login", None) is not None:
            return "gpt"
        return "deepseek"

    def client(self, provider, original):
        if provider == "qoder_cn":
            return self.qoder
        if original is not None and self.legacy_provider(original) == provider:
            return original
        if provider == "gpt":
            return getattr(getattr(self.app, "chat", None), "gpt_llm", None)
        return getattr(self.app, "llm", self.original)

    def check(self, task, scope, p):
        spec = TASKS[task]
        snap = self.read(live=True)
        if scope != "global" and scope not in snap.scopes():
            raise Denied("当前范围已撤销。")
        if p.provider == "gpt" and not snap.get("features", "gpt", self.s.chatgpt_chat_enabled):
            raise Denied("GPT 已停用。")
        if (
            p.provider == "qwen"
            and spec.default.startswith("hybrid.")
            and not snap.group_ticket(scope[6:], spec.default.split(".")[1])
        ):
            raise Denied("分流授权已撤销。")
        if (
            spec.scope == "private"
            and spec.id.startswith("private.")
            and not snap.get("features", "personal_agent", True)
        ):
            raise Denied("个人助手已停用。")
        if p.provider == "qoder_cn" and not all(snap.limits.get(k, 0) > 0 for k in ("daily", "hourly")):
            raise Denied("Qoder CN 已停用。")
        if spec.scope in ("source", "rule") and snap.legacy(spec, scope)[3]:
            raise Denied("搬运任务已停用或未授权。")
        if msg := policy.invalid(snap, spec, scope, p.provider, p.model):
            raise LLMUnavailable(msg)
        return snap.revision

    def bound(self, client, task, scope):
        if task not in TASKS:
            raise ValueError("unregistered model task")
        if scope == "private":
            if task in _CHAT:
                task = "private.vision" if task == "chat.vision" else "private.chat"
            elif TASKS[task].scope == "group":
                return client
        if (
            task in {"chat.vision", "private.vision"}
            and not _one_shot.get()
            and self.app
            and not self.selected(task, scope)
        ):
            # A later image tool result has its own route, even during a text-only provider override.
            primary = ("private.chat",) if task == "private.vision" else ("chat.direct", "chat.automatic")
            if any(self.selected(t, scope) for t in primary):
                legacy = self.read().legacy(TASKS[task], scope)[0]
                client = self.client(legacy.provider, client)
                if client is None:
                    raise Denied("原看图服务不可用，请检查看图路由。")
        return Bound(self, client, task, scope)


def request(fn):
    @wraps(fn)
    async def handle(app, *args, **kwargs):
        with app.models.activate(new_turn=True):
            return await fn(app, *args, **kwargs)

    return handle


@contextmanager
def once(value):
    token = _one_shot.set(bool(value))
    try:
        yield
    finally:
        _one_shot.reset(token)


def override(task, *, scope="global"):
    rt = router_for()
    return rt.selected(task, scope) if rt else None


def identity(task, *, scope="global"):
    p = override(task, scope=scope)
    if not p:
        return ""
    return hashlib.sha256(
        packed([task, scope, p.provider, p.model, repr(p), pins.current()]).encode()
    ).hexdigest()[:24]


def bind(client, task, *, gid=None, scope=None):
    rt = router_for(client)
    if not rt:
        return client
    return rt.bound(client, task, scope or (f"group:{gid}" if gid else "global"))


def _result(exc):
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(exc, Denied):
        return "blocked"
    return getattr(exc, "code", None) or "error"


@contextmanager
def track(task, scope, provider, model, *, fallback=False, router=None):
    rt = router or router_for()
    started = time.monotonic()
    fields = dict(model=model, outcome="ok", retry=False, switched=bool(fallback))
    if rt is None:
        yield fields
        return
    ctx = dict(task=task, scope=scope, provider=provider, fallback=fallback, revision=pins.current() or 0)
    frame = dict(router=rt, base=ctx, fields=fields, streamed=0)
    token = _attempt.set(frame)
    try:
        yield fields
    except BaseException as exc:
        fields["outcome"] = _result(exc)
        raise
    finally:
        _attempt.reset(token)
        if not frame["streamed"]:
            fields.setdefault("elapsed_ms", (time.monotonic() - started) * 1000)
            meter.record(rt.db, rt.bot, **ctx, **fields)


def wire_attempt(provider, model, elapsed, first, usage, outcome):
    frame = _attempt.get()
    if frame is None or frame["base"]["provider"] != provider:
        return
    rt = frame["router"]
    retry = bool(frame["streamed"])
    switched = model != frame.get("last") if retry else frame["base"]["fallback"]
    frame["last"] = model
    frame["fields"]["model"] = model
    frame["streamed"] += 1
    meter.record(
        rt.db,
        rt.bot,
        **frame["base"],
        model=model,
        outcome=outcome,
        elapsed_ms=elapsed,
        first_ms=first,
        retry=retry,
        switched=switched,
        input_tokens=usage[0] if usage else None,
        output_tokens=usage[1] if usage else None,
    )


def _budget(p, messages):
    if p.input_limit:
        from packages.core.llama_tasks import size as estimate

        # Mixed-language estimate. Do not remove instructions or truncate tool arguments.
        def size(value):
            if isinstance(value, str) and value.startswith("data:image/"):
                return 2048
            if isinstance(value, dict):
                return 4 + sum(len(k) + size(v) for k, v in value.items())
            if isinstance(value, (tuple, list)):
                return 4 + sum(size(v) for v in value)
            return estimate(str(value))

        if size(messages) > p.input_limit:
            raise LLMUnavailable("输入超过本任务的预算，未向模型发送。")


def _payload(p, kwargs):
    data = dict(kwargs)
    data["model"] = p.model
    if p.provider == "gpt":
        if p.effort:
            data["reasoning_effort"] = None if p.effort == "provider_default" else p.effort
        return data
    if data.get("web_search"):
        raise LLMUnavailable("所选服务不支持此请求所需的托管联网。")
    for name in (
        "reasoning_effort",
        "web_search",
        "include_web_sources",
        "include_rate_limits",
        "timeout_seconds",
    ):
        data.pop(name, None)
    if p.provider == "deepseek":
        if p.effort:
            data["thinking"] = p.effort
        if p.output_limit:
            data["max_tokens"] = min(p.output_limit, data.get("max_tokens", p.output_limit))
    return data


class Bound:
    def __init__(self, router, client, task, scope):
        self.rt, self.inner, self.task, self.scope = router, client, task, scope
        self.used_model = self.used_provider = ""

    def __getattr__(self, key):
        return getattr(self.inner, key)

    def choice(self):
        p = self.rt.selected(self.task, self.scope)
        # Local Qwen is dispatched exclusively by the authorized auxiliary path.
        if p and p.provider == "qwen":
            if _primary_failed.get() and p.fallback == "backup":
                return ModelPolicy(
                    p.backup_provider, p.backup_model, seconds=p.seconds, input_limit=p.input_limit
                )
            return None
        return p

    @property
    def configured(self):
        p = self.choice()
        client = self.rt.client(p.provider, self.inner) if p else self.inner
        if (
            p
            and p.fallback == "backup"
            and getattr(self.rt.client(p.backup_provider, self.inner), "configured", False)
        ):
            return True
        if not p and (local := self.rt.selected(self.task, self.scope)) and local.provider == "qwen":
            return bool(
                getattr(getattr(getattr(self.rt.app, "hybrid", None), "local", None), "configured", False)
            )
        return bool(getattr(client, "configured", False))

    async def complete(self, messages, **kwargs):
        return await self._call("complete", messages, kwargs)

    async def complete_message(self, messages, **kwargs):
        return await self._call("complete_message", messages, kwargs)

    @property
    def hosted_search(self):
        p = self.choice()
        return p.provider == "gpt" if p else self.rt.legacy_provider(self.inner) == "gpt"

    async def summarize(self, text):
        from packages.core.llm import LLMClient

        return await LLMClient.summarize(self, text)

    async def _send(self, method, messages, kwargs, p, *, fallback=False):
        from packages.core.llm import capture_usage

        rt = self.rt
        provider = p.provider if p else rt.legacy_provider(self.inner)
        if p:
            rt.check(self.task, self.scope, p)
            _budget(p, [messages, kwargs.get("tools")])
            kwargs = _payload(p, kwargs)
            if provider == "qoder_cn":
                from packages.core.qwen_text import has_credential

                def sensitive(value):
                    if isinstance(value, str):
                        return not value.startswith("data:image/") and has_credential(value, rt.s)
                    if isinstance(value, list) or isinstance(value, tuple):
                        return any(sensitive(v) for v in value)
                    if isinstance(value, dict):
                        return any(sensitive(v) for v in value.values())
                    return False

                if sensitive(messages) or sensitive(kwargs.get("tools")):
                    raise Denied("请求包含凭据或私人链接，已停止外发。")
        client = rt.client(provider, self.inner)
        if client is None:
            raise LLMUnavailable("任务所需的模型服务不可用。")
        model = kwargs.get("model") or (getattr(client, "model", "") if provider == "gpt" else rt.s.llm_model)
        with (
            track(
                self.task,
                self.scope,
                provider,
                model,
                router=rt,
                fallback=fallback or bool(_primary_failed.get()),
            ) as stats,
            capture_usage() as tokens,
        ):
            lease = None
            if provider == "qoder_cn":
                lease = meter.reserve_qoder(rt.db, rt.bot)
            try:
                with strict_model(p and p.provider == "gpt"):
                    result = await getattr(client, method)(messages, **kwargs)
                if p:
                    rt.check(self.task, self.scope, p)
                self.used_provider, self.used_model = provider, stats["model"]
                return result
            finally:
                if lease:
                    meter.finish_qoder(rt.db, lease)
                if tokens:
                    stats.update(input_tokens=tokens[-1][0], output_tokens=tokens[-1][1])

    async def _call(self, method, messages, kwargs):
        from packages.core.llm import LLMContentBlocked

        p = self.choice()
        if not p:
            return await self._send(method, messages, kwargs, None)
        async with asyncio.timeout(p.seconds):
            try:
                return await self._send(method, messages, kwargs, p)
            except (LLMContentBlocked, Denied):
                raise
            except (LLMUnavailable, httpx.HTTPError, TimeoutError) as exc:
                if (
                    p.fallback != "backup"
                    or self.task.startswith("relay.")
                    or getattr(exc, "code", "") == "qoder_disabled"
                ):
                    raise
                backup = ModelPolicy(p.backup_provider, p.backup_model, input_limit=p.input_limit)
                return await self._send(method, messages, kwargs, backup, fallback=True)

    async def _request(self, key, call, messages, *, trace=None, **kwargs):
        p = self.rt.selected(self.task, self.scope)
        fields = trace if trace is not None else {}
        allowed = fields.get("allowed")
        if allowed and not allowed():
            raise Denied("授权已撤销。")
        if not p or p.provider == "qwen":
            if p:
                self.rt.check(self.task, self.scope, p)
                _budget(p, messages)
            return await auxiliary_call(
                self.rt, self.inner, self.task, self.scope, key, call, messages, p, fields, kwargs
            )
        if getattr(call, "plain_text_mode", False):
            raise Denied("原文仅允许交给本地分流服务。")
        start = time.monotonic()
        try:
            raw = await self._call("complete", messages, {"max_tokens": call.max_tokens, "temperature": 0.1})
            if allowed and not allowed():
                raise Denied("授权已撤销。")
            return call.decode(raw), "", time.monotonic() - start, None
        except Denied:
            raise
        except (LLMUnavailable, ValueError, TypeError, KeyError, TimeoutError):
            return None, "invalid", time.monotonic() - start, None


_strict = ContextVar("strict_model", default=False)


@contextmanager
def strict_model(enabled):
    token = _strict.set(bool(enabled))
    try:
        yield
    finally:
        _strict.reset(token)


def requires_exact_model():
    return _strict.get()


def local_config(trace):
    return trace.get("model_policy") if trace else None


async def auxiliary_call(rt, router, task, scope, key, call, messages, p, trace, kwargs):
    name = p.model if p else router.local.model
    if p:
        trace["model_policy"] = p
    with track(task, scope, "qwen", name, router=rt) as stats:
        async with asyncio.timeout(p.seconds if p else None):
            response = await router._request(key, call, messages, trace=trace, **kwargs)
        value, reason, elapsed, tokens = response
        stats["outcome"] = reason or "ok"
        if tokens:
            stats.update(input_tokens=tokens[0], output_tokens=tokens[1])
        if trace.get("first") and trace.get("start"):
            stats["first_ms"] = (trace["first"] - trace["start"]) * 1000
        if retry := trace.get("retry"):
            code, seconds, pair = retry
            wire_attempt("qwen", name, seconds * 1000, None, pair, code)
            wire_attempt("qwen", name, (elapsed or 0) * 1000, stats.get("first_ms"), tokens, reason or "ok")
        if p:
            rt.check(task, scope, p)
        return response


def hybrid_policy(gid, key):
    task = _HYBRID.get(key)
    return (task, override(task, scope=f"group:{gid}")) if task else (None, None)


@contextmanager
def auxiliary_failure():
    mark = _primary_failed.set(True)
    try:
        yield
    finally:
        _primary_failed.reset(mark)


def chat_choice(scope, original, *, automatic=False, vision=False):
    """Choose a protocol, keeping provider selection on the actual dispatch."""
    if _one_shot.get():
        return original
    private = scope.kind == "private"
    key = "private" if private else f"group:{scope.target_id}"
    role = "private.chat" if private else "chat.automatic" if automatic else "chat.direct"
    rt = router_for()
    if rt and rt.app and hasattr(getattr(rt.app, "chat", None), "backends"):
        from packages.core.chat_backend import ChatBackendStore

        if isinstance(rt.app.chat.backends, ChatBackendStore):
            original = rt.app.chat.backends.resolve(scope, route=False)
    route = override("private.vision" if private else "chat.vision", scope=key) if vision else None
    if not vision:
        route = override(role, scope=key)
    if not route:
        return original
    return route.provider
