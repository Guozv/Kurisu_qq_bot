"""Local provenance, independence and retention policy for group claims."""

from __future__ import annotations

import hashlib
import json
import re

from .group_memory_policy import DAY, fraction, normalized

ORIGINS = frozenset(
    {"legacy", "self", "observed", "reported", "evidenced", "owner", "meme", "uncertain", "suggestion"}
)
_REPOST = re.compile(r"^(?:(?:转发|转自|引用|复读|原文|搬运)(?:自)?[:：\s]+|[>＞]\s*)+")
_SELF = re.compile(r"(?:^|[。！!，,;；\s])(?:我(?!们)|本人|俺|咱自己)")
_TEMP = re.compile(r"再也不|气死|气疯|刚(?:刚|才)?输|上头了|破防|气话|不玩了|摔键盘|退游了")
_OTHER = re.compile(r"^(?:他|她|有人|听说|据说|小.说|转发|转述|引用)")
_HASH = re.compile("[0-9a-f]{32}")


def fingerprint(text):
    """Use the same key for a copied utterance even when a different account forwards it."""
    canonical = normalized(_REPOST.sub("", text.strip()))
    return hashlib.blake2s(canonical.encode(), digest_size=16).hexdigest() if canonical else ""


def proof(messages, seqs, publisher, by_seq, category, uncertain):
    sources = [messages[n - 1]["text"] for n in seqs]
    if uncertain:
        origin = "reported" if uncertain == "hearsay" else "uncertain"
    elif category == "meme":
        origin = "meme"
    elif not sources:
        origin = "legacy"
    elif (
        category == "fact"
        and publisher
        and any(by_seq[n] == publisher and _SELF.search(messages[n - 1]["text"]) for n in seqs)
    ):
        origin = "self"
    elif category == "fact" and any(_OTHER.search(s) for s in sources):
        origin = "observed"
    else:
        origin = "evidenced"
    return {"origin": origin, "proofs": list(dict.fromkeys(key for s in sources if (key := fingerprint(s))))}


def confidence(origin, count, model, *, disputed=False):
    # Count only independent inputs. The provider's estimate can move the result by at most .08.
    if origin == "owner":
        return 1.0
    bases = {
        "self": 0.79,
        "observed": 0.43,
        "evidenced": 0.65,
        "meme": 0.53,
        "legacy": 0.45,
        "reported": 0.29,
        "uncertain": 0.28,
    }
    result = bases.get(origin, 0.4) + min(3, max(0, count - 1)) * 0.06 + fraction(model, 0.5) * 0.08
    if disputed or origin in {"reported", "uncertain", "suggestion"}:
        result = min(result, 0.42)
    return round(min(0.96, result), 3)


def initialize(values, raw):
    keys = list(dict.fromkeys(k for k in raw.get("proofs", []) if isinstance(k, str) and _HASH.fullmatch(k)))
    origin = raw.get("origin")
    if not isinstance(origin, str) or origin not in ORIGINS or origin == "owner":
        origin = "evidenced" if keys or values["support_count"] else "legacy"
    if raw.get("uncertainty"):
        origin = "reported" if raw["uncertainty"] == "hearsay" else "uncertain"
    count = len(keys) if keys else values["support_count"]
    values.update(
        origin=origin,
        proofs_json=json.dumps(keys),
        support_count=count,
        confidence=confidence(origin, count, raw.get("confidence"), disputed=raw.get("conflict")),
    )
    if origin in {"reported", "uncertain", "suggestion"}:
        expires = values["end_at"] + 7 * DAY
        values["expires_at"] = min(values.get("expires_at") or expires, expires)
    elif not values["expires_at"] and origin not in {"legacy", "owner"}:
        category = values["category"]
        if category == "discussion":
            values["expires_at"] = values["end_at"] + (30 + round(60 * values["importance"])) * DAY
        elif category == "meme":
            values["expires_at"] = values["end_at"] + 90 * DAY
        elif category == "fact" and origin == "observed":
            values["expires_at"] = values["end_at"] + 90 * DAY


def duplicate(previous, values):
    keys = set(json.loads(values["proofs_json"]))
    if keys and keys.issubset(json.loads(previous["proofs_json"])):
        return True
    refs = set(json.loads(values["evidence_ids_json"]))
    return bool(refs and refs.issubset(json.loads(previous["evidence_ids_json"])))


def combine(previous, values, *, model=None):
    old_keys = json.loads(previous["proofs_json"])
    new_keys = json.loads(values["proofs_json"])
    previous_origin = previous["origin"]
    if previous_origin in {"owner", "self"}:
        values["origin"] = previous_origin
    if old_keys or new_keys:
        union = list(dict.fromkeys([*old_keys, *new_keys]))
        values["proofs_json"] = json.dumps(union)
        values["support_count"] = len(union)
    values["confidence"] = confidence(values["origin"], values["support_count"], model)
    if previous_origin == "owner" and previous["category"] == "fact":
        values["expires_at"] = None
    elif values["category"] == "meme" and new_keys:
        span = min(365, 90 + 30 * max(0, values["support_count"] - 1))
        values["expires_at"] = max(values["expires_at"] or 0, values["end_at"] + span * DAY)
    elif values["category"] == "discussion" and new_keys:
        values["expires_at"] = max(
            values["expires_at"] or 0, values["end_at"] + min(90, 30 + 15 * values["support_count"]) * DAY
        )


def profile_signal(text):
    if _TEMP.search(text):
        return "temporary"
    if _OTHER.search(text):
        return "observed"
    return ""


def effective_trust(row, now):
    """A read never refreshes evidence time or confidence."""
    if row["origin"] == "owner":
        return 1.0
    half_days = {"discussion": 45, "event": 60, "decision": 120, "meme": 180, "knowledge": 240, "fact": 365}
    elapsed = max(0.0, now - row["confirmed_at"]) / DAY
    decay = 1 / (1 + elapsed / half_days.get(row["category"], 90))
    return row["confidence"] * decay * (0.5 if row["conflict"] else 1.0)
