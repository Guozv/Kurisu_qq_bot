"""Only classify protocol errors. Never persist gateway bodies or exception text."""

from __future__ import annotations

import json
import re
import time
from email.utils import parsedate_to_datetime

_EXTRAS = {
    "grammar",
    "response_format",
    "json_schema",
    "chat_template_kwargs",
    "reasoning_effort",
    "enable_thinking",
}
_CONTEXT = re.compile(
    r"context[_ -](?:length[_ -]exceeded|size[_ -]exceeded|overflow|error)|"
    r"(?:exceed\w*|bigger than|too (?:long|large)|maximum|larger than).{0,60}(?:context|n_ctx)|"
    r"(?:context (?:length|window|size)|n_ctx).{0,45}(?:exceed\w*|too (?:small|large)|smaller than)|"
    r"too many (?:input |prompt )?tokens|上下文(?:长度)?超(?:过|限)",
    re.I,
)
_UNSUPPORTED = re.compile(
    r"unsupported|not supported|does not support|unknown|unexpected|unrecognized|not (?:allowed|permitted)|extra_forbidden|not implemented",
    re.I,
)


def bad_request(raw, sent, trace):
    """Only remove an extension explicitly rejected by the endpoint, and only if sent."""
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        payload = {}
    error = payload.get("error", payload) if isinstance(payload, dict) else {}
    if isinstance(error, dict):
        code = " ".join(str(error.get(k, "")) for k in ("type", "code"))
        param = str(error.get("param") or error.get("parameter") or "")
        msg = str(error.get("message", ""))
    else:
        code, param, msg = "", "", str(error)
    if _CONTEXT.search(code + " " + msg[:512]):
        return "context_limit"
    if not _UNSUPPORTED.search(code + " " + msg[:512]):
        return "bad_request"
    names = {param.lower()} if param else set(re.findall(r"[a-z_]+", msg[:512].lower()))
    for name in sorted(names & _EXTRAS):
        key = {"json_schema": "response_format", "enable_thinking": "chat_template_kwargs"}.get(name, name)
        if key in sent:
            trace["unsupported"] = key
            break
    return "bad_request"


def retry_after(header):
    if not header:
        return None
    try:
        return max(
            0.0,
            float(int(header))
            if header.isdecimal()
            else parsedate_to_datetime(header).timestamp() - time.time(),
        )
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def retry_delay(reason, trace):
    if (
        reason in ("request_too_large", "context_limit")
        or reason == "bad_request"
        and trace.get("unsupported")
    ):
        return 0.0
    if reason in ("server", "rate_limit", "connect_timeout", "connect_failed"):
        delay = trace.get("retry_after")
        if delay is None:
            return None if reason == "rate_limit" else 0.35
        return max(0.25, delay)
    return None
