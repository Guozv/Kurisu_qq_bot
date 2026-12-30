"""Recreate the same message numbering and local attribution for extraction and repair."""

import re
from datetime import datetime
from zoneinfo import ZoneInfo

from . import group_memory_policy, memory_topics, memory_lifecycle
from .group_memory_store import CATEGORY_SET
from .memory_privacy import redact_list, redact_privacy, safe_display_name


_EMPTY = re.compile(r"(?:\s*\[(?:图片|动画表情|语音|视频|文件|表情|分享卡片)\]\s*)+")


def _body(text, known_ids):
    clean = redact_privacy(text, known_ids=known_ids, limit=500)
    return "" if _EMPTY.fullmatch(clean) else clean


class Source:
    def __init__(self, archive, gid, usable, valid_old):
        self.bot = archive.bot
        self.rows = usable
        batch_speakers: list[int] = []
        for r in usable:
            uid = int(r["speaker_id"])
            if uid != archive.bot and uid > 0 and uid not in batch_speakers:
                batch_speakers.append(uid)
        old_speakers = [uid for seg in valid_old for uid in (seg.get("speakers") or [])]
        known_ids = archive._base_known_ids(gid, (*batch_speakers, *old_speakers))

        anon_labels: dict[int, str] = {}
        label_to_uid: dict[str, set[int]] = {}
        uid_to_display_name: dict[int, str] = {}
        batch_names: list[str] = []
        seen_names: set[str] = set()
        speaker_label_by_uid: dict[int, str] = {}

        for uid in batch_speakers:
            anon_labels[uid] = f"群友{len(anon_labels) + 1}"
            label_to_uid.setdefault(anon_labels[uid].casefold(), set()).add(uid)

        for r in usable:
            uid = int(r["speaker_id"])
            if uid == archive.bot or uid <= 0:
                continue
            sname = safe_display_name(r["speaker_name"], uid, known_ids=known_ids, limit=40)
            if sname:
                label_to_uid.setdefault(sname.casefold(), set()).add(uid)
                speaker_label_by_uid.setdefault(uid, sname)
                uid_to_display_name.setdefault(uid, sname)
                if sname.casefold() not in seen_names:
                    seen_names.add(sname.casefold())
                    batch_names.append(sname)
            else:
                speaker_label_by_uid.setdefault(uid, anon_labels[uid])

        zone = ZoneInfo("Asia/Shanghai")
        seq_to_uid: dict[int, int] = {}
        transcript = []
        for seq_idx, r in enumerate(usable, 1):
            uid = int(r["speaker_id"])
            seq_to_uid[seq_idx] = uid
            transcript.append(
                {
                    "seq": seq_idx,
                    "id": f"M{seq_idx}",
                    "time": datetime.fromtimestamp(float(r["at"]), tz=zone).strftime("%m-%d %H:%M"),
                    "speaker": "机器人"
                    if r["role"] == "assistant"
                    else speaker_label_by_uid.get(uid, "群友"),
                    "text": _body(r["text"], known_ids),
                }
            )
        self.routing = {
            "speaker_aliases": {seq: anon_labels.get(uid, "机器人") for seq, uid in seq_to_uid.items()},
            "speaker_names": {anon_labels[uid]: name for uid, name in uid_to_display_name.items()},
        }
        self.speakers, self.names = batch_speakers, batch_names
        self.transcript, self.known_ids = transcript, known_ids
        self.anon_labels, self.labels = anon_labels, label_to_uid
        self.seq_to_uid = seq_to_uid

    def resolve(self, ltm_raw, quiet, synthesis_old):
        usable, batch_speakers = self.rows, self.speakers
        start_at, end_at = usable[0]["at"], usable[-1]["at"]
        anon_labels, label_to_uid = self.anon_labels, self.labels
        transcript, known_ids, seq_to_uid = self.transcript, self.known_ids, self.seq_to_uid
        anon_set = {v.casefold() for v in anon_labels.values()}

        ltm_source_speakers: list[int] = list(batch_speakers)
        for seg in synthesis_old:
            for uid in seg.get("speakers") or []:
                if (
                    isinstance(uid, int)
                    and not isinstance(uid, bool)
                    and uid != self.bot
                    and uid > 0
                    and uid not in ltm_source_speakers
                ):
                    ltm_source_speakers.append(uid)

        ltm_entries = []
        if ltm_raw:
            for item in ltm_raw[:3]:
                if not isinstance(item, dict):
                    continue
                cat = str(item.get("category") or "discussion").strip().casefold()
                if cat not in CATEGORY_SET:
                    cat = "discussion"
                if quiet and cat not in {"fact", "event", "decision"}:
                    continue
                seq_refs = item.get("evidence_seqs")
                if isinstance(seq_refs, list) and all(type(n) is int and 1<=n<=len(transcript) for n in seq_refs):
                    item = {**item,"participants":memory_topics.related_participants(
                        transcript,seq_to_uid,seq_refs,label_to_uid,item.get("participants"))}
                relations = group_memory_policy.extracted_fields(
                    item,
                    transcript=transcript,
                    seq_to_uid=seq_to_uid,
                    labels=label_to_uid,
                    bot=self.bot,
                    end_at=end_at,
                )
                seqs = relations.pop("evidence_seqs")
                if not seqs and (quiet or item.get("evidence_seqs")):
                    # Legacy summaries without pointers retain conservative erasure only.
                    # Bot-only citations never add support to an existing claim.
                    continue
                topic_clean = redact_privacy(item.get("topic", ""), known_ids=known_ids, limit=60)
                summary_clean = redact_privacy(item.get("summary", ""), known_ids=known_ids, limit=360)
                keywords_clean = redact_list(
                    item.get("keywords", []), known_ids=known_ids, limit=12, item_len=32
                )

                # Reset linkage ALWAYS uses the complete untruncated human speaker set of the
                # current source batch plus the historical segments actually sent to the model
                # (`surviving_old`) so `#memory reset me` never leaks cross-batch inherited,
                # pronoun-referenced, or omitted members. Display names strictly reflect
                # model-confirmed participants only.
                display_names: list[str] = []
                seen_disp: set[str] = set()
                raw_participants = item.get("participants")
                if isinstance(raw_participants, list) and raw_participants:
                    for pname in raw_participants:
                        if not isinstance(pname, str):
                            continue
                        cleaned = safe_display_name(pname, known_ids=known_ids, limit=40)
                        if not cleaned or cleaned == "机器人":
                            continue
                        hits = label_to_uid.get(cleaned.casefold())
                        if (
                            hits
                            and cleaned.casefold() not in anon_set
                            and cleaned.casefold() not in seen_disp
                        ):
                            seen_disp.add(cleaned.casefold())
                            display_names.append(cleaned)
                ltm_entries.append(
                    {
                        "topic": topic_clean,
                        "category": cat,
                        "summary": summary_clean,
                        "keywords": keywords_clean,
                        "speakers": list(ltm_source_speakers),
                        "speaker_names": display_names[:12],
                        **relations,
                        **memory_lifecycle.proof(transcript,seqs,relations["publisher"],seq_to_uid,
                                                 cat,relations["uncertainty"]),
                        "evidence_ids": [usable[seq - 1]["message_id"] for seq in seqs],
                        "source_segments": [s["last_id"] for s in synthesis_old if s.get("last_id")],
                        "event_reference": max((usable[q-1]["at"] for q in seqs),default=end_at),
                        "start_at": start_at,
                        "end_at": end_at,
                    }
                )

        return ltm_entries, ltm_source_speakers
