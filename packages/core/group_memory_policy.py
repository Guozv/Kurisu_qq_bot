"""Local checks for event identity, disputed facts and capacity management."""
from __future__ import annotations

import math
import re
import unicodedata

DAY = 86400
IMPORTANCE = {"fact": .8, "decision": .9, "event": .75, "knowledge": .8, "meme": .55, "discussion": .35}
_JOKE = re.compile(r"开(?:个)?玩笑|开玩笑的|说着玩|玩梗|整活|狗头|反串|仅供娱乐|别当真|just kidding|/s\b", re.I)
_CHANGE = re.compile(r"更正|订正|纠正|改(?:为|成|到|在|期|至)|换(?:到|成|为)|调整(?:为|到|至)|取消|作废|推迟|延期|说错|实际是|以.+为准")
_TIME = (
    re.compile(r"(?:星期|礼拜|周)[一二三四五六日天]"),
    re.compile(r"\d{1,2}月\d{1,2}[日号]"),
    re.compile(r"(?:\d{1,2}|[一二三四五六七八九十]{1,3})[时点](?:半|\d+分)?|\d{1,2}[:：]\d{2}"),
)
_TOPICAL_SUFFIX = re.compile(r"(?:的)?(?:计划|安排|通知|时间|约定|事宜|决定|更正|改期|地点|变更|方案|更新)+$")
_GENERIC_KEYS = frozenset({"事件", "聚会", "出行", "活动", "会议", "讨论", "团建", "聚餐", "项目", "活动安排"})


def number(value: object, fallback: float) -> float:
    if type(value) in (float, int) and -1e15 < value < 1e15 and math.isfinite(value):
        return float(value)
    return fallback


def fraction(value: object, fallback: float) -> float:
    return max(0., min(1., number(value, fallback)))


def normalized(value: str) -> str:
    return re.sub(r"[^\w+#]+", "", unicodedata.normalize("NFKC", value).casefold())


def same_event(row, *, topic: str, key: str, recent: bool, correction: bool) -> bool:
    """An explicit event identifier wins over similar words in different events."""
    previous_key = normalized(row["event_key"])
    key = normalized(key)
    exact = normalized(row["topic"]) == normalized(topic)
    if previous_key and key and previous_key != key:
        return False
    if not (recent or correction):
        return False
    if exact:
        return True
    if key and key == previous_key and key not in _GENERIC_KEYS and len(key) >= 3:
        return True
    if not correction:
        return False
    # A narrow alias match for explicit corrections with a distinctive event stem.
    first = _TOPICAL_SUFFIX.sub("", normalized(row["topic"]))
    second = _TOPICAL_SUFFIX.sub("", normalized(topic))
    return len(first) >= 3 and first == second and first not in _GENERIC_KEYS


def is_joke(text: str) -> bool:
    return bool(_JOKE.search(text))


def supports_correction(text: str, summary: str) -> bool:
    """A change verb alone is not evidence for the proposed new value."""
    if not _CHANGE.search(text) or re.search(r"[?？]|要不|听说|据说|如果|假如", text):
        return False
    for pattern in _TIME:
        if not set(pattern.findall(summary)) <= set(pattern.findall(text)):
            return False
    words = normalized(_CHANGE.sub("", text))
    proposed = normalized(_CHANGE.sub("", summary))
    return any(proposed[i:i + 2] in words for i in range(len(proposed) - 1))


def possible_conflict(old: str, new: str) -> bool:
    if normalized(new) == normalized(old):
        return False
    if _CHANGE.search(new):
        return True
    for pattern in _TIME:
        before, after = set(pattern.findall(old)), set(pattern.findall(new))
        if before and after and before.isdisjoint(after):
            return True
    return False


def retention(row, now: float) -> tuple:
    """Evict obsolete memories first. Ties favor the better-supported recent entry."""
    obsolete = row["status"] == "invalid" or (row["expires_at"] is not None and row["expires_at"] <= now)
    confirmed = row["confirmed_at"] or row["end_at"]
    recency = 1 / (1 + max(0., now - confirmed) / (90 * DAY))
    usage = min(1., math.log2(1 + row["access_count"]) / 4)
    strength = min(1., row["support_count"] / 5)
    score = (.30 * row["importance"] + .25 * row["confidence"] + .20 * recency +
             .15 * usage + .10 * strength)
    important = (row["status"] == "active" and row["category"] == "decision" and row["importance"] >= .75)
    return not obsolete, important and not obsolete, score, confirmed, row["id"]


def extracted_fields(item, *, transcript, seq_to_uid, labels, bot, end_at) -> dict:
    """Resolve model pointers against the actual transcript. Never accept an ID from model text."""
    requested = item.get("evidence_seqs")
    seqs = [seq for seq in requested if type(seq) is int and seq in seq_to_uid
            and seq_to_uid[seq] != bot and transcript[seq-1]["text"]] if isinstance(requested, list) else []
    evidence = {seq_to_uid[seq] for seq in seqs}

    def resolve(names):
        if not isinstance(names, list):
            return []
        result = set()
        for name in names:
            hits = labels.get(name.strip().casefold(), ()) if isinstance(name, str) else ()
            if len(hits) == 1:
                result.update(hits)
        return sorted(result - {bot})

    publisher_seq = item.get("publisher_seq")
    if type(publisher_seq) is not int or publisher_seq not in seqs:
        publisher_seq = None
    text = transcript[publisher_seq - 1]["text"] if publisher_seq else ""
    from . import memory_events
    requested_change = item.get("correction") is True or (
        item.get("category") in memory_events.CATEGORIES and memory_events.changed(text)
    )
    explicit = supports_correction(text, item["summary"])
    validity = item.get("valid_days")
    return {
        "evidence_seqs": seqs,
        "evidence_speakers": sorted(evidence),
        "subjects": resolve(item.get("subjects")),
        "direct_participants": resolve(item.get("participants")),
        "publisher": seq_to_uid.get(publisher_seq),
        "event_key": item.get("event_key"),
        "correction": requested_change and explicit,
        "uncertainty":item.get("_uncertain",""),
        "joke": item.get("joke") is True or any(is_joke(transcript[s - 1]["text"]) for s in seqs),
        "conflict": item.get("conflict") is True or (requested_change and not explicit),
        "importance": item.get("importance"),
        "confidence": item.get("confidence"),
        "expires_at": end_at + validity * DAY if type(validity) is int and 0 < validity <= 3650 else None,
    }
