"""Shared privacy redaction helpers for group memory, archives, and profile summaries."""
from __future__ import annotations

import re
from collections.abc import Iterable

from packages.core.link_intent import (
    LinkIntentError,
    _PRIVATE_DATA,
    _PRIVATE_LINK,
    _XHS_SHARE,
    _split_untrusted,
    _strip_link_end,
    _validate_parameters,
    normalize_link_url,
)

PRIVATE_LINK_PLACEHOLDER = "[已隐藏私密链接]"
# Broad privacy URL scanner decoupled from strict business link extraction.
_PRIVACY_URL_RE = re.compile(
    r"https?://[^\s<>\"'`「」『』〈〉《》【】（）“”‘’，。！？、；：]+",
    re.I,
)
# Official short codes and xsec values are ASCII. Preserve an adjacent Chinese
# question that would otherwise be swallowed by the broad URL scanner.
_XHS_TAIL = re.compile(
    r"(?:https?://xhslink\.com/[a-z0-9/_-]+|[?&#]xsec_(?:token|source)=[a-z0-9%_~+./=-]+)"
    r"([\u3400-\u9fff]+)$", re.I,
)
_QQ_PREFIX_RE = re.compile(r"(?:QQ|qq|扣扣|企鹅号?)[\s:：#]*\d{5,13}")
_AT_QQ_RE = re.compile(r"@\d{5,13}(?!\d)")
_BARE_QQ_RE = re.compile(r"(?<!\d)\d{7,13}(?!\d)")
_ONLY_PUNCT_OR_DIGITS_RE = re.compile(r"^[\d\s\W_]+$")


def _normalize_ids(known_ids: Iterable[int | str] | None) -> tuple[str, ...]:
    if not known_ids:
        return ()
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in known_ids:
        if isinstance(raw, bool):
            continue
        if isinstance(raw, int):
            if raw <= 0:
                continue
            token = str(raw)
        elif isinstance(raw, str):
            token = raw.strip()
            if not token.isascii() or not token.isdecimal() or token == "0":
                continue
        else:
            continue
        if token not in seen:
            seen.add(token)
            cleaned.append(token)
    cleaned.sort(key=len, reverse=True)
    return tuple(cleaned)


def is_private_link_url(value: object) -> bool:
    """True if a URL carries credentials, private paths/params, fragment secrets, or token data."""
    if not isinstance(value, str):
        return False
    candidate = _strip_link_end(value.strip())
    if not candidate:
        return False
    if _XHS_SHARE.search(candidate):
        return True
    try:
        normalize_link_url(candidate)
    except LinkIntentError as exc:
        if str(exc) == _PRIVATE_LINK:
            return True
    try:
        parsed = _split_untrusted(candidate)
    except ValueError:
        return False
    if parsed.scheme.casefold() not in {"http", "https"} or not parsed.netloc:
        return False
    if "@" in parsed.netloc or _PRIVATE_DATA.search(candidate):
        return True
    try:
        _validate_parameters(parsed.path, parsed.query)
        if parsed.fragment:
            _validate_parameters(parsed.path, parsed.fragment)
    except LinkIntentError:
        return True
    return False


def contains_private_link(value: object) -> bool:
    """True if text contains any private/credentialed URL, regardless of preceding character."""
    if not isinstance(value, str) or "http" not in value.casefold():
        return False
    for match in _PRIVACY_URL_RE.finditer(value):
        if is_private_link_url(match.group(0)):
            return True
    return False


def redact_private_links(value: object, *, placeholder: str = PRIVATE_LINK_PLACEHOLDER) -> str:
    """Replace private/credentialed URLs while keeping normal public URLs and prose intact."""
    if not isinstance(value, str):
        return ""
    if "http" not in value.casefold():
        return value

    def _replace(match: re.Match[str]) -> str:
        raw = match.group(0)
        stripped = _strip_link_end(raw)
        suffix = raw[len(stripped):]
        if is_private_link_url(stripped):
            if _XHS_SHARE.match(stripped) and (tail := _XHS_TAIL.search(stripped)):
                suffix = tail[1] + suffix
            return placeholder + suffix
        return raw

    return _PRIVACY_URL_RE.sub(_replace, value)


def redact_privacy(value: object, *, known_ids: Iterable[int | str] = (), limit: int = 0) -> str:
    """Normalize whitespace and strip private links, explicit QQ/group/bot IDs, and QQ-like patterns."""
    if not isinstance(value, str):
        return ""
    text = " ".join(value.replace("\x00", "").split()).strip()
    if not text:
        return ""
    text = redact_private_links(text)
    for token in _normalize_ids(known_ids):
        text = re.sub(rf"(?<!\d){re.escape(token)}(?!\d)", "", text)
    text = _QQ_PREFIX_RE.sub("", text)
    text = _AT_QQ_RE.sub("", text)
    text = _BARE_QQ_RE.sub("", text)
    text = " ".join(text.split()).strip()
    return text[:limit] if limit > 0 else text


def safe_display_name(
    name: object,
    uid: int | None = None,
    *,
    known_ids: Iterable[int | str] = (),
    limit: int = 40,
) -> str:
    """Return a redacted display name, or empty string if missing or ID-like. Never falls back to UID."""
    if not isinstance(name, str):
        return ""
    raw = " ".join(name.replace("\x00", "").split()).strip()
    if not raw:
        return ""
    if uid is not None and raw == str(uid):
        return ""
    if raw.isascii() and raw.isdecimal():
        return ""
    ids = (*known_ids, uid) if uid is not None else known_ids
    cleaned = redact_privacy(raw, known_ids=ids, limit=limit)
    if not cleaned or _ONLY_PUNCT_OR_DIGITS_RE.fullmatch(cleaned):
        return ""
    return cleaned


def redact_list(
    values: object,
    *,
    known_ids: Iterable[int | str] = (),
    limit: int = 12,
    item_len: int = 32,
) -> list[str]:
    """Redact and deduplicate a list of short text items (keywords, topics, etc.)."""
    if not isinstance(values, (list, tuple, set)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in values:
        item = redact_privacy(raw, known_ids=known_ids, limit=item_len)
        if not item:
            continue
        key = item.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
        if limit > 0 and len(out) >= limit:
            break
    return out
