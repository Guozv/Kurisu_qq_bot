"""Stateless Qoder CN chat client and read-only OpenAI-compatible model catalogs."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import re
from copy import deepcopy
from pathlib import Path

import httpx
from PIL import Image
from pydantic import SecretStr

from packages.core.llm_errors import LLMUnavailable

_BASE = "http://qoder-local:18766/v1"
_MIB = 1024 * 1024
_MAX_IMAGE = 8 * _MIB
_MAX_TOTAL = 12 * _MIB
_MAX_BODY = 20 * _MIB


class QoderError(LLMUnavailable):
    """Only fixed codes may leave the adapter, including on mid-stream errors."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def valid_model_id(s: object) -> bool:
    return (
        isinstance(s, str)
        and 0 < len(s) <= 128
        and ".." not in s
        and ":/" not in s
        and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*(?:/[A-Za-z0-9][A-Za-z0-9._:-]*)*", s))
    )


def _vision(item: dict) -> bool | None:
    if isinstance(item.get("vision"), bool):
        return item["vision"]
    architecture = item.get("architecture")
    modalities = item.get("input_modalities")
    if modalities is None and isinstance(architecture, dict):
        modalities = architecture.get("input_modalities")
    if isinstance(modalities, list) and modalities and all(isinstance(m, str) and m for m in modalities):
        return "image" in modalities
    return None


def _normalize_catalog(data: dict, key: str) -> list[dict]:
    """Drop reflected credentials, including those echoed inside otherwise valid fields."""

    def contains_key(value):
        return bool(key and key in value)

    if not isinstance(data.get("data"), list):
        raise QoderError("invalid_catalog")
    rows = {}
    for item in data["data"]:
        if not isinstance(item, dict) or not valid_model_id(item.get("id")) or item["id"] in rows:
            continue
        model = item["id"]
        if contains_key(model):
            continue
        name = item.get("display_name") or item.get("name")
        if (
            not isinstance(name, str)
            or not name.isprintable()
            or len(name) > 128
            or any(c in name for c in "<>")
            or contains_key(name)
        ):
            name = model
        length = item.get("context_length")
        multiplier = item.get("credit_multiplier")
        row = {
            "id": model,
            "name": name.strip() or model,
            "vision": _vision(item),
            "context_length": length if type(length) is int and 0 < length < 2**53 else None,
            "credit_multiplier": multiplier
            if type(multiplier) in (int, float) and 0 <= multiplier < 2**53
            else None,
        }
        if valid_model_id(item.get("qoder_id")) and not contains_key(item["qoder_id"]):
            row["qoder_id"] = item["qoder_id"]
        rows[model] = row
    if not rows and data["data"]:
        raise QoderError("invalid_catalog")
    return list(rows.values())


def _error_code(status) -> str:
    if status in (401, 403):
        return "auth_error"
    if status in (408, 504):
        return "timeout"
    if status == 404:
        return "not_found"
    if status == 413:
        return "request_too_large"
    if status == 429:
        return "rate_limit"
    return "bad_request" if isinstance(status, int) and 400 <= status < 500 else "upstream_error"


async def _request(url, key, transport, *, body=None) -> bytes:
    timeout = 180 if body is not None else 15
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        async with (
            asyncio.timeout(timeout),
            httpx.AsyncClient(
                timeout=timeout, trust_env=False, follow_redirects=False, transport=transport
            ) as client,
        ):
            async with client.stream(
                "POST" if body is not None else "GET", url, headers=headers, content=body
            ) as r:
                if r.status_code != 200:
                    raise QoderError(_error_code(r.status_code))
                content = bytearray()
                async for chunk in r.aiter_bytes():
                    if len(content) + len(chunk) > (8 if body is not None else 4) * _MIB:
                        raise QoderError("response_too_large")
                    content.extend(chunk)
                return bytes(content)
    except (TimeoutError, httpx.TimeoutException):
        raise QoderError("timeout") from None
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, OSError):
        raise QoderError("connection_error") from None


def _json(raw: bytes) -> dict:
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise QoderError("invalid_response") from None
    if not isinstance(data, dict):
        raise QoderError("invalid_response")
    if "error" in data:
        error = data["error"]
        raise QoderError(_error_code(error.get("code") if isinstance(error, dict) else None))
    return data


