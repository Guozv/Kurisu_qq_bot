"""Authorized group memory views, versioned review and local recall preview."""

import json
from collections import Counter
from contextlib import closing
from types import SimpleNamespace

from fastapi import Depends, HTTPException

from packages.core import profile_policy
from packages.core.compaction_queue import ERRORS
from packages.core.group_context import suspect_summary
from packages.core.memory_privacy import redact_privacy, safe_display_name
from packages.core.profile_memory import LABELS, MAX_DYNAMIC_FACTS, ProfileError, number
from packages.core.semantic_memory import ACTIVE, SemanticMemory
from services.admin_web.chat_runtime import _backlog, _index


_ERROR_CODES = ERRORS | {"invalid_json", "invalid_response", "timeout", "provider_error", ""}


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
    now = store.clock()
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
            "short_lived": sum(f.get("kind") in profile_policy.SHORT_LIVED for f in visible),
            "expiring": sum(now < (profile_policy.expires_at(f) or 0) <= now + 86400 for f in visible),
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
                "expires_at": profile_policy.expires_at(item),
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
        "learning": detail["learning_active"], "capacity": MAX_DYNAMIC_FACTS,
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
            "facts": sum(m["facts"] for m in directory.values()),
            "short_lived": sum(m["short_lived"] for m in directory.values()),
            "expiring": sum(m["expiring"] for m in directory.values()),
            "capacity": MAX_DYNAMIC_FACTS,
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
    result["long"] = long.list_items(gid, member_id=uid, query=query, category=category, offset=offset, limit=30)
    now = store.clock()
    result["short"]["expiring"] = sum(
        now < seg["end_at"] + archive.short_ttl_seconds <= now + 7200 for seg in segments
    )
    if uid is None:
        # Never project a legacy provider error or reset-sensitive raw message.
        code = short["error"] if short["error"] in _ERROR_CODES else "unknown"
        with closing(store.db.connect()) as conn:
            result["short"].update(
                buffered_count=short["buffered_count"], cutoff_at=short["cutoff_at"], error=code,
                backlog=_backlog(conn, store.settings, [gid], now),
            )
            stats = _index(conn, store.bot, [gid], now)
            stats["total"], stats["expiring"] = conn.execute(
                f"SELECT count(*),count(*) FILTER (WHERE {ACTIVE} AND m.expires_at<=?) "
                "FROM group_long_term_memories m WHERE m.bot=? AND m.gid=?",
                (now, now, now + 86400, store.bot, gid),
            ).fetchone()
            result["long"]["stats"] = stats
    _annotate_sources(store, gid, result["long"]["items"], uid, directory)
    store.require_group(gid)
    return result


def _annotate_sources(store, gid, items, member, directory):
    """Show provenance separately from attributed roles. Never derive a role from a nickname."""
    if not items:
        return
    indexed = {(item["id"], item["version"]): item for item in items}
    placeholders = ",".join("?" for _ in items)
    with closing(store.db.connect()) as conn:
        rows = conn.execute(
            "SELECT id, version, speakers_json, evidence_speakers_json, subjects_json, direct_participants_json "
            f"FROM group_long_term_memories WHERE bot=? AND gid=? AND id IN ({placeholders})",
            (store.bot, gid, *(item["id"] for item in items)),
        )
        for row in rows:
            item = indexed.get((row["id"], row["version"]))
            if not item:
                continue
            sources = set(json.loads(row["speakers_json"]))
            item["source_count"] = len(sources)
            item["member_roles"] = []
            item["roles"] = {}
            for label, column in (
                ("提供依据", "evidence_speakers_json"),
                ("涉及对象", "subjects_json"),
                ("实际参与", "direct_participants_json"),
            ):
                users = sources.intersection(json.loads(row[column]))
                if member in users:
                    item["member_roles"].append(label)
                if users:
                    names = [
                        safe_display_name(directory.get(str(uid), {}).get("name"), uid, known_ids=(store.bot, gid))
                        for uid in sorted(users)[:8]
                    ]
                    item["roles"][label] = {"count": len(users), "names": [n for n in names if n and n != "成员"]}


def install_memory_routes(app, authenticated, store, memory, call):
    base = "/api/workspace/groups/{gid}/memories"
    auth = [Depends(authenticated)]

    @app.get(base + "/{item_id}/history", dependencies=auth)
    def history(gid: str, item_id: str):
        group = call(store.require_group, gid)
        versions = memory.history(group, call(number, item_id))
        call(store.require_group, group)
        if not versions:
            raise HTTPException(404, "本群没有这条记忆。")
        return {"versions": versions}

    @app.post(base + "/{item_id}/review", dependencies=auth)
    def review(gid: str, item_id: str, payload: dict):
        group = call(store.require_group, gid)
        action, version = payload.get("action"), payload.get("version")
        if (set(payload) != {"action", "version"} or action not in ("confirm", "invalidate", "pin", "unpin")
                or type(version) is not int or not 0 < version < 2**63):
            raise HTTPException(422, "请提供有效的操作和版本。")
        if not memory.manage_item(group, call(number, item_id), action, expected_version=version):
            call(store.require_group, group)
            raise HTTPException(409, "记忆已变更或已删除，请刷新后再操作。")
        return {"ok": True}

    @app.post(base + "/preview", dependencies=auth)
    async def preview(gid: str, payload: dict):
        group = call(store.require_group, gid)
        query = payload.get("query")
        if set(payload) != {"query"} or not isinstance(query, str) or not query.strip() or len(query) > 256:
            raise HTTPException(422, "请输入 1 至 256 字的测试问题。")
        # A POST body keeps the question out of URL logs. This path never calls a chat
        # backend, writes a query, records a hit, or backfills the bot's index.
        scope = SimpleNamespace(kind="group", bot_id=store.bot, target_id=group)
        semantic = SemanticMemory(memory)
        diagnostics, hits = {}, []
        try:
            await semantic.warmup(quiet=True)
            result = await semantic.recall(scope, query, hits=hits, diagnostics=diagnostics)
            call(store.require_group, group)
            if not semantic.valid(group, hits):
                raise HTTPException(409, "记忆已变更，请重新测试。")
            return {"text": result, "count": len(hits), "used_vectors": bool(diagnostics.get("used_vectors"))}
        finally:
            semantic.close()
