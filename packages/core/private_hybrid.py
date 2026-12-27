"""Owner-bound, text-only auxiliary inference. Private consent never grants a group ticket."""

from __future__ import annotations

import asyncio
import re
import time
import unicodedata
from contextlib import closing

from packages.core import chat_runtime
from packages.core.agent_metrics import measure
from packages.core.hybrid import LocalCall, Revoked, UnsafePayload, _CREDENTIAL
from packages.core.hybrid_state import NS
from packages.core.llm import LLMUnavailable
from packages.core.memory_privacy import contains_private_link, redact_privacy
from packages.core.profile_memory import ProfileError, packed, state

TASKS = {
    "file": "文件处理",
    "mail": "邮件分类和整理",
    "meeting": "邮件事项提取",
    "memory": "私人记忆提取与整理",
    "page": "网页初步整理",
    "monitor": "监控变化分析",
}
DEFAULTS = {
    "memory": True,
    "learning": True,
    "private_qwen": False,
    "documents": True,
    **{f"qwen_{k}": True for k in TASKS},
}
_OPTIONS = "private_agent_policy"
_SECRET = re.compile(
    r"(?i)(?:(?:otp|code\s+for\s+sign.in|passcode|pin\s+code|authorization|set-cookie|"
    r"(?:access|refresh|auth|id)[._ -]?(?:token|key)|verification\s+code|one.time\s+(?:password|code))"
    r"|动态码|安全码|校验码|验证码|短信验证|邮箱验证|安全验证|登录码|认证码|身份验证|口令|密码|密钥|私钥|访问令牌|"
    r"(?:security|login|verify|sign.in|verification|validation|authentication|sms|email)\s*(?:code|pin)\b|"
    r"(?:code|pin)\s*(?:is|[:：=])?\s*\d{4,8}(?!\d)|(?<!\d)\d{6}(?!\d)|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{5,}\.|"
    r"\b(?![a-f0-9]{40}\b)[A-Za-z0-9+/=_-]{40,}\b|-----BEGIN .*KEY|[\w+.-]{1,32}://[^/\s]+:[^/\s]+@)"
)


_EMAIL = re.compile(r"[\w.+-]{1,128}@[\w.-]{1,255}\.[a-zA-Z]{2,40}")
_CONTACT = re.compile(
    r"(?i)(?:https?://|www\.)[^\s<>]+|(?:\+?\d[\s().-]*){7,}|"
    r"(?:qq号|群号|账号|微信号?)\s*[:：=]?\s*[\w.-]+|@[^\s，。！？,;:]+"
)
_ISO_DATE = re.compile(r"(?<!\d)(20\d\d)[/-](\d{1,2})[/-](\d{1,2})(?!\d)")


def private_scope(settings):
    return f"{settings.bot_qq}:private:{settings.owner_qq}"


def configured(settings):
    return (
        all(type(i) is int and i > 0 for i in (settings.bot_qq, settings.owner_qq))
        and settings.bot_qq != settings.owner_qq
    )


def owner(settings, request):
    return (
        configured(settings)
        and request.kind == "private"
        and request.bot_id == settings.bot_qq
        and request.user_id == request.target_id == settings.owner_qq
    )


def options(conn, settings):
    return {
        **DEFAULTS,
        "epoch": 0,
        "invalid_before": 0,
        "revision": 0,
        "active": 0,
        **state(conn, _OPTIONS, private_scope(settings), {}),
    }


def change(conn, settings, config, **changes):
    if not configured(settings):
        raise ProfileError("请先配置主人账号。", 403)
    updated = {**config, **changes, "revision": config["revision"] + 1}
    conn.execute(
        "INSERT INTO state VALUES(?,?,?) ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
        (_OPTIONS, private_scope(settings), packed(updated)),
    )
    return updated


def clean(text, settings, *, limit=500, for_model=False):
    """Reject the entire input on a credential signal before truncation or any provider call."""
    if not isinstance(text, str) or not text.strip() or len(text) > 200_000:
        return ""
    value = unicodedata.normalize("NFKC", text)
    value = "".join(ch for ch in value if unicodedata.category(ch) != "Cf")
    try:
        value.encode()
    except UnicodeError:
        return ""
    if _SECRET.search(value) or _CREDENTIAL.search(value) or contains_private_link(value) or "[CQ:" in value:
        return ""
    for field in getattr(type(settings), "model_fields", {}):
        v = getattr(settings, field, None)
        if callable(getattr(v, "get_secret_value", None)):
            token = v.get_secret_value()
            if token and len(token) >= 6 and token in value:
                return ""
    # Keep JSON and ordinary line structure intact for validated model output.
    if for_model:
        return "" if "@" in value and _EMAIL.search(value) else value.strip()[:limit]
    if "@" in value:
        value = _EMAIL.sub(" ", value)
    value = _ISO_DATE.sub(r"\1年\2月\3日", value)
    value = _CONTACT.sub(" ", value)
    return redact_privacy(value, known_ids=(settings.bot_qq, settings.owner_qq), limit=limit)


