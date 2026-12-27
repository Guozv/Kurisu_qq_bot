"""Read-only admin projections for scoped profile and shared group memory."""

import json
from collections import Counter
from contextlib import closing

from packages.core.group_context import suspect_summary
from packages.core.memory_privacy import redact_privacy, safe_display_name
from packages.core.profile_memory import LABELS, ProfileError, number


def _member_directory(store, gid, short, long):
    """Include cached members without profiles and remembered members missing from the cache."""
    profile = store.profiles.get_group(gid)
    bases = profile["members"]
    roster = {str(item["id"]): item for item in store.cache(f"members:{gid}")["items"]}
    short_counts = Counter(uid for seg in short["segments"] for uid in set(seg["speakers"]))
    long_counts = long.source_counts(gid)
    with closing(store.db.connect()) as conn:
        docs = {
            str(row["uid"]): json.loads(row["value"])
            for row in conn.execute(
                "SELECT uid,value FROM profile_documents WHERE bot=? AND gid=? AND uid>0", (store.bot, gid)
            )
        }
    keys = set(roster) | set(bases) | set(docs) | set(map(str, short_counts)) | set(map(str, long_counts))
    members = {}
    for key in keys:
        if not key.isascii() or not key.isdecimal() or not 0 < int(key) < 2**63:
            continue
        uid = int(key)
        base, cached, doc = bases.get(key, {}), roster.get(key, {}), docs.get(key, {})
        name = cached.get("name") or base.get("card") or base.get("nickname") or f"成员 {key}"
        visible = store.profiles.memory._visible(doc) if doc.get("facts") else []
        history = doc.get("history") or {}
        has_profile = bool(base or visible or history.get("items") or history.get("summary"))
        members[key] = {
            "id": key, "name": name, "has_profile": has_profile,
            "in_directory": key in roster or key in bases,
            "facts": len(visible), "history_count": len(history.get("items") or []),
            "short_count": short_counts[uid], "long_count": long_counts[uid],
            "aliases": list(dict.fromkeys([*base.get("aliases", []), *(f["alias"] for f in visible if f.get("alias"))])),
            "nickname": base.get("nickname") or cached.get("nickname", ""),
            "card": base.get("card") or cached.get("card", ""),
        }
    return members


def _profile(store, gid, uid):
    memory = store.profiles.memory
    detail = memory.detail(gid, uid)
    doc = detail["document"]
    history = doc.get("history") or {}
    ids = (gid, uid, store.bot, store.settings.owner_qq)

    def clean(value):
        value = redact_privacy(value, known_ids=ids, limit=1000)
        return "" if suspect_summary(value) else value

    def entries(facts):
        return [
            {
                "text": content, "kind": LABELS.get(item.get("kind"), "信息"),
                "source": item.get("source", "auto"), "pinned": bool(item.get("pinned")),
                "at": item.get("archived_at") or item.get("updated_at") or 0,
            }
            for item in facts
            if isinstance(item, dict) and (content := clean(item.get("text")))
        ]

    # Project only visible profile text. Never return quotes, chat buffers,
    # learning inbox entries, deleted facts or rollback snapshots.
    active = sorted(memory._visible(doc), key=lambda f: (not f.get("pinned"), -f.get("updated_at", 0)))
    return {
        "bio": clean(detail["base"].get("bio")), "active": entries(active),
        "history_summary": clean(history.get("summary")),
        "history": entries(reversed(history.get("items") or [])),
        "learning": detail["learning_active"],
    }


def memory_view(store, archive, long, gid, *, member=None, member_query="", member_offset=0,
                query="", category="", offset=0):
    gid = store.require_group(gid)
    uid = number(member) if member is not None else None
    if not 0 <= member_offset <= 100000 or len(member_query) > 100:
        raise ProfileError("成员查询参数无效。")
    short = archive.status(gid)
    directory = _member_directory(store, gid, short, long)
    result = {"group_id": str(gid), "member": None}
    if uid is not None:
        if str(uid) not in directory:
            raise ProfileError("本群没有这位成员的资料。", 404)
        result["member"] = directory[str(uid)]
        result["profile"] = _profile(store, gid, uid)
    else:
        match = member_query.strip().casefold()
        listing = [
            m for m in directory.values()
            if any(match in field.casefold() for field in (m["name"], m["nickname"], m["card"], m["id"], *m["aliases"]))
        ]
        listing.sort(key=lambda m: (m["id"] != match, not m["has_profile"], -m["long_count"], m["name"], int(m["id"])))
        result["members"] = {
            "total": len(listing), "offset": member_offset, "items": listing[member_offset:member_offset + 12],
            "profile_count": sum(m["has_profile"] for m in directory.values()), "count": len(directory),
        }

    # A rolling summary can cover many different members. Never attach the
    # group-wide prose to a single member, even if that member has no matches.
    segments = []
    for seg in short["segments"]:
        if uid is not None and uid not in seg["speakers"]:
            continue
        names = [
            name for raw in seg.get("speaker_names") or []
            if (name := safe_display_name(raw, known_ids=(store.bot, gid, *seg["speakers"])))
        ]
        segments.append({
            "text": seg["text"], "start_at": seg.get("start_at", seg["end_at"]), "end_at": seg["end_at"],
            "participants": names[:10],
        })
    result["short"] = {
        "summary": short["summary"] if uid is None else "", "segments": segments,
        "updated_at": short["updated_at"] if uid is None else max((s["end_at"] for s in segments), default=0),
        "ttl_hours": archive.short_ttl_seconds / 3600,
    }
    if uid is None:
        result["short"].update(buffered_count=short["buffered_count"], cutoff_at=short["cutoff_at"], error=short["error"])
    result["long"] = long.list_items(gid, member_id=uid, query=query, category=category, offset=offset, limit=30)
    store.require_group(gid)
    return result