async def compatible_catalog(base_url: str, key: str | SecretStr, *, transport=None) -> list[dict]:
    """Read only from a trusted provider URL supplied by deployment settings."""
    try:
        url = httpx.URL(base_url.strip().rstrip("/"))
    except (AttributeError, ValueError, httpx.InvalidURL):
        raise QoderError("invalid_base_url") from None
    if url.scheme != "https" or not url.host or url.userinfo or "?" in base_url or "#" in base_url:
        raise QoderError("invalid_base_url")
    token = key.get_secret_value() if isinstance(key, SecretStr) else key
    token = (token or "").strip()
    raw = await _request(str(url).rstrip("/") + "/models", token, transport)
    return _normalize_catalog(_json(raw), token)


def _image_size(url) -> int:
    if not isinstance(url, str):
        raise QoderError("invalid_image")
    header, _, data = url.partition(",")
    match = re.fullmatch(r"data:image/(png|jpe?g|gif|webp);base64", header)
    if not match:
        raise QoderError("invalid_image")
    if len(data) > ((_MAX_IMAGE + 2) // 3) * 4:
        raise QoderError("image_limit")
    try:
        raw = base64.b64decode(data, validate=True)
        if len(raw) > _MAX_IMAGE:
            raise QoderError("image_limit")
        fmt = match[1].upper().replace("JPG", "JPEG")
        with Image.open(io.BytesIO(raw), formats=[fmt]) as im:
            if im.width * im.height > 32_000_000:
                raise QoderError("image_limit")
            if getattr(im, "is_animated", False):
                raise QoderError("invalid_image")
            im.load()
        return len(raw)
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        raise QoderError("invalid_image") from None


def _encode(payload) -> bytes:
    """Validate the same message blocks accepted by the gateway, including tool results."""
    count = total = 0
    try:
        turns = []
        for message in deepcopy(payload["messages"]):
            role = message["role"]
            if role not in ("system", "developer", "user", "assistant", "tool"):
                raise QoderError("invalid_message")
            content = message.get("content")
            if isinstance(content, list):
                for part in content:
                    if part["type"] in ("text", "input_text", "output_text") and isinstance(
                        part.get("text"), str
                    ):
                        continue
                    if role not in ("user", "tool") or part["type"] not in ("image_url", "input_image"):
                        raise QoderError("invalid_message")
                    count += 1
                    if count > 8:
                        raise QoderError("image_limit")
                    image = part.get("image_url")
                    total += _image_size(image.get("url") if isinstance(image, dict) else image)
                    if total > _MAX_TOTAL:
                        raise QoderError("image_limit")
            elif not isinstance(content, str) and not (role == "assistant" and message.get("tool_calls")):
                raise QoderError("invalid_message")
            turns.append(
                {k: message[k] for k in ("role", "content", "tool_call_id", "tool_calls") if k in message}
            )
        if not turns:
            raise QoderError("invalid_message")
        payload["messages"] = turns
        if any(t["type"] != "function" for t in payload.get("tools", [])):
            raise QoderError("invalid_tool")
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise QoderError("invalid_request") from None
    if len(body) > _MAX_BODY:
        raise QoderError("request_too_large")
    return body


def _stream_reply(raw):
    """Reassemble chatWriter text and indexed function argument chunks. Never use partial output."""
    texts = []
    calls = {}
    usage = None
    finished = False
    for line in raw.splitlines():
        if not line.startswith(b"data:"):
            continue
        value = line[5:].strip()
        if value == b"[DONE]":
            if not finished:
                break
            message = {"role": "assistant", "content": "".join(texts) or None}
            if calls:
                message["tool_calls"] = [calls[i] for i in range(len(calls))]
            return message, usage
        event = _json(value)
        if event.get("usage") is not None:
            usage = event["usage"]
        if event["choices"] == []:
            continue
        if finished:
            raise QoderError("invalid_response")
        choice = event["choices"][0]
        delta = choice["delta"]
        if delta.get("role", "assistant") != "assistant":
            raise QoderError("invalid_response")
        if delta.get("content") is not None:
            texts.append(delta["content"])
        for chunk in delta.get("tool_calls", []):
            index = chunk["index"]
            if type(index) is not int or not 0 <= index < 128:
                raise QoderError("invalid_response")
            fn = chunk["function"]
            if "id" in chunk:
                if index in calls:
                    raise QoderError("invalid_response")
                calls[index] = {
                    "id": chunk["id"],
                    "type": chunk["type"],
                    "function": {"name": fn["name"], "arguments": ""},
                }
            calls[index]["function"]["arguments"] += fn.get("arguments", "")
        finished = choice.get("finish_reason") in ("tool_calls", "stop", "length")
    raise QoderError("incomplete_stream")


def _reply(raw, stream, tools, choice):
    try:
        if stream:
            message, usage = _stream_reply(raw)
        else:
            data = _json(raw)
            message, usage = data["choices"][0]["message"], data.get("usage")
        if message.get("role", "assistant") != "assistant":
            raise QoderError("invalid_response")
        calls = message.get("tool_calls") or []
        if not isinstance(calls, list):
            raise QoderError("invalid_response")
        available = {t["function"]["name"] for t in tools}
        if isinstance(choice, dict):
            available.intersection_update([choice["function"]["name"]])
        for call in calls:
            fn = call["function"]
            if (
                choice == "none"
                or call["type"] != "function"
                or fn["name"] not in available
                or not isinstance(call["id"], str)
                or not call["id"]
                or not isinstance(fn["arguments"], str)
                or not isinstance(json.loads(fn["arguments"]), dict)
            ):
                raise QoderError("invalid_tool_call")
        if not calls and (choice == "required" or isinstance(choice, dict)):
            raise QoderError("tool_call_missing")
        text = message.get("content")
        if not calls and (not isinstance(text, str) or not text.strip()):
            raise QoderError("empty_response")
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        raise QoderError("invalid_response") from None
    if isinstance(usage, dict):
        from packages.core.llm import _usage

        samples = _usage.get()
        pair = (usage.get("prompt_tokens"), usage.get("completion_tokens"))
        if samples is not None and all(type(n) is int and 0 <= n < 2**53 for n in pair):
            samples.append(pair)
    return message


class QoderClient:
    def __init__(self, key_path="/run/secrets/kurisu-qoder", *, transport=None):
        self._key_path = Path(key_path)
        self._transport = transport

    def _key(self) -> str:
        try:
            key = self._key_path.read_text(encoding="ascii").strip()
        except (OSError, ValueError):
            raise QoderError("not_configured") from None
        if not re.fullmatch(r"[!-~]{1,4096}", key):
            raise QoderError("not_configured")
        return key

    @property
    def configured(self):
        try:
            self._key()
            return True
        except QoderError:
            return False

    async def catalog(self) -> list[dict]:
        key = self._key()
        raw = await _request(_BASE + "/models", key, self._transport)
        return _normalize_catalog(_json(raw), key)

    async def complete(
        self,
        messages,
        *,
        model,
        stream=False,
        max_tokens=1024,
        temperature=0.7,
        thinking=None,
        reasoning_effort=None,
    ) -> str:
        message = await self.complete_message(messages, model=model, stream=stream)
        return message["content"].strip()

    async def complete_message(
        self,
        messages,
        *,
        model,
        stream=False,
        tools=None,
        tool_choice=None,
        max_tokens=1024,
        temperature=0.7,
        thinking=None,
        reasoning_effort=None,
    ) -> dict:
        """Sampling, reasoning and output limits are accepted for caller compatibility only."""
        if not valid_model_id(model):
            raise QoderError("invalid_model")
        if type(stream) is not bool:
            raise QoderError("invalid_request")
        key = self._key()
        payload = {"model": model, "messages": messages, "stream": stream}
        if stream:
            payload["stream_options"] = {"include_usage": True}
        if tools:
            payload.update(tools=deepcopy(list(tools)), tool_choice=deepcopy(tool_choice or "auto"))
        elif tool_choice not in (None, "none", "auto"):
            raise QoderError("invalid_tool")
        body = await asyncio.to_thread(_encode, payload)
        raw = await _request(_BASE + "/chat/completions", key, self._transport, body=body)
        return _reply(raw, stream, payload.get("tools", []), payload.get("tool_choice"))
