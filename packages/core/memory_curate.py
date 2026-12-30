"""Owner-only editorial operations. Caller owns authentication, scope and SQLite transaction."""

from __future__ import annotations

import json

from . import memory_candidates, memory_events
from .group_context import suspect_summary
from .group_memory_store import CATEGORIES
from .hybrid import _CONTACT, _CREDENTIAL
from .memory_privacy import contains_private_link, redact_privacy
from .profile_memory import ProfileError


def _integer(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise ProfileError("条目编号或版本无效。", 422)
    return value


def _row(store, conn, gid, ref):
    if not isinstance(ref, dict) or set(ref) != {"id", "version"}:
        raise ProfileError("需要条目编号和版本。", 422)
    row = store._lookup(conn, gid, _integer(ref["id"]))
    if not row or row["version"] != _integer(ref["version"]):
        raise ProfileError("条目已变化或已删除，请刷新再操作。", 409)
    current = store._public_row(row)
    if row["parent_id"] or current["status"] != "active" or current["conflict"]:
        raise ProfileError("请先处理分歧并确认当前版本。", 409)
    return row


def _fields(fields, ids):
    if (
        not isinstance(fields, dict)
        or set(fields) != {"topic", "category", "summary"}
        or fields["category"] not in CATEGORIES
    ):
        raise ProfileError("请填写主题、分类和正文。", 422)
    clean = {"category": fields["category"]}
    for key, limit in (("topic", 60), ("summary", 360)):
        value = fields[key]
        if not isinstance(value, str) or not 0 < len(value.strip()) <= limit:
            raise ProfileError("主题限 60 字，正文限 360 字，两项都要填写。", 422)
        if (
            contains_private_link(value)
            or _CONTACT.search(value)
            or _CREDENTIAL.search(value)
            or suspect_summary(value)
        ):
            raise ProfileError("请移除联系方式、私密链接或可疑指令。", 422)
        safe = redact_privacy(value, known_ids=ids)
        if not safe or safe != " ".join(value.split()):
            raise ProfileError("请使用称呼，移除群号、账号及私密信息。", 422)
        clean[key] = safe
    return clean


def _manual(fields, now, *, original=None, clear_people=False):
    values = dict(
        **fields,
        updated_at=now,
        confirmed_at=now,
        origin="owner",
        conflict=0,
        conflict_until=None,
        confidence=1.0,
        event_json="",
        expires_at=None,
        keywords_json="[]",
        evidence_ids_json="[]",
        evidence_speakers_json="[]",
        proofs_json="[]",
        support_count=0,
        source_segments_json="[]",
        event_key=original["event_key"] if original and original["topic"] == fields["topic"] else "",
    )
    if clear_people:
        values.update(
            subjects_json="[]", direct_participants_json="[]", speaker_names_json="[]", publisher=None
        )
    if fields["category"] in memory_events.CATEGORIES:
        event = memory_events.extract(fields["summary"], fields["topic"], now, trusted=True)
        # An unchanged calendar expression must not move to a new week after a spelling edit.
        if original and original["summary"] == fields["summary"] and memory_events.load(original):
            event = memory_events.load(original)
        values["end_at"] = now
        memory_events.write(values, event, replace=True)
    return values


def curate(store, conn, gid, payload):
    if not isinstance(payload, dict) or payload.get("action") not in ("edit", "merge", "split"):
        raise ProfileError("请选择编辑、合并或拆分。", 422)
    action = payload["action"]
    keys = {"action", "item", "fields"}
    if action != "edit":
        keys.add("other")
    if set(payload) != keys:
        raise ProfileError("操作参数无效。", 422)
    first = _row(store, conn, gid, payload["item"])
    second = _row(store, conn, gid, payload["other"]) if action == "merge" else None
    if second and second["id"] == first["id"]:
        raise ProfileError("请选择两条不同的记忆。", 422)
    if second and second["pinned"]:
        raise ProfileError("第二条已置顶，请先解除置顶或将其作为保留项。", 409)
    sources = [first, second] if second else [first]
    speakers = sorted({uid for row in sources for uid in json.loads(row["speakers_json"])})
    ids = store._base_known_ids(gid, speakers)
    fields = _fields(payload["fields"], ids)
    now = store.clock()
    values = _manual(
        fields, now, original=first, clear_people=action != "edit" or fields["category"] != first["category"]
    )
    values["speakers_json"] = json.dumps(speakers)
    topics = {fields["topic"], *(row["topic"] for row in sources)}
    if action == "split":
        other = _fields(payload["other"], ids)
        if fields["summary"] == other["summary"]:
            raise ProfileError("拆分后的两条正文需要不同。", 422)
        size = conn.execute(
            "SELECT count(*) FROM group_long_term_memories WHERE bot=? AND gid=?", (store.bot, gid)
        ).fetchone()[0]
        if size >= store.max_items:
            raise ProfileError("当前群的长期记忆已满，请先清理再拆分。", 409)
        topics.add(other["topic"])
        extra = _manual(other, now, clear_people=True)
        extra.update(
            start_at=first["start_at"], end_at=now, epoch=first["epoch"], speakers_json=json.dumps(speakers)
        )
        store._insert(conn, gid, extra)
    if second:
        values.update(start_at=min(first["start_at"], second["start_at"]), end_at=now)
        store._change(conn, second, {"status": "invalid", "conflict": 0, "conflict_until": None})
    store._change(conn, first, values)
    for topic in topics:
        memory_candidates.purge(conn, store.bot, gid, topic=topic)
    # Discard any extraction already in flight. Do not drop unrelated pending work.
    store._bump_epoch(gid, conn)
    memory_candidates.count(conn, store.bot, gid, now, "manual_" + action)
    return {"ok": True, "id": first["id"], "version": first["version"] + 1}
