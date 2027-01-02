"""ChatGPT OAuth Responses API adapter matching the LLMClient interface."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time

import httpx

from packages.core.agent_metrics import GUARD, BudgetExceeded, before_gpt, measure
from packages.core import ai_egress, gpt_recovery
from packages.core.chatgpt_transport import ResponsesPool, completed as _completed_chat
from packages.core.gpt_recovery import GPTFailure
from packages.core.chatgpt_login import API, ChatGPTLogin, LoginError
from packages.core.reasoning_turn import check_allowed, observe_attempt
from packages.core.llm import LLMUnavailable

logger = logging.getLogger(__name__)
_CONNECT_BACKOFF = (1.0, 2.0, 4.0, 8.0, 12.0)
_SAFE_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def _rate_limits(headers):
    """Only expose numeric Codex window data, never copy HTTP headers into a message."""
    windows = []
    for name in ("primary", "secondary"):
        prefix = f"x-codex-{name}-"
        reset = headers.get(prefix + "reset-at", "")
        if not re.fullmatch(r"[0-9]{1,11}", reset) or int(reset) <= time.time():
            continue
        window = dict(window=name, reset_at=int(reset))
        minutes = headers.get(prefix + "window-minutes", "")
        if re.fullmatch(r"[0-9]{1,7}", minutes) and int(minutes):
            window["minutes"] = int(minutes)
        used = headers.get(prefix + "used-percent", "")
        if re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,8})?", used) and float(used) <= 100:
            window["used_percent"] = float(used)
        windows.append(window)
    return windows


def _connection_diagnostic(exc):
    """Report safe cause types/errno without request URLs, headers or bodies."""
    parts, seen = [], set()
    while exc is not None and id(exc) not in seen and len(parts) < 6:
        seen.add(id(exc))
        detail = type(exc).__name__
        errno = getattr(exc, "errno", None)
        if isinstance(errno, int):
            detail += f"(errno={errno})"
        parts.append(detail)
        exc = exc.__cause__ or exc.__context__
    return " <- ".join(parts)


def _to_responses_input(messages):
    instructions = []
    items = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        content = msg.get("content")
        if role == "system":
            if isinstance(content, str) and content.strip():
                instructions.append(content.strip())
            continue
        if role == "user":
            parts = []
            if isinstance(content, str):
                parts.append({"type": "input_text", "text": content})
            elif isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    ptype = part.get("type")
                    if ptype == "text" and isinstance(part.get("text"), str):
                        parts.append({"type": "input_text", "text": part["text"]})
                    elif ptype == "image_url":
                        url = (part.get("image_url") or {}).get("url")
                        if isinstance(url, str) and url.startswith("data:image/") and ";base64," in url:
                            parts.append({"type": "input_image", "image_url": url})
            if not parts:
                parts.append({"type": "input_text", "text": ""})
            items.append({"type": "message", "role": "user", "content": parts})
            continue
        if role == "assistant":
            if isinstance(content, str) and content:
                items.append(
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": content}],
                    }
                )
            for tc in msg.get("tool_calls") or ():
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                call_id = tc.get("id")
                name = fn.get("name") if isinstance(fn, dict) else None
                args = fn.get("arguments", "{}") if isinstance(fn, dict) else "{}"
                if isinstance(call_id, str) and call_id and isinstance(name, str) and name:
                    items.append(
                        {
                            "type": "function_call",
                            "call_id": call_id,
                            "name": name,
                            "arguments": args if isinstance(args, str) else json.dumps(args, ensure_ascii=False),
                        }
                    )
            continue
        if role == "tool":
            call_id = msg.get("tool_call_id")
            if isinstance(call_id, str) and call_id:
                output = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
                items.append({"type": "function_call_output", "call_id": call_id, "output": output})
    return "\n\n".join(instructions) or "You are a helpful assistant.", items


def _to_responses_tools(tools, tool_choice):
    converted = []
    for entry in tools or ():
        if not isinstance(entry, dict) or entry.get("type") != "function":
            continue
        fn = entry.get("function")
        if not isinstance(fn, dict) or not isinstance(fn.get("name"), str):
            continue
        item = {
            "type": "function",
            "name": fn["name"],
            "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
        }
        if isinstance(fn.get("description"), str) and fn["description"]:
            item["description"] = fn["description"]
        if type(fn.get("strict")) is bool:
            item["strict"] = fn["strict"]
        converted.append(item)
    choice = "auto"
    if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        fn = tool_choice.get("function") or {}
        if isinstance(fn.get("name"), str) and fn["name"]:
            choice = {"type": "function", "name": fn["name"]}
    elif isinstance(tool_choice, str) and tool_choice in {"auto", "none", "required"}:
        choice = tool_choice
    return converted, choice


async def _unsupported_effort(response, sent):
    """Only a structured, explicit unsupported-effort error can lower the effort."""
    if response.status_code != 400 or not sent:
        return False
    raw = bytearray()
    try:
        async for chunk in response.aiter_bytes():
            if len(raw) + len(chunk) > 65536:
                return False
            raw.extend(chunk)
        data = json.loads(raw)
    except (ValueError, httpx.HTTPError, RecursionError):
        return False
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return False
    param = error.get("param")
    msg = str(error.get("message","")).casefold()
    targeted = param in ("reasoning.effort", "reasoning_effort") or (
        param is None and re.search(r"reasoning[._ ]effort",msg) and re.search(r"\b"+re.escape(sent)+r"\b",msg))
    return bool(targeted and (error.get("code") in ("unsupported_value","unsupported_parameter")
                              or any(phrase in msg for phrase in ("not supported","unsupported","does not support"))))


def _usage(result):
    usage = result.get("usage") if isinstance(result,dict) else None
    if not isinstance(usage,dict):
        return (None,None)
    pair = (usage.get("input_tokens"),usage.get("output_tokens"))
    return tuple(i if type(i) is int and 0 <= i <= 2**31 else None for i in pair)


def _to_assistant_message(result, *, include_web_sources=False):
    text_parts = []
    tool_calls = []
    for item in result.get("output") or ():
        if not isinstance(item, dict):
            continue
        if item.get("type") == "message" and item.get("role") == "assistant":
            for part in item.get("content") or ():
                if (
                    isinstance(part, dict)
                    and part.get("type") == "output_text"
                    and isinstance(part.get("text"), str)
                ):
                    text_parts.append(part["text"])
        elif item.get("type") == "function_call":
            call_id = item.get("call_id") or item.get("id")
            name = item.get("name")
            args = item.get("arguments", "{}")
            if isinstance(call_id, str) and call_id and isinstance(name, str) and name:
                tool_calls.append(
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": args if isinstance(args, str) else json.dumps(args, ensure_ascii=False),
                        },
                    }
                )
    message = {"role": "assistant", "content": "\n".join(text_parts).strip()}
    if tool_calls:
        message["tool_calls"] = tool_calls
    if include_web_sources:
        sources = {}
        searched = False
        citations, opened, retrieved = [], [], []
        for item in result.get("output") or ():
            if not isinstance(item, dict):
                continue
            if item.get("type") == "web_search_call":
                searched = True
                action = item.get("action") or {}
                if isinstance(action, dict):
                    candidates = action.get("sources")
                    if isinstance(candidates,list):
                        retrieved = [*retrieved,*candidates[-200:]][-200:]
                    if isinstance(action.get("url"), str):
                        opened = [*opened,{"url":action["url"]}][-200:]
            elif item.get("type") == "message":
                for part in item.get("content") or ():
                    if isinstance(part, dict):
                        annotations = part.get("annotations")
                        if isinstance(annotations,list):
                            citations.extend(a for a in annotations[:200] if isinstance(a,dict) and a.get("type") == "url_citation")
                            citations = citations[:200]
        for entry in [*citations,*opened,*retrieved]:
            url = entry.get("url") if isinstance(entry, dict) else None
            if isinstance(url, str) and url.startswith(("https://", "http://")) and len(url) <= 2048:
                title = entry.get("title")
                sources.setdefault(url,{"url":url,"title":title[:300] if isinstance(title,str) else ""})
                if len(sources) >= 200:
                    break
        message["web_search_used"] = searched
        message["web_sources"] = list(sources.values())[:200]
    return message


def _login_error_message(exc):
    code = str(exc)
    if code == "disconnected":
        return "ChatGPT 尚未完成授权，请先在连接管理页登录，或切回 DeepSeek。"
    if code == "refresh_uncertain":
        return "ChatGPT 授权刷新结果无法确认，已停止重试，请重新登录。"
    if code in ("expired", "invalid_grant", "invalid_client"):
        return "ChatGPT 授权已过期或失效，请重新登录。"
    if code == "model":
        return "ChatGPT 尚未选择可用模型，请在连接管理页或用 #gpt model 设置。"
    if code.endswith(("_network", "_timeout")) and _SAFE_CODE_RE.fullmatch(code):
        return f"ChatGPT 刷新授权时网络异常（{code}），请稍后重试。"
    if _SAFE_CODE_RE.fullmatch(code):
        return f"ChatGPT 授权暂时不可用（{code}），请检查连接状态。"
    return "ChatGPT 授权暂时不可用，请检查连接状态。"


class ChatGPTLLMClient(ResponsesPool):
    """Async ChatGPT OAuth client presenting the same interface as LLMClient."""

    def __init__(self, root, *, model="", transport=None):
        self.login = ChatGPTLogin(root, transport=transport)
        self.model = (model or "").strip()
        super().__init__(transport)
        self._unsupported = {}

    @property
    def configured(self):
        try:
            if hasattr(self.login, "status"):
                st = self.login.status()
                return bool(st.get("connected") and st.get("plan") and st.get("model"))
            return True
        except (LoginError, OSError, ValueError):
            return False

    def _select_model(self, default_model, requested):
        candidate = (requested or self.model or "").strip()
        from packages.core.model_center.runtime import requires_exact_model
        if candidate and requires_exact_model():
            try:
                if candidate in (self.login.status().get("models") or {}):
                    return candidate
            except (AttributeError,LoginError,OSError,ValueError):
                pass
            raise LLMUnavailable("指定的 ChatGPT 型号不在当前授权目录中。")
        if not candidate or not hasattr(self.login, "status"):
            return default_model
        try:
            models = self.login.status().get("models") or {}
            if candidate in models:
                return candidate
        except (LoginError, OSError, ValueError):
            pass
        return default_model

    async def _request(self, messages, *, timeout_seconds=90, **kwargs):
        policy = gpt_recovery.active()
        started = time.monotonic()
        outcome = "cancelled"
        network = {}
        try:
            answer = await self._timed_request(messages, timeout_seconds=timeout_seconds, network=network, **kwargs)
            outcome = "ok"
            if policy:
                policy.failure = None
            return answer
        except BudgetExceeded:
            raise
        except GPTFailure as exc:
            outcome = exc.kind
            if policy:
                policy.failure = exc
            raise
        except LLMUnavailable as exc:
            if "已变更" in str(exc):
                # The user revoked or changed their grants. It's not an outage.
                raise
            outcome = "auth" if "授权" in str(exc) else "provider"
            if policy:
                policy.failure = GPTFailure("auth" if "授权" in str(exc) else "provider")
                outcome = policy.failure.kind
                raise policy.failure from None
            raise
        finally:
            measure("gpt_call", 1000 * (time.monotonic() - started), outcome=outcome)
            if outcome != "cancelled":
                try:
                    ai_egress.observe(ok=outcome == "ok", reused=network.pop("reused", False), kind=outcome,
                                      total_ms=(time.monotonic() - started) * 1000, **network)
                except Exception as exc:
                    logger.warning("GPT egress measurements unavailable: %s", type(exc).__name__)

    async def _timed_request(self, messages, *, timeout_seconds=90, **kwargs):
        from packages.core.search_evidence import remaining
        # One wall-clock budget covers authorization, all attempts and backoff,
        # including callers outside Router's turn_deadline context.
        budget = remaining(timeout_seconds)
        if budget <= 0:
            raise TimeoutError("GPT turn deadline exhausted")
        try:
            async with asyncio.timeout(budget):
                return await self._request_with_budget(
                    messages, timeout_seconds=budget, **kwargs
                )
        except TimeoutError:
            if gpt_recovery.active() or ai_egress.route()[0]:
                raise GPTFailure("timeout") from None
            raise LLMUnavailable("ChatGPT 连接或响应超时，请稍后再试。") from None

    async def _request_with_budget(
        self, messages, *, network, tools=None, tool_choice=None, model=None,
        web_search: bool = False, reasoning_effort=None,
        include_web_sources: bool = False, timeout_seconds=90, include_rate_limits=False,
    ):
        from packages.core.search_evidence import remaining
        deadline = time.monotonic() + timeout_seconds

        def budget():
            return max(.001, min(remaining(timeout_seconds), deadline - time.monotonic()))

        if timeout_seconds <= 0:
            raise TimeoutError("GPT turn deadline exhausted")
        if reasoning_effort is not None and reasoning_effort not in {
            "none", "minimal", "low", "medium", "high", "xhigh", "max",
        }:
            raise ValueError("Invalid ChatGPT reasoning effort")
        policy = gpt_recovery.active()
        if policy:
            policy.login_revision = ""
        initial_route = ai_egress.route()
        try:
            access = await asyncio.to_thread(self.login.access)
        except LoginError as exc:
            logger.warning("ChatGPT login access failed: %s", exc)
            raise LLMUnavailable(_login_error_message(exc)) from None
        if not self.login.current(access.revision):
            raise LLMUnavailable("ChatGPT 授权已变更或断开，请重试。")
        if policy:
            policy.login_revision = access.revision
        instructions, items = _to_responses_input(messages)
        body = {
            "model": self._select_model(access.model, model),
            "store": False,
            "stream": True,
            "instructions": instructions,
            "input": items,
        }
        model_key = (access.revision, body["model"])
        if len(self._unsupported) > 64:
            self._unsupported.clear()
        rejected = self._unsupported.setdefault(model_key, set())
        if include_web_sources:
            body["include"] = ["web_search_call.action.sources"]
        converted_tools, converted_choice = _to_responses_tools(tools, tool_choice)
        if web_search:
            converted_tools = [*converted_tools, {"type": "web_search", "external_web_access": True}]
        if converted_tools:
            body["tools"] = converted_tools
            if tools and converted_choice:
                body["tool_choice"] = converted_choice
        # A transport handshake cannot submit a prompt. Only an unsent connection
        # failure may retain the reservation, within this one call and deadline.
        reserved_connection = False
        strict = bool(initial_route[0]) or bool(policy)
        connect_deadline = min(deadline, time.monotonic() + gpt_recovery.CONNECT_WINDOW)
        connect_failures = 0
        stream_failures = 0
        stale_pool_retries = 0
        stage = "connect"
        last_elapsed = 0.0
        try:
            while True:
                if not self.login.current(access.revision):
                    raise LLMUnavailable("ChatGPT 授权已变更或断开，请重试。")
                sent = reasoning_effort
                while sent in rejected:
                    sent = {"max":"xhigh","xhigh":"high","high":"medium","medium":"low"}.get(sent)
                if sent:
                    body["reasoning"] = {"effort": sent}
                else:
                    body.pop("reasoning",None)
                check_allowed()
                route = ai_egress.route()
                if route != initial_route:
                    raise GPTFailure("connect")
                if reserved_connection:
                    guard = GUARD.get()
                    if guard and not guard():
                        from packages.core.agent_store import Stale
                        raise Stale
                    measure("connect_retry", 0)
                    reserved_connection = False
                else:
                    await before_gpt()
                check_allowed()
                timing = {}
                network.clear()
                result = None
                outcome = "failed"
                t0 = time.monotonic()
                stage = "headers"
                handshake = gpt_recovery.Handshake(
                    connect_deadline, route=route, authorize=lambda: self.login.current(access.revision),
                )
                fallback_proxy = (
                    policy.proxy() if not route[0] and policy and connect_failures == len(gpt_recovery.BACKOFF) else None
                )
                connect_limit = handshake.attempt_budget(connect_failures) if strict else 8
                req_timeout = httpx.Timeout(budget(), connect=min(8, budget(), connect_limit))
                client, reused, ephemeral = await self._acquire_client(req_timeout, fallback_proxy, route)
                try:
                    try:
                        # Bound the whole pre-write window, including DNS, TCP, TLS and backoff.
                        # Disable this timer as soon as the HTTP transport starts writing.
                        timer = asyncio.timeout(handshake.attempt_budget(connect_failures) if strict else None)
                        handshake.timer = timer
                        async with timer, client.stream(
                            "POST",
                            API + "/responses",
                            headers={"Authorization": "Bearer " + access.token, "Accept": "text/event-stream"},
                            json=body,
                            timeout=req_timeout,
                            extensions={"trace": handshake.trace},
                        ) as response:
                            network["first_ms"] = (time.monotonic() - t0) * 1000
                            handshake.sent()
                            if response.status_code != 200:
                                if await _unsupported_effort(response, sent):
                                    rejected.add(sent)
                                    outcome = "fallback"
                                    connect_deadline = min(deadline, time.monotonic() + gpt_recovery.CONNECT_WINDOW)
                                    connect_failures = 0
                                    continue
                                if strict:
                                    raise await gpt_recovery.status_error(response)
                                messages_by_code = {
                                    400: "ChatGPT 请求参数或模型不支持（400）。",
                                    401: "ChatGPT 授权已失效（401），请重新登录。",
                                    402: "ChatGPT 套餐额度不足（402）。",
                                    403: "ChatGPT 访问被拒绝（403）。",
                                    429: "ChatGPT 请求过于频繁（429），请稍后再试。",
                                }
                                raise LLMUnavailable(
                                    messages_by_code.get(
                                        response.status_code,
                                        f"ChatGPT 服务暂时不可用（HTTP {response.status_code}）。",
                                    )
                                )
                            stage = "stream"
                            result = await _completed_chat(response, timing, deadline=deadline)
                            if result:
                                outcome = "ok"
                        break
                    finally:
                        ms = round((time.monotonic()-t0)*1000)
                        first = round((timing["first"]-t0)*1000) if "first" in timing else None
                        tokens = _usage(result)
                        observe_attempt(sent, ms, first, tokens, outcome)
                        from packages.core.model_center.runtime import wire_attempt
                        wire_attempt("gpt",body["model"],ms,first,tokens,outcome)
                        measure("gpt", ms, first_ms=first, input_tokens=tokens[0], output_tokens=tokens[1], outcome=outcome)
                        network.update(
                            reused=handshake.written and "connect_tcp" not in handshake.durations and reused,
                            tcp_ms=handshake.durations.get("connect_tcp"),
                            tls_ms=handshake.durations.get("start_tls"),
                        )
                        for key, duration in handshake.durations.items():
                            measure("gpt_tcp" if key == "connect_tcp" else "gpt_tls", duration)
                        await self._release(client)
                except (httpx.TransportError, TimeoutError) as exc:
                    if isinstance(exc, TimeoutError):
                        if not strict or not timer.expired() or handshake.written or self.transport is not None:
                            raise
                        exc = httpx.ConnectTimeout("pre-write deadline")
                    elif not strict and not isinstance(exc, (
                        httpx.ConnectError, httpx.ConnectTimeout, httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError
                    )):
                        raise
                    last_elapsed = time.monotonic() - t0
                    if not ephemeral:
                        await self._retire(client)
                    if strict:
                        delay = handshake.retry_delay(exc, connect_failures)
                        connect_failures += 1
                        reserved_connection = True
                        err_stage = "connect"
                    elif isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
                        reserved_connection = stage == "headers" and not handshake.written
                        connect_failures += 1
                        if connect_failures > len(_CONNECT_BACKOFF):
                            raise
                        delay = _CONNECT_BACKOFF[connect_failures - 1]
                        err_stage = "connect"
                    elif reused and stage == "headers" and stale_pool_retries == 0:
                        stale_pool_retries += 1
                        delay = 0.0
                        err_stage = "stale_pool"
                    else:
                        stream_failures += 1
                        # Keep the stream-recovery cap: extending the connect
                        # window must not multiply already-started model generations.
                        if stream_failures > 3:
                            raise
                        delay = _CONNECT_BACKOFF[min(stream_failures - 1, len(_CONNECT_BACKOFF) - 1)]
                        err_stage = stage
                    logger.warning(
                        "ChatGPT responses transient %s (stage=%s connect=%d/%d stream=%d/3 elapsed=%.1fs): %s",
                        type(exc).__name__,
                        err_stage,
                        connect_failures,
                        len(gpt_recovery.BACKOFF) if strict else len(_CONNECT_BACKOFF),
                        stream_failures,
                        last_elapsed,
                        _connection_diagnostic(exc),
                    )
                    if not self.login.current(access.revision):
                        raise LLMUnavailable("ChatGPT 授权已变更或断开，请重试。") from None
                    if delay > 0:
                        await asyncio.sleep(delay)
        except LLMUnavailable:
            raise
        except (httpx.HTTPError, TimeoutError, OSError, ValueError, TypeError, KeyError) as exc:
            logger.warning(
                "ChatGPT responses request failed: %s (stage=%s connect=%d stream=%d elapsed=%.1fs): %s",
                type(exc).__name__,
                stage,
                connect_failures,
                stream_failures,
                last_elapsed,
                _connection_diagnostic(exc),
            )
            if strict:
                if gpt_recovery.certificate_error(exc):
                    raise GPTFailure("certificate") from None
                raise GPTFailure("timeout" if isinstance(exc,(TimeoutError,httpx.TimeoutException)) else "unknown") from None
            raise LLMUnavailable(f"ChatGPT 服务暂时不可用（{type(exc).__name__}）。") from None
        if not self.login.current(access.revision):
            raise LLMUnavailable("ChatGPT 授权已变更或断开，请重试。")
        if not result:
            if strict:
                raise GPTFailure("unknown")
            raise LLMUnavailable("ChatGPT 未返回完整响应，请稍后再试。")
        message = _to_assistant_message(result, include_web_sources=include_web_sources)
        if include_rate_limits:
            message["rate_limits"] = _rate_limits(response.headers)
        return message

    async def complete(
        self, messages, *, model=None, max_tokens=1024, temperature=0.7,
        thinking: str | None = None, reasoning_effort=None,
    ):
        message = await self._request(messages, model=model, reasoning_effort=reasoning_effort)
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise LLMUnavailable("ChatGPT 服务暂时不可用（Empty）。")
        return content.strip()

    async def complete_message(
        self,
        messages,
        *,
        tools=None,
        tool_choice=None,
        model=None,
        max_tokens=1024,
        temperature=0.7,
        thinking: str | None = None,
        reasoning_effort=None,
        web_search: bool = False,
        include_web_sources: bool = False, timeout_seconds=90, include_rate_limits=False,
    ):
        return await self._request(
            messages,
            tools=tools,
            tool_choice=tool_choice,
            model=model,
            web_search=web_search,
            reasoning_effort=reasoning_effort,
            include_web_sources=include_web_sources, timeout_seconds=timeout_seconds,
            include_rate_limits=include_rate_limits,
        )
