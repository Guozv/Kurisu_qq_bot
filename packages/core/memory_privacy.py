"""Shared privacy redaction helpers for group memory, archives, and profile summaries."""
from __future__ import annotations

import re
from collections.abc import Iterable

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


def redact_privacy(value: object, *, known_ids: Iterable[int | str] = (), limit: int = 0) -> str:
    """Normalize whitespace and strip explicit QQ/group/bot IDs and QQ-like patterns."""
    if not isinstance(value, str):
        return ""
    text = " ".join(value.replace("\x00", "").split()).strip()
    if not text:
        return ""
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
