"""Per-group member profiles, alias matching, and prompt rendering."""

from __future__ import annotations

import re
from collections.abc import Iterable
from contextlib import nullcontext
from typing import Any
from packages.core.group_context import suspect_summary
from packages.core.memory_privacy import redact_privacy
from packages.core.profile_memory import ProfileMemory, packed

NAMESPACE = "group_profiles"
MAX_NAME_LEN = 80
MAX_ALIAS_LEN = 60
MAX_ALIASES = 16
MAX_BIO_LEN = 400
MAX_NOTE_LEN = 200
MAX_DETAILED_MEMBERS = 16
MAX_EXTRA_REFS = 8
MAX_QUIET_INDEX = 25

_SHORT_ASCII_RE = re.compile(r"[A-Za-z0-9]{1,4}")
_ASCII_EDGE_RE = re.compile(r"[A-Za-z0-9]")


def _clean_text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    text = " ".join(str(value).replace("\x00", "").split()).strip()
    return text[:limit]


def _clean_kind(value: Any) -> str:
    return "bot" if str(value or "").strip().casefold() == "bot" else "human"


def _dedup_aliases(values: Iterable[Any]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in values:
        alias = _clean_text(raw, MAX_ALIAS_LEN)
        if not alias:
            continue
        key = alias.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(alias)
        if len(result) >= MAX_ALIASES:
            break
    return result


def _matchable_alias(alias: str) -> bool:
    """Return True if an alias is specific enough to auto-match in free chat text."""
    text = _clean_text(alias, MAX_ALIAS_LEN)
    if len(text) < 2:
        return False
    return any(ch.isalnum() for ch in text)


def _alias_in_text(alias: str, text: str) -> bool:
    """Match an alias against chat text with ASCII word/number boundaries where appropriate."""
    needle = _clean_text(alias, MAX_ALIAS_LEN)
    if not text or not _matchable_alias(needle):
        return False
    pattern = re.escape(needle)
    if _SHORT_ASCII_RE.fullmatch(needle):
        pattern = rf"(?<![A-Za-z0-9]){pattern}(?![A-Za-z0-9])"
    else:
        if _ASCII_EDGE_RE.fullmatch(needle[0]):
            pattern = rf"(?<![A-Za-z0-9]){pattern}"
        if _ASCII_EDGE_RE.fullmatch(needle[-1]):
            pattern = rf"{pattern}(?![A-Za-z0-9])"
    return re.search(pattern, text, re.IGNORECASE) is not None


def _normalize_member(raw: dict[str, Any], uid_hint: int | None = None) -> dict[str, Any]:
    raw_uid = raw.get("user_id", uid_hint)
    try:
        uid = int(raw_uid)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid member user_id: {raw_uid!r}") from exc
    if uid <= 0:
        raise ValueError(f"Invalid member user_id: {uid}")
    nickname = _clean_text(raw.get("nickname"), MAX_NAME_LEN)
    card = _clean_text(raw.get("card"), MAX_NAME_LEN)
    aliases = _dedup_aliases(raw.get("aliases") or ())
    return {
        "user_id": uid,
        "kind": _clean_kind(raw.get("kind")),
        "nickname": nickname,
        "card": card,
        "aliases": aliases,
        "bio": _clean_text(raw.get("bio"), MAX_BIO_LEN),
    }


def _normalize_extra_ref(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    name = _clean_text(raw.get("name"), MAX_NAME_LEN)
    if not name:
        return None
    return {
        "name": name,
        "aliases": _dedup_aliases(raw.get("aliases") or ()),
        "note": _clean_text(raw.get("note"), MAX_NOTE_LEN),
    }


def _normalize_group(group_id: int, raw: dict[str, Any] | None) -> dict[str, Any]:
    gid = int(group_id)
    payload = raw if isinstance(raw, dict) else {}
    members_raw = payload.get("members")
    members: dict[str, dict[str, Any]] = {}
    if isinstance(members_raw, dict):
        for key, entry in members_raw.items():
            if not isinstance(entry, dict):
                continue
            try:
                uid_hint = int(key)
            except (TypeError, ValueError):
                uid_hint = None
            normalized = _normalize_member(entry, uid_hint=uid_hint)
            members[str(normalized["user_id"])] = normalized
    elif isinstance(members_raw, list):
        for entry in members_raw:
            if not isinstance(entry, dict):
                continue
            normalized = _normalize_member(entry)
            members[str(normalized["user_id"])] = normalized

    extras_raw = payload.get("extra_references")
    extra_references: list[dict[str, Any]] = []
    if isinstance(extras_raw, list):
        for entry in extras_raw:
            norm = _normalize_extra_ref(entry)
            if norm is not None:
                extra_references.append(norm)

    return {
        "group_id": gid,
        "group_name": _clean_text(payload.get("group_name") or payload.get("name"), MAX_NAME_LEN),
        "enabled": bool(payload.get("enabled", False)),
        "members": members,
        "extra_references": extra_references,
    }


def _display_name(member: dict[str, Any]) -> str:
    card = member.get("card") or ""
    nickname = member.get("nickname") or ""
    if card and nickname and card.casefold() != nickname.casefold():
        return f"{card} / {nickname}"
    return card or nickname or "群成员"


def _search_terms(member: dict[str, Any]) -> list[str]:
    terms: list[str] = []
    seen: set[str] = set()
    for val in (member.get("card"), member.get("nickname"), *(member.get("aliases") or ())):
        cleaned = _clean_text(val, MAX_ALIAS_LEN)
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key not in seen:
            seen.add(key)
            terms.append(cleaned)
    return terms


def _distinct_aliases(member: dict[str, Any]) -> list[str]:
    skip = {
        v.casefold()
        for v in (member.get("card") or "", member.get("nickname") or "")
        if v
    }
    return [a for a in member.get("aliases") or () if a.casefold() not in skip]


class GroupProfileStore:
    """Stores per-group member profiles and renders relevant prompt context."""

    def __init__(self, settings, db):
        self.settings = settings
        self.db = db
        self.memory = ProfileMemory(settings,db)

    def feature_enabled(self) -> bool:
        return bool(
            self.db.get_state(
                "features",
                "group_profiles",
                getattr(self.settings, "group_profiles_enabled", True),
            )
        )

    def get_group(self, group_id: int) -> dict[str, Any]:
        gid = int(group_id)
        stored = self.db.get_state(NAMESPACE, str(gid))
        if not isinstance(stored, dict):
            return _normalize_group(gid, None)
        return _normalize_group(gid, stored)

    def enabled(self, group_id: int) -> bool:
        return bool(self.get_group(group_id)["enabled"])

    def enabled_groups(self, allowed_groups: Iterable[int]) -> list[int]:
        return [int(gid) for gid in allowed_groups if self.enabled(int(gid))]

    def save_group(self, group_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        gid = int(group_id)
        normalized = _normalize_group(gid, payload)
        self.db.set_state(NAMESPACE, str(gid), normalized)
        return normalized

    def import_bundle(
        self,
        bundle: dict[str, Any],
        *,
        allowed_groups: Iterable[int] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(bundle, dict) or not isinstance(bundle.get("groups"), (dict, list)):
            raise ValueError("Invalid group profiles bundle: missing 'groups'")
        allowed_set = {int(g) for g in allowed_groups} if allowed_groups is not None else None
        raw_groups = bundle["groups"]
        entries: list[tuple[int, dict[str, Any]]] = []
        if isinstance(raw_groups, dict):
            for key, item in raw_groups.items():
                if not isinstance(item, dict):
                    raise ValueError(f"Invalid group entry for {key!r}")
                gid = int(item.get("group_id") or key)
                entries.append((gid, item))
        else:
            for item in raw_groups:
                if not isinstance(item, dict) or "group_id" not in item:
                    raise ValueError("Invalid group entry in bundle list")
                entries.append((int(item["group_id"]), item))

        imported: list[int] = []
        skipped: list[int] = []
        enabled: list[int] = []
        total_members = 0
        for gid, item in entries:
            if allowed_set is not None and gid not in allowed_set:
                skipped.append(gid)
                continue
            saved = self.save_group(gid, {**item, "group_id": gid})
            imported.append(gid)
            total_members += len(saved["members"])
            if saved["enabled"]:
                enabled.append(gid)
        return {
            "imported_groups": imported,
            "skipped_groups": skipped,
            "total_members": total_members,
            "enabled_groups": enabled,
        }

    def set_enabled(self, group_id: int, enabled: bool, *, conn=None) -> dict[str, Any]:
        with (nullcontext(conn) if conn is not None else self.db.transaction()) as conn:
            group = self.memory._group(conn,group_id)
            group["enabled"] = bool(enabled)
            conn.execute("INSERT OR REPLACE INTO state VALUES(?,?,?)",(NAMESPACE,str(group_id),packed(group)))
            if not enabled:
                control=self.memory._doc(conn,group_id,0)
                control["epoch"]+=1
                control["since"]=self.memory.clock()
                self.memory._put(conn,group_id,0,control)
                conn.execute("DELETE FROM profile_inbox WHERE bot=? AND gid=?",(self.settings.bot_qq,group_id))
            return group

    def clear_group(self, group_id: int) -> None:
        with self.db.transaction() as conn:
            self.memory.reset(group_id,conn=conn)
            conn.execute("DELETE FROM state WHERE namespace=? AND key=?", (NAMESPACE, str(int(group_id))))

    def member(self, group_id: int, user_id: int) -> dict[str, Any] | None:
        group = self.get_group(group_id)
        entry = group["members"].get(str(int(user_id)))
        return dict(entry) if entry else None

    def is_bot(self, group_id: int, user_id: int) -> bool:
        entry = self.member(group_id, user_id)
        return entry is not None and entry["kind"] == "bot"

    def _ensure_member(self, group: dict[str, Any], user_id: int) -> dict[str, Any]:
        uid = int(user_id)
        if uid <= 0:
            raise ValueError("Invalid QQ user_id")
        key = str(uid)
        entry = group["members"].get(key)
        if entry is None:
            entry = {
                "user_id": uid,
                "kind": "human",
                "nickname": "",
                "card": "",
                "aliases": [],
                "bio": "",
            }
            group["members"][key] = entry
        return entry

    def add_alias(self, group_id: int, user_id: int, alias: str) -> dict[str, Any]:
        cleaned = _clean_text(alias, MAX_ALIAS_LEN)
        if not cleaned:
            raise ValueError("Alias cannot be empty")
        return self.memory.edit_base(group_id,user_id,
                                     lambda entry:entry.update(aliases=_dedup_aliases([*entry["aliases"],cleaned])))

    def remove_alias(self, group_id: int, user_id: int, alias: str) -> tuple[bool, dict[str, Any] | None]:
        cleaned = _clean_text(alias, MAX_ALIAS_LEN)
        group = self.get_group(group_id)
        entry = group["members"].get(str(int(user_id)))
        if entry is None:
            return False, None
        target = cleaned.casefold()
        kept = [a for a in entry["aliases"] if a.casefold() != target]
        removed = len(kept) != len(entry["aliases"])
        if removed:
            entry=self.memory.edit_base(group_id,user_id,
                                        lambda value:value.update(aliases=[a for a in value["aliases"] if a.casefold()!=target]))
        return removed, dict(entry)

    def set_bio(self, group_id: int, user_id: int, bio: str) -> dict[str, Any]:
        return self.memory.edit_base(group_id,user_id,lambda entry:entry.update(bio=_clean_text(bio,MAX_BIO_LEN)))

    def set_kind(self, group_id: int, user_id: int, kind: str) -> dict[str, Any]:
        normalized = str(kind or "").strip().casefold()
        if normalized not in {"human", "bot"}:
            raise ValueError("kind must be 'human' or 'bot'")
        return self.memory.edit_base(group_id,user_id,lambda entry:entry.update(kind=normalized))

    def find_by_alias(self, group_id: int, query: str) -> list[dict[str, Any]]:
        needle = _clean_text(query, MAX_ALIAS_LEN)
        if not needle:
            return []
        group = self.memory.rendered_group(self.get_group(group_id))
        key = needle.casefold()
        exact: list[dict[str, Any]] = []
        partial: list[dict[str, Any]] = []
        for entry in group["members"].values():
            uid_str = str(entry["user_id"])
            terms = _search_terms(entry)
            if uid_str == needle or any(term.casefold() == key for term in terms):
                exact.append(dict(entry))
            elif uid_str == needle or any(key in term.casefold() for term in terms):
                partial.append(dict(entry))
        return exact + partial

    def render_context(
        self,
        group_id: int,
        group_view,
        text: str = "",
        *,
        active_uids: Iterable[int] = (),
        compact: bool = False,
    ) -> str:
        """Render active, alias-mentioned, and compact background group member profiles."""
        if not self.feature_enabled():
            return ""
        revisions = {}
        group = self.memory.rendered_group(self.get_group(group_id), query=text, compact=compact, revisions=revisions)
        if not group["enabled"] or not group["members"]:
            return ""

        labels = getattr(group_view, "members", {}) or {}
        bot_uid = getattr(group_view, "bot", None)
        active_order: list[int] = []
        seen_uids: set[int] = set()
        for uid in (*active_uids, *labels.keys()):
            try:
                val = int(uid)
            except (TypeError, ValueError):
                continue
            if val == bot_uid:
                continue
            if val not in seen_uids:
                seen_uids.add(val)
                active_order.append(val)

        mentioned_uids: list[int] = []
        for entry in group["members"].values():
            uid = entry["user_id"]
            if uid == bot_uid or uid in seen_uids:
                continue
            if any(_alias_in_text(term, text) for term in _search_terms(entry)):
                mentioned_uids.append(uid)

        selected_uids: list[int] = []
        for uid in (*active_order, *mentioned_uids):
            if str(uid) in group["members"] and uid not in selected_uids:
                selected_uids.append(uid)
            if len(selected_uids) >= MAX_DETAILED_MEMBERS:
                break

        bio_limit = 90 if compact else MAX_BIO_LEN
        lines: list[str] = []
        if not compact and selected_uids:
            from . import memory_trace
            memory_trace.profile(self.memory, group_id, {uid: revisions[uid] for uid in selected_uids})
        selected_set = set(selected_uids)
        for uid in selected_uids:
            entry = group["members"][str(uid)]
            aliases = _distinct_aliases(entry)
            bio = _clean_text(entry.get("bio"), bio_limit)
            label = labels.get(uid)
            head = f"{label}（{_display_name(entry)}）" if label else f"{_display_name(entry)}（当前未直接发言）"
            tags = ["[机器人]"] if entry["kind"] == "bot" else []
            parts = []
            if aliases:
                parts.append(f"常见称呼：{'、'.join(aliases)}")
            if bio:
                parts.append(bio)
            detail = "；".join(parts)
            if not compact and entry.get("history_summary"):
                known_ids = tuple({int(group_id), int(uid), int(bot_uid or 0), int(getattr(self.settings, "owner_qq", 0) or 0)} - {0})
                safe_hist = redact_privacy(entry["history_summary"], known_ids=known_ids, limit=200)
                if safe_hist and not suspect_summary(safe_hist):
                    hist_note = f"历史画像(过往背景，以近期为准)：{safe_hist}"
                    detail = f"{detail}；{hist_note}" if detail else hist_note
            prefix = " ".join([head, *tags])
            lines.append(f"- {prefix}：{detail}" if detail else f"- {prefix}")

        matched_extras = [
            ref
            for ref in group["extra_references"]
            if text and any(_alias_in_text(term, text) for term in (ref["name"], *ref["aliases"]))
        ][:MAX_EXTRA_REFS]
        for ref in matched_extras:
            aliases_text = f"（别名：{'、'.join(ref['aliases'])}）" if ref["aliases"] else ""
            note_text = f"：{ref['note']}" if ref["note"] else ""
            lines.append(f"- [待确认称呼] {ref['name']}{aliases_text}{note_text}")

        if not compact:
            quiet_items: list[str] = []
            for entry in group["members"].values():
                if entry["user_id"] == bot_uid or entry["user_id"] in selected_set:
                    continue
                aliases = _distinct_aliases(entry)
                if not aliases and not entry.get("bio"):
                    continue
                bot_tag = "[机器人]" if entry["kind"] == "bot" else ""
                name = _display_name(entry)
                alias_part = f"({'/'.join(aliases[:4])})" if aliases else ""
                quiet_items.append(f"{name}{bot_tag}{alias_part}")
                if len(quiet_items) >= MAX_QUIET_INDEX:
                    break
            if quiet_items:
                lines.append(f"其余成员称呼索引：{'；'.join(quiet_items)}")

        if not lines:
            return ""
        header = "本群成员称呼与画像参考（仅作认人与语境参考，不要强行背诵隐私或把别人认混；括号中“成员N”对应本轮发言编号）："
        return header + "\n" + "\n".join(lines)
