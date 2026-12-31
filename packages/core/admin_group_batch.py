"""One explicit set of groups, one versioned selection and one atomic settings job."""

from __future__ import annotations

import hashlib
import re
from contextlib import closing

from . import autoreply, chat_backend, sticker_notes, tibo_sections, url_auto_summary
from .profile_memory import ProfileError, number, packed, state

LIMITS = {
    "cooldown": (autoreply.MIN_COOLDOWN, autoreply.MAX_COOLDOWN),
    "check_interval": (autoreply.MIN_CHECK_INTERVAL, autoreply.MAX_CHECK_INTERVAL),
    "url_cooldown": (url_auto_summary.MIN_COOLDOWN, url_auto_summary.MAX_COOLDOWN),
}
CHOICES = {
    "auto_level": autoreply.VALID_LEVELS,
    "sticker_level": sticker_notes.LEVELS | {"default"},
    "backend": ("default", *chat_backend.VALID_BACKENDS),
    "tibo": ("off", *tibo_sections.LABELS),
}
SWITCHES = {
    "auto_enabled",
    "sticker_enabled",
    "profiles",
    "learning",
    "url_enabled",
    "include_share_cards",
    "steam",
    "default_cs",
    "top20",
}


def _targets(groups):
    if not isinstance(groups, list) or not groups:
        raise ProfileError("请至少选择一个已授权群。")
    gids = [number(gid) for gid in groups]
    if len(gids) != len(set(gids)) or any(str(i) != str(g) for i, g in zip(gids, groups)):
        raise ProfileError("请核对群号，不能包含重复的群。")
    return gids


def _source(key):
    if not isinstance(key, str) or not re.fullmatch(r"(team|event):[1-9][0-9]{0,18}", key):
        raise ProfileError("请选择有效的赛事或战队。")
    kind, identifier = key.split(":")
    return kind, number(identifier)


def validate(params):
    if not isinstance(params, dict) or set(params) != {"groups", "revision", "changes"}:
        raise ProfileError("批量设置参数不完整。")
    gids = _targets(params["groups"])
    if not isinstance(params["revision"], str) or not re.fullmatch("[0-9a-f]{64}", params["revision"]):
        raise ProfileError("请重新加载群设置。")
    changes = params["changes"]
    if not isinstance(changes, dict) or not changes:
        raise ProfileError("请选择要修改的设置。")
    for key, value in changes.items():
        if key in SWITCHES and type(value) is bool:
            continue
        if key in CHOICES and isinstance(value, str) and value in CHOICES[key]:
            continue
        if key in LIMITS:
            low, high = LIMITS[key]
            if type(value) is not int or not low <= value <= high:
                raise ProfileError(f"时间请填写 {low} 到 {high} 之间的整数秒数。")
            continue
        if key == "cs" and isinstance(value, dict) and value:
            for source, enabled in value.items():
                _source(source)
                if type(enabled) is not bool:
                    raise ProfileError("赛事或战队的订阅状态无效。")
            continue
        raise ProfileError("包含不支持的批量设置或选项值。")
    return gids


def _snapshot(store, conn, gids):
    # Check the entire target set before reading any group settings, including at execution time.
    allowed = set(state(conn, "access", "groups", store.settings.group_ids))
    if not allowed.issuperset(gids):
        raise ProfileError("所选群中有未授权的群。请刷新群目录后重新选择。", 403)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    defaults = state(conn, "cs", "subscriber_groups")
    items = []
    for gid in gids:
        auto = store.auto.config(gid, conn=conn)
        link = store.url_auto.config(gid, conn=conn)
        sticker = state(conn, "sticker_auto_policy", f"{store.bot}:group:{gid}", {})
        profiles = state(conn, "group_profiles", gid, {})
        learning = store.profiles.memory._doc(conn, gid, 0)
        tibo = (
            "tibo_subscriptions" in tables
            and conn.execute("SELECT 1 FROM tibo_subscriptions WHERE group_id=?", (gid,)).fetchone()
            is not None
        )
        steam = (
            "steam_subscriptions" in tables
            and conn.execute(
                "SELECT 1 FROM steam_subscriptions WHERE target_kind='group' AND target_id=?", (gid,)
            ).fetchone()
            is not None
        )
        top20 = (
            "cs_top20_subscriptions" in tables
            and conn.execute("SELECT 1 FROM cs_top20_subscriptions WHERE group_id=?", (gid,)).fetchone()
            is not None
        )
        cs = {}
        if "cs_subscriptions" in tables:
            cs = {
                f"{kind}:{sid}": True
                for kind, sid in conn.execute(
                    "SELECT kind,source_id FROM cs_subscriptions WHERE group_id=?", (gid,)
                )
            }
        values = {
            "auto_enabled": auto["enabled"],
            "auto_level": auto["level"],
            "cooldown": auto["cooldown"],
            "check_interval": auto["check_interval"],
            "sticker_enabled": sticker.get("enabled", True),
            "sticker_level": sticker.get("level") or "default",
            "backend": store.backends.group_override(gid, conn=conn) or "default",
            "profiles": bool(profiles.get("enabled")),
            "learning": learning["learning"],
            "url_enabled": link["enabled"],
            "include_share_cards": link["include_share_cards"],
            "url_cooldown": link["cooldown"],
            "steam": steam,
            "top20": top20,
            "default_cs": (bool(cs) or top20) if defaults is None else gid in defaults,
            "tibo": state(conn, tibo_sections.NAMESPACE, gid, "all") if tibo else "off",
            "cs": cs,
        }
        items.append({"id": str(gid), "values": values})
    revision = hashlib.sha256(packed([store.bot, store.settings.owner_qq, items]).encode()).hexdigest()
    return {"items": items, "revision": revision}


