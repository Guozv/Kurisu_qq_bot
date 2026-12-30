"""Topic hints for one compression pass. No new outbound calls or stored raw excerpts."""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass, field

from .group_context import suspect_summary
from .memory_privacy import redact_privacy
from .semantic_memory import terms

SCHEMA = """
CREATE TABLE IF NOT EXISTS group_topic_edges(
    bot INTEGER,gid INTEGER,message_id TEXT,parent TEXT NOT NULL,
    PRIMARY KEY(bot,gid,message_id),
    FOREIGN KEY(bot,gid,message_id) REFERENCES group_context_buffer(bot,gid,message_id) ON DELETE CASCADE
) WITHOUT ROWID;
"""
MAX_ACTIVE = 8
_FOLLOW = re.compile(r"^(?:那|所以|然后|改[到为成]|换[成到]|我也|还是|几点|在哪|就按|还有|再加)")
_ACCEPT = re.compile(
    r"^(?:我(?:也)?可以|可以[呀啊]?|算我一个|我也去|行[啊呀]?|好[呀啊的]?|加我一个|我报名)[。！! ]*$"
)
_INVITE = re.compile(r"要不|去.+[吗么]|有空吗|有人(?:来|去)|报名|谁(?:想|要|去|来)|约不约|[吗么][？?]?$")
_FILLER = re.compile(r"^(?:[哈啊嗯哦好]+|谢谢|收到|666+|\+1|[.。…]+)[。！! ]*$")
_NOISE = re.compile(
    r"周[一二三四五六末日天]|今天|昨天|明天|晚上|现在|刚才|一下|怎么样|我们|那就|我也|怎么|哪里|什么"
)
# These are lexical synonyms, never a whitelist of topics.
_VOCAB = {
    "显卡": r"显存|显卡|[gr]tx\s*\d|\b(?:GPU|CUDA|VRAM)\b|(?<!\d)[345]0[6789]0(?!\d)",
    "聚餐": r"聚餐|吃饭|约饭|吃火锅|饭局",
    "赛事": r"夺冠|加时赛|比赛|决赛|联赛",
    "会议": r"开会|例会|班会|会议|周会",
    "课程": r"课表|选课|上课|课程",
    "出行": r"出游|春游|订票|车票|出发|旅游",
}
_WORDS = {k: re.compile(v, re.I) for k, v in _VOCAB.items()}


def fingerprint(mid):
    return hashlib.blake2s(str(mid).encode("utf8", "replace"), digest_size=12).hexdigest()


def vocabulary(text):
    return {k for k, v in _WORDS.items() if v.search(text)}


def keywords(text):
    return {k for k in terms(_NOISE.sub(" ", text)) if len(k) > 1}


@dataclass
class Thread:
    key: str
    indices: list[int] = field(default_factory=list)
    members: set[int] = field(default_factory=set)
    terms: set[str] = field(default_factory=set)
    tags: set[str] = field(default_factory=set)
    last: float = 0
    invitation: float = 0


def score(thread, text, words, tags, user, stamp, similarity):
    """Explicit edges are handled first. Participant/recency alone never identify a topic."""
    delay = max(0, stamp - thread.last)
    if delay > 3600 or not text:
        return 0.0
    if tags and thread.tags and not thread.tags.intersection(tags):
        return 0.0
    if _ACCEPT.fullmatch(text) and thread.invitation and 0 <= stamp - thread.invitation <= 120:
        return 0.85 - (stamp - thread.invitation) / 2000
    shared = len(words & thread.terms)
    same = user in thread.members
    follow = same and delay <= 180 and _FOLLOW.search(text)
    tag = bool(thread.tags.intersection(tags))
    semantic = max(0.0, min(1.0, similarity))
    # Chinese embeddings have a positive background cosine. Require lexical agreement
    # below the semantic-only threshold rather than forcing unrelated messages together.
    if not shared and not tag and not follow and semantic < 0.72:
        return 0.0
    overlap = shared / max(1, min(len(words), len(thread.terms)))
    related = max(
        semantic if semantic >= 0.5 else 0.0,
        min(1.0, 0.6 + overlap) if shared else 0.0,
        0.92 if tag else 0.0,
        0.65 if follow else 0.0,
    )
    return 0.40 * related + 0.15 * same + 0.10 * max(0.0, 1 - delay / 1800) + 0.05 * max(overlap, int(tag))


