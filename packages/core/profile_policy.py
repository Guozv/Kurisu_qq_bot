"""Lifetimes, confirmation and topical selection for individual profile facts."""
from __future__ import annotations

import re
import unicodedata

DAY = 86400
DAYS = {"preference": 180, "observation": 90, "joke": 90, "recent": 14, "temporary": 1}
SHORT_LIVED = frozenset({"recent", "temporary"})
_PREFERENCE = re.compile(r"喜欢|喜爱|偏好|爱好|讨厌|钟爱|爱用|惯用|更爱|偏爱|倾向于")
_TEMPORARY = re.compile(r"今天|今晚|今早|今儿|此刻|刚刚|现在正在|这会儿|一会儿|临时|等会儿")
_RECENT = re.compile(r"最近|近期|这几天|这周|本周|这段时间|这阵子|这两天|本月")
_JOKE = re.compile(r"开(?:个)?玩笑|说着玩|玩梗|反串|狗头|别当真")
_HAN = re.compile(r"[\u3400-\u9fff]+")
_WORD = re.compile(r"[a-z0-9][a-z0-9+#_-]*")


def classify(kind: str, value: str) -> str:
    if _JOKE.search(value):
        return "joke"
    if kind in {"fact", "preference", "recent"} and _TEMPORARY.search(value):
        return "temporary"
    if kind in {"fact", "preference"} and _RECENT.search(value):
        return "recent"
    if kind == "fact" and _PREFERENCE.search(value):
        return "preference"
    return kind


def lifetime(kind: str, days=None) -> int:
    if kind == "recent" and type(days) is int:
        return max(7, min(30, days)) * DAY
    return DAYS.get(kind, 0) * DAY


def expires_at(fact: dict):
    expiry = fact.get("expires_at")
    if fact.get("pinned") or fact.get("source") == "owner":
        return None
    if expiry:
        return expiry
    if protected(fact):
        return None
    # v1 omitted an expiry on stable preferences. Anchor migration to evidence, never to read time.
    kind = classify(fact.get("kind"), fact.get("text", ""))
    if "first_at" not in fact and kind in DAYS and fact.get("updated_at"):
        return fact["updated_at"] + lifetime(kind)
    return None


def protected(fact: dict) -> bool:
    return fact.get("pinned") or fact.get("source") != "auto" or fact.get("status") == "deleted"


def canonical(value: str) -> str:
    compact = re.sub(r"[\s。，、！：!?？,.:;；]+", "", unicodedata.normalize("NFKC", value).casefold())
    return re.sub(r"^(?:本人|自己|我)?(?:喜欢|喜爱|偏好|爱好)", "喜欢", compact)


def match(facts, proposal):
    """Match protected topics before looking for an alternate wording of the same fact."""
    topic, value = canonical(proposal["topic"]), canonical(proposal["text"])
    matches = (f for f in facts if canonical(f["topic"]) == topic or canonical(f["text"]) == value)
    return max(matches, key=protected, default=None)


def consolidate(old, proposal: dict) -> dict | None:
    """Repeated message IDs never promote a candidate or extend a deadline."""
    if old and protected(old):
        return None
    if old and old["kind"] != "joke" and proposal["kind"] == "joke":
        return None
    if old and old["kind"] not in SHORT_LIVED and proposal["kind"] == "temporary":
        # An exception today is not evidence that a stable preference changed.
        return None
    same = old and canonical(old["text"]) == canonical(proposal["text"])
    evidence = {e["message_id"]: e for e in (old.get("evidence", []) if same else [])
                if e.get("message_id") and type(e.get("at")) in (int, float)}
    previous_count = len(evidence)
    for item in proposal["evidence"]:
        # Collapse rapid self-repetition. A new original statement outside the echo window
        # can independently corroborate a preference. Provider replay of the same ID never can.
        key = item.get("support_key")
        if key and any(other.get("support_key")==key and abs(other["at"]-item["at"])<600
                       for other in evidence.values()):
            continue
        evidence.setdefault(item["message_id"], item)
    if len(evidence) == previous_count:
        return None
    if old:
        proposal.update(id=old["id"], topic=old["topic"])
    first_at = min(e["at"] for e in evidence.values())
    proposal["first_at"] = min(first_at, old.get("first_at") or first_at) if same else first_at
    proposal["evidence"] = sorted(evidence.values(), key=lambda e: e["at"])[-4:]
    kind = proposal["kind"]
    if kind in {"preference", "observation", "joke"} and len(evidence) < 2:
        proposal["status"] = "candidate"
    if kind == "recent":
        # Only confirmations on different days can turn a recent pattern into a habit.
        days = {int((e["at"] + 8 * 3600) // DAY) for e in evidence.values()}
        if (same and old["kind"] in {"observation", "preference"}) or (len(evidence) >= 3 and len(days) >= 2):
            proposal["kind"] = "preference" if _PREFERENCE.search(proposal["text"]) else "observation"
            proposal["expires_at"] = proposal["updated_at"] + lifetime(proposal["kind"])
    return proposal


def terms(text: str) -> set[str]:
    folded = text.casefold()
    words = set(_WORD.findall(folded))
    for segment in _HAN.findall(folded):
        words.update(segment[i:i+2] for i in range(len(segment)-1))
    # A local model question may use no literal words from the member's hardware profile.
    if re.search(r"本地模型|本地大模型|离线推理|量化|显存|显卡|gpu|[nr]tx|[3-5]0[5-9]0|cuda|llama|ollama", folded):
        words.add("显卡硬件")
    return words


def render(facts, labels, bio: str, *, query: str, limit: int) -> str:
    """Reserve independent space for human edits before ranking other facts by topic."""
    query_terms = terms(query)

    def rank(f):
        common = query_terms & terms(f.get("topic", "") + " " + f["text"]) if query_terms else ()
        return -len(common), not f.get("pinned"), -f.get("updated_at", 0)

    manual, automatic, seen = [], [], set()
    for fact in sorted(facts, key=lambda f: (not protected(f), *rank(f))):
        key = canonical(fact["text"])
        if not key or key in seen:
            continue
        seen.add(key)
        target = manual if protected(fact) else automatic
        target.append(f"{labels[fact['kind']]}：{fact['text']}")
    if not (manual or automatic):
        return bio[:limit]
    sections = [s for s in (bio, "；".join(manual), "；".join(automatic)) if s]
    remaining = limit - len(sections) + 1
    # Redistribute unused space from short sections instead of truncating the next one.
    parts = [""] * len(sections)
    for count, idx in enumerate(sorted(range(len(sections)), key=lambda i: len(sections[i]))):
        parts[idx] = sections[idx][:remaining // (len(sections) - count)]
        remaining -= len(parts[idx])
    return "；".join(parts)