def preview(store, groups):
    gids = _targets(groups)
    with closing(store.db.connect()) as conn:
        conn.execute("BEGIN")
        snapshot = _snapshot(store, conn, gids)
        return {**snapshot, "limits": LIMITS, "flags": store.flags(conn=conn)}


def _delta(values, changes):
    patch = {k: v for k, v in changes.items() if k != "cs" and values[k] != v}
    edits = {k: v for k, v in changes.get("cs", {}).items() if values["cs"].get(k, False) != v}
    if edits:
        patch["cs"] = edits
    return patch


def _update(app, conn, gid, values, patch, operation_id):
    auto = {
        "auto_enabled": "enabled",
        "auto_level": "level",
        "cooldown": "cooldown",
        "check_interval": "check_interval",
    }
    link = {
        "url_enabled": "enabled",
        "include_share_cards": "include_share_cards",
        "url_cooldown": "cooldown",
    }
    if updates := {k: patch[f] for f, k in auto.items() if f in patch}:
        app.autoreply.update(gid, updates, conn=conn)
    if updates := {k: patch[f] for f, k in link.items() if f in patch}:
        app.url_auto_summary.update(gid, updates, conn=conn)
    if "sticker_enabled" in patch or "sticker_level" in patch:
        app.stickers.notes.set_policy(
            gid,
            patch.get("sticker_enabled", values["sticker_enabled"]),
            patch.get("sticker_level", values["sticker_level"]),
            conn=conn,
        )
    if "backend" in patch:
        app.chat.backends.set_group(
            gid, None if patch["backend"] == "default" else patch["backend"], conn=conn
        )
    if "profiles" in patch:
        app.chat.profiles.set_enabled(gid, patch["profiles"], conn=conn)
    if "learning" in patch:
        memory = app.chat.profiles.memory
        memory.mutate(
            gid,
            0,
            "set_group_learning",
            {"enabled": patch["learning"]},
            actor=app.settings.owner_qq,
            expected_revision=memory._doc(conn, gid, 0)["revision"],
            operation_id=f"batch:{operation_id}:{gid}",
            conn=conn,
        )
    if "tibo" in patch:
        if patch["tibo"] == "off":
            app.tibo.unsubscribe_group(gid, conn=conn)
        else:
            app.tibo.subscribe([gid], section=patch["tibo"], conn=conn)
    if "steam" in patch:
        (app.steam.subscribe if patch["steam"] else app.steam.unsubscribe)("group", gid, conn=conn)
    if "default_cs" in patch:
        # Persist the explicit choice before a new subscription can make it look implicit.
        change_default = (
            app.cs.add_subscriber_group if patch["default_cs"] else app.cs.remove_subscriber_group
        )
        change_default(gid, conn=conn)
    if "top20" in patch:
        (app.cs.top20.subscribe if patch["top20"] else app.cs.top20.unsubscribe)(gid, conn=conn)
    for source, enable in patch.get("cs", {}).items():
        (app.cs.subscribe if enable else app.cs.unsubscribe)(gid, *_source(source), conn=conn)
    if "default_cs" not in patch and patch.keys() & {"top20", "cs"}:
        # Without an explicit default group list the service infers it from subscriptions.
        # A change to one event must not silently opt the group into unrelated future events.
        default = values["default_cs"]
        if (gid in app.cs._subscriber_groups(conn)) != default:
            (app.cs.add_subscriber_group if default else app.cs.remove_subscriber_group)(gid, conn=conn)


def apply(app, store, params, operation_id):
    gids = validate(params)
    updated, unchanged = [], []
    changes = params["changes"]
    with app.db.transaction() as conn:
        before = _snapshot(store, conn, gids)
        if before["revision"] != params["revision"]:
            raise ProfileError("群设置已在别处修改，本次未写入。请刷新后核对。", 409)
        for entry in before["items"]:
            values = entry["values"]
            patch = _delta(values, changes)
            if not patch:
                unchanged.append(entry["id"])
                continue
            _update(app, conn, int(entry["id"]), values, patch, operation_id)
            updated.append(entry["id"])
        if any(_delta(entry["values"], changes) for entry in _snapshot(store, conn, gids)["items"]):
            raise ProfileError("未能核实全部修改，已回滚本次操作。", 409)
    return {
        "message": f"已更新 {len(updated)} 个群，{len(unchanged)} 个群无需更改。",
        "data": {"updated": updated, "unchanged": unchanged, "fields": sorted(changes)},
    }