async def cluster(source, semantic=None):
    texts = [r["text"] for r in source.transcript]
    vectors = None
    if semantic and semantic.ready and sum(bool(t) for t in texts) > 1:
        try:
            async with asyncio.timeout(0.30):
                vectors = await semantic.topic_vectors(texts)
        except Exception:
            # A slow, absent, or overloaded local encoder cannot block archival.
            vectors = None
    active, threads, parents = [], [], {}
    for i, (row, msg) in enumerate(zip(source.rows, source.transcript, strict=True)):
        user, stamp, text = row["speaker_id"], row["at"], msg["text"]
        words, tags = keywords(text), vocabulary(text)
        parent = parents.get(row.get("topic_parent"))
        chosen = None
        if parent:
            chosen, seq = parent
            msg["reply_to"] = f"M{seq}"
        elif not row.get("topic_parent"):
            choices = []
            for thread in reversed(active):
                similarity = 0.0
                if vectors is not None:
                    similarity = max(float(vectors[i] @ vectors[j]) for j in thread.indices[-3:])
                choices.append((score(thread, text, words, tags, user, stamp, similarity), thread))
            choices.sort(key=lambda pair: -pair[0])
            if choices and choices[0][0] >= 0.38:
                # An ambiguous "我可以" after multiple invitations must stay unassigned.
                if len(choices) == 1 or choices[0][0] - choices[1][0] > 0.025:
                    chosen = choices[0][1]
        if not chosen:
            chosen = Thread(f"T{len(threads) + 1}")
            threads.append(chosen)
        chosen.indices.append(i)
        if row["role"] == "user":
            chosen.members.add(user)
            if _INVITE.search(text):
                chosen.invitation = stamp
        if text and not _FILLER.fullmatch(text):
            chosen.terms.update(words)
            chosen.tags.update(tags)
        chosen.last = stamp
        if chosen in active:
            active.remove(chosen)
        active.append(chosen)
        active = active[-MAX_ACTIVE:]
        msg["thread"] = chosen.key
        parents[fingerprint(row["message_id"])] = (chosen, i + 1)
    return threads


def annotate(source, threads, old):
    """Relate a summary to local thread labels only for the synthesis pass."""
    if not threads:
        return {}
    related = set()
    anchors = keywords(old.get("text", ""))
    old_tags = vocabulary(old.get("text", ""))
    for hint in old.get("threads", []):
        old_tags.update(vocabulary(hint["title"]))
    refs = set(old.get("topic_refs", []))
    for thread in threads:
        if any(source.rows[i].get("topic_parent") in refs for i in thread.indices):
            related.add(thread.key)
        elif thread.tags & old_tags or len(anchors & thread.terms) >= 2:
            related.add(thread.key)
    return {"related_threads": sorted(related)} if related else {}


def metadata(source, threads, items):
    """Only opaque lookup keys and sanitized titles go to the expiring segment."""
    if not threads:
        return {}
    labels = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        for seq in item.get("evidence_seqs") or []:
            if type(seq) is int and 1 <= seq <= len(source.transcript):
                label = redact_privacy(item.get("topic", ""), known_ids=source.known_ids, limit=40)
                if label and not suspect_summary(label):
                    labels.setdefault(source.transcript[seq - 1]["thread"], label)
    result = []
    for thread in reversed(threads):
        if not thread.members:
            continue
        label = labels.get(thread.key) or "、".join(sorted(thread.tags)[:2])
        if not label:
            if len(thread.indices) < 2:
                continue
            label = "其他讨论"
        result.append(
            dict(title=label, count=len(thread.indices), people=len(thread.members), at=thread.last)
        )
        if len(result) == MAX_ACTIVE:
            break
    return {"threads": result, "topic_refs": [fingerprint(r["message_id"]) for r in source.rows]}


def related_participants(transcript, seq_to_uid, seqs, labels, participants):
    if not isinstance(participants, list) or not seqs or "thread" not in transcript[0]:
        return participants
    threads = {transcript[n - 1]["thread"] for n in seqs}
    allowed = {seq_to_uid[r["seq"]] for r in transcript if r["thread"] in threads}
    return [
        p
        for p in participants
        if isinstance(p, str)
        and len(hits := labels.get(p.strip().casefold(), ())) == 1
        and allowed.intersection(hits)
    ]


def continuation(query, background):
    """Use only already-visible short summaries to disambiguate an unquoted follow-up."""
    if not _FOLLOW.search(query) or not background:
        return ""
    tags = vocabulary(query)
    if not tags:
        return ""
    matching = [part for part in re.split(r"[。；;！!？?\n]", background) if tags & vocabulary(part)]
    if len(matching) != 1:
        return ""
    return redact_privacy(matching[0], limit=96)
