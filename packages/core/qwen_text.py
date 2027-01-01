"""Credential boundaries for opt-in Qwen inputs. This module never handles QQ output."""

from __future__ import annotations

import re
import unicodedata

from .memory_privacy import PRIVATE_LINK_PLACEHOLDER, redact_private_links

HIDDEN = "[已隐藏凭据]"
# A standalone word like "token" is not a credential. Match concrete value formats,
# before truncating text, so neither chat jargon nor a single old post vetoes a batch.
_BLOB = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)"
    r"|(?:cookie|set-cookie|authorization|proxy-authorization)\s*[:：=][^\r\n]+"
    r"|(?:bearer|basic)\s+[a-z0-9_./~+=-]+"
    r"|(?<![a-z0-9])(?:sk-|gh[pousr]_|github_pat_|xox[baprs]-)[a-z0-9_-]{6,}"
    r"|eyJ[\w-]{5,}\.[\w-]+\.[\w-]+",
    re.I | re.S,
)
_KEY = (
    r"(?:api[ _-]?key|(?:access[ _-]?|refresh[ _-]?|id[ _-]?)?token|(?:client[ _-]?)?secret"
    r"|password|passwd|session(?:id)?|authorization|cookie|otp|验证码|动态码|校验码|短信码|密码|口令|授权码|私钥|密钥)"
)
_CODE_LABEL = (
    r"(?:验证码|动态码|校验码|短信码|安全码|认证码|登录码|一次性密码|otp|passcode|pin code"
    r"|(?:verification|security|login|verify|sign.in|authentication|sms|email) code)"
)
_CODE_DIGITS = r"[0-9](?:[ -]?[0-9]){3,11}(?![a-z0-9])"
_ASSIGNMENT = re.compile(
    rf"""{_CODE_LABEL}["']?\s*(?:是|为|is)?\s*[:：=]?\s*(?:{_CODE_DIGITS}|[a-z0-9-]{{4,12}}(?![a-z0-9-]))"""
    rf"|{_CODE_DIGITS}\s*(?:是|为|is)\s*(?:你的|您的|your )?{_CODE_LABEL}"
    rf"""|{_KEY}["']?\s*(?:[:：=]|是|为)\s*(?:"[^"\n]*"|'[^'\n]*'|[^\s，。！？；、<>]+)"""
    r"|(?:密码|口令|授权码|私钥|密钥)[a-z0-9_./~+=!-]{3,}"
    r"|(?:密码|口令|授权码|私钥|密钥|password|passwd|api[ _-]?key|sessionid)\s+[^\s，。！？；、<>]+"
    r"|(?:token|secret)\s+[a-z0-9_./~+=-]{12,}",
    re.I,
)
_KEY_FIELD = re.compile(_KEY, re.I)
_BARE_FIELD = re.compile(rf"(?<![a-z]){_KEY}(?![a-z]|\s*[:=：]|\s+[a-z0-9_./~+-])", re.I)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200f\u2060\ufeff]")


def plain_text(text: str, settings=None, limit=0) -> str:
    if not isinstance(text, str):
        raise TypeError("Qwen text must be a string")
    value = _CONTROL.sub("", text)
    # Preserve ordinary typography. Use compatibility normalization only to
    # recognize an otherwise concealed credential or private URL.
    normalized = unicodedata.normalize("NFKC", value)
    if normalized != value and (
        _BLOB.search(normalized)
        or _ASSIGNMENT.search(normalized)
        or redact_private_links(normalized) != normalized
    ):
        value = normalized
    if settings is not None:
        for field in getattr(type(settings), "model_fields", {}):
            secret = getattr(getattr(settings, field, None), "get_secret_value", None)
            if callable(secret):
                token = secret()
                if isinstance(token, str) and len(token) >= 6:
                    value = value.replace(token, HIDDEN)
    value = redact_private_links(value)
    value = _BLOB.sub(HIDDEN, value)
    value = _ASSIGNMENT.sub(HIDDEN, value).strip()
    return value[:limit] if limit else value


def clean_fields(value):
    """Cover bypasses such as custom labels. Do not scan JSON syntax as prose."""
    if isinstance(value, dict):
        return {k: HIDDEN if _KEY_FIELD.fullmatch(str(k)) else clean_fields(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_fields(v) for v in value]
    if isinstance(value, str):
        return plain_text(value)
    return value


def has_content(value: str) -> bool:
    return bool(value.replace(HIDDEN, "").replace(PRIVATE_LINK_PLACEHOLDER, "").strip())


def hide_labels(text: str) -> str:
    """Permit ordinary field names, never discard a key label and expose its value."""
    return _BARE_FIELD.sub("[…]", text.replace(HIDDEN, "[…]"))


def has_credential(value: str, settings) -> bool:
    """Only check for actual secrets, not whitespace or differences in typography."""
    cleaned = plain_text(value.replace(HIDDEN, " ").replace(PRIVATE_LINK_PLACEHOLDER, " "), settings)
    return HIDDEN in cleaned or PRIVATE_LINK_PLACEHOLDER in cleaned