class PrivateAuxiliary:
    """Serialize with the existing Qwen client and breaker, independently authorize every task."""

    def __init__(self, settings, db, hybrid, llm):
        self.settings, self.db, self.hybrid, self.llm = settings, db, hybrid, llm
        self.scope = private_scope(settings)

    def _ticket(self, task):
        if not configured(self.settings) or self.scope != private_scope(self.settings):
            raise Revoked()
        with closing(self.db.connect()) as conn:
            cfg = options(conn, self.settings)
            if state(conn, "features", "personal_agent", True) is not True:
                raise Revoked()
            master = state(conn, NS, str(self.settings.bot_qq), {})
            if task == "file" and not cfg["documents"]:
                raise Revoked()
            if task == "memory" and not (cfg["memory"] and cfg["learning"]):
                raise Revoked()
            enabled = (
                getattr(self.settings, "hybrid_enabled", False)
                and master.get("enabled", True)
                and cfg["private_qwen"]
                and cfg["qwen_" + task]
            )
            return cfg["revision"], master.get("revision"), bool(enabled)

    async def complete(
        self, task, system, text, *, max_tokens=600, decode=str, allowed=lambda: True, original=None
    ):
        if task not in TASKS:
            raise ValueError("Unknown private auxiliary task")
        ticket = self._ticket(task)

        def check():
            if task in {"mail", "meeting"}:
                from packages.core.mail_queue import can_process

                if not can_process():
                    raise Revoked()
            if not allowed() or ticket != self._ticket(task):
                raise Revoked()

        check()
        safe = clean(text, self.settings, limit=4300)
        if not safe or not clean(system, self.settings, limit=4096, for_model=True):
            raise UnsafePayload()
        if len(system) > 4096 or not 1 <= max_tokens <= 2000:
            raise UnsafePayload()

        def validate(raw):
            if not clean(raw, self.settings, limit=32000, for_model=True):
                raise UnsafePayload()
            result = decode(raw)
            if result is None:
                raise ValueError("Invalid private result")
            return result

        router = self.hybrid
        key = "private_" + task
        if ticket[2] and router is not None:
            reason = router._bypass(key)
            if router.active:
                reason = "busy"
            if router.mono() - router.last_foreground < 5:
                reason = "foreground"
            elapsed, usage = 0, None
            if not reason:
                check()
                call = LocalCall(system, {"text": safe}, max_tokens, validate)
                response, reason, elapsed, usage = await router._request(key, call, call.messages())
            check()
            chat_runtime.event(
                self.db,
                self.settings.bot_qq,
                0,
                "qwen_" + key,
                reason or "success",
                ms=elapsed * 1000,
                usage=usage,
            )
            if elapsed:
                measure(
                    "qwen",
                    elapsed * 1000,
                    outcome="failed" if reason else "ok",
                    input_tokens=usage[0] if usage else None,
                    output_tokens=usage[1] if usage else None,
                )
            if not reason:
                return response
        check()
        if not original and not getattr(self.llm, "configured", False):
            raise LLMUnavailable("私人辅助模型暂不可用。")
        start = time.monotonic()
        outcome = "failed"
        try:
            async with asyncio.timeout(45):
                raw = (
                    await original(safe)
                    if original
                    else await self.llm.complete(
                        [{"role": "system", "content": system}, {"role": "user", "content": safe}],
                        max_tokens=max_tokens,
                        temperature=0.1,
                        thinking="disabled",
                    )
                )
            check()
            result = validate(raw)
            outcome = "success"
            return result
        finally:
            measure("deepseek", (time.monotonic() - start) * 1000, outcome=outcome)
            chat_runtime.event(
                self.db,
                self.settings.bot_qq,
                0,
                "deepseek_" + key,
                outcome,
                ms=(time.monotonic() - start) * 1000,
            )
