"""Entity read models and scoped operations for the group-first admin console."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import closing
from dataclasses import asdict
from functools import partial
from types import SimpleNamespace

from packages.core import admin_group_batch, tibo_admin, tibo_sections
from packages.core.autoreply import (
    AutoReplyStore,
    MIN_COOLDOWN,
    MAX_COOLDOWN,
    MIN_CHECK_INTERVAL,
    MAX_CHECK_INTERVAL,
)
from packages.core.chat_backend import ChatBackendStore
from packages.core.model_center.changes import ACTIONS as MODEL_ACTIONS
from packages.core.group_profiles import GroupProfileStore
from packages.core.hybrid_state import HybridStore, validate_changes
from packages.core.profile_memory import ProfileError, number, packed, state
from packages.core.plugin_queries import PREVIEW_FIELDS
from packages.core.sticker_notes import StickerNotes
from packages.core.url_auto_summary import (
    UrlAutoSummaryStore,
    MIN_COOLDOWN as MIN_URL_COOLDOWN,
    MAX_COOLDOWN as MAX_URL_COOLDOWN,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS admin_artifacts (
 bot INTEGER NOT NULL,id TEXT NOT NULL,kind TEXT NOT NULL,payload BLOB NOT NULL,created_at REAL NOT NULL,
 PRIMARY KEY(bot,id)
);
"""

# Internal identifiers are populated from selected objects, never typed as command syntax.
DIRECTORIES = ("groups", "members", "models", "events")
OPERATIONS = {
    **MODEL_ACTIONS,
    "ui.refresh": ({"kind"}, {"group", "force"}, False),
    "ui.group.access": ({"group", "enabled"}, set(), True),
    "ui.group.batch": ({"groups", "revision", "changes"}, set(), True),
    "ui.group.hybrid": ({"group", "changes"}, set(), False),
    "ui.hybrid.enabled": ({"enabled"}, set(), False),
    "ui.hybrid.check": ({"kind"}, set(), False),
    "ui.hybrid.resume": (set(), {"kind"}, False),
    "ui.group.backend": ({"group", "backend"}, set(), False),
    "ui.group.autoreply": ({"group", "changes"}, set(), False),
    "ui.group.url_auto_summary": ({"group", "changes"}, set(), False),
    "ui.group.stickers": ({"group", "enabled", "level"}, set(), False),
    "ui.group.profiles": ({"group", "enabled"}, set(), False),
    "ui.group.learning": ({"group", "enabled"}, set(), False),
    "ui.group.subscription": ({"group", "service", "enabled"}, {"section"}, False),
    "ui.group.backfill": ({"group"}, set(), True),
    "ui.group.reset": ({"group"}, set(), True),
    "ui.group.clear_profiles": ({"group"}, set(), True),
    "ui.member.setting": ({"group", "user", "setting", "enabled"}, set(), False),
    "ui.cs.subscribe": ({"group", "kind", "source", "enabled"}, set(), False),
    "ui.cs.defaults": ({"group", "enabled"}, set(), False),
    "ui.task.cancel": ({"group", "provider", "task"}, set(), True),
    "ui.task.resend": ({"group", "provider", "task"}, {"as_file"}, True),
    "ui.task.create": ({"group", "provider", "source"}, {"page", "original", "novel"}, True),
    "ui.reminder.save": ({"title", "due", "offsets"}, {"reminder", "revision"}, False),
    "ui.reminder.complete": ({"reminder"}, set(), False),
    "ui.reminder.delete": ({"reminder"}, set(), True),
    "ui.model.backend": ({"scope", "backend"}, set(), False),
    "ui.model.reasoning": ({"direct", "automatic", "seconds"}, set(), False),
    "ui.model.select": ({"model"}, set(), False),
    "ui.daily.resend": (set(), set(), True),
    "ui.tibo.check": (set(), set(), True),
    "ui.tibo.preview": ({"post_id"}, set(), True),
    "ui.private.reset": (set(), set(), True),
    "ui.blacklist.remove": ({"group", "user"}, set(), False),
    "ui.blacklist.add": ({"group", "user"}, set(), True),
    "ui.query": ({"kind"}, PREVIEW_FIELDS, False),
    "ui.artifact.send": ({"artifact", "group"}, set(), True),
    "ui.sticker.upload": ({"asset", "name", "group", "shared"}, {"mood"}, False),
    "ui.sticker.delete": ({"sticker", "group"}, set(), True),
    "ui.sticker.send": ({"sticker", "group"}, set(), True),
    "ui.sticker.collection": ({"enabled"}, set(), False),
}


def validate_operation(action, params, confirmed=False):
    if not isinstance(action, str) or action not in OPERATIONS or not isinstance(params, dict):
        raise ProfileError("管理操作无效。")
    required, optional, danger = OPERATIONS[action]
    if not required <= params.keys() or params.keys() - (required | optional):
        raise ProfileError("操作参数不完整或含未知字段。")
    if action in MODEL_ACTIONS:
        from packages.core.model_center.changes import validate_form
        validate_form(action,params)
        if danger and confirmed is not True:
            raise ProfileError("请先核对模型变更或调用费用。",409)
        return
    if action == "ui.refresh" and params["kind"] not in DIRECTORIES:
        raise ProfileError("目录类型无效。")
    if action == "ui.group.access" and params.get("enabled") is True:
        danger = False
    if action == "ui.group.batch":
        admin_group_batch.validate(params)
    if action == "ui.group.hybrid":
        try:
            validate_changes(params["changes"])
        except ValueError as exc:
            raise ProfileError(str(exc)) from None
        danger = params["changes"].get("mode") == "hybrid" or params["changes"].get("redact_text") is False
    if action == "ui.hybrid.resume" and "kind" in params and params["kind"] not in ("judge", "sticker", "url"):
        raise ProfileError("请选择要恢复的分流任务。")
    if action == "ui.hybrid.check" and params["kind"] not in ("models", "inference"):
        raise ProfileError("请选择连接测试或推理测试。")
    if action == "ui.group.subscription" and "section" in params:
        if (params["service"] != "tibo" or params["enabled"] is not True
                or not isinstance(params["section"], str) or params["section"] not in tibo_sections.LABELS):
            raise ProfileError("请选择有效的 Tibo 公告板块。")
    if action == "ui.tibo.preview":
        tibo_admin.check_id(params["post_id"])
    if danger and confirmed is not True:
        raise ProfileError("请确认当前对象及操作影响。", 409)
    for key in ("group", "user", "task", "reminder", "sticker"):
        if key in params:
            number(params[key], zero=key == "group")
    for key in ("enabled", "force", "original", "novel", "as_file", "shared"):
        if key in params and type(params[key]) is not bool:
            raise ProfileError("开关值无效。")
    for key in (
        "kind",
        "backend",
        "scope",
        "setting",
        "service",
        "provider",
        "level",
        "model",
        "artifact",
        "asset",
        "name",
        "mood",
        "query",
        "language",
        "players",
        "genre",
        "year",
        "due",
        "title",
    ):
        if key in params and not isinstance(params[key], str):
            raise ProfileError("操作字段类型无效。")
    if len(packed(params)) > 12000:
        raise ProfileError("操作内容过长。")


def exists(conn, table):
    return (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        is not None
    )


class WorkspaceStore:
    def __init__(self, settings, db, *, clock=time.time):
        self.settings, self.db, self.clock = settings, db, clock
        self.bot = settings.bot_qq
        self.profiles = GroupProfileStore(settings, db)
        self.auto = AutoReplyStore(settings, db)
        self.url_auto = UrlAutoSummaryStore(settings, db)
        self.hybrid = HybridStore(settings, db, clock=clock)
        self.backends = ChatBackendStore(settings, db)
        self.stickers = StickerNotes(settings, db)
        db.execute_script(SCHEMA)

    def cache(self, kind):
        value = self.db.get_state("admin_workspace", f"{self.bot}:{kind}", {})
        return {"items": [], "at": 0, "error": "", **value, "stale": self.clock() - value.get("at", 0) > 300}

    def cached(self, kind, items=None, error=""):
        previous = self.cache(kind)
        value = {
            "items": previous["items"] if items is None else items,
            "at": previous["at"] if items is None else self.clock(),
            "attempted_at": self.clock(),
            "error": error,
        }
        self.db.set_state("admin_workspace", f"{self.bot}:{kind}", value)

    def allowed(self):
        return self.db.get_state("access", "groups", self.settings.group_ids)

    def require_group(self, gid, *, known=False):
        gid = number(gid)
        if gid in self.allowed():
            return gid
        if known and any(item["id"] == str(gid) for item in self.cache("groups")["items"]):
            return gid
        raise ProfileError("该群未获准或不在当前机器人目录中。", 403)

    def groups(self):
        cached = self.cache("groups")
        allowed = set(self.allowed())
        values = {item["id"]: {**item, "joined": True} for item in cached["items"]}
        for gid in allowed:
            group = self.profiles.get_group(gid)
            values.setdefault(
                str(gid),
                {
                    "id": str(gid),
                    "name": group["group_name"] or f"群 {gid}",
                    "member_count": None,
                    "joined": None if cached["stale"] or cached["error"] else False,
                },
            )
        items = []
        for value in values.values():
            gid = int(value["id"])
            items.append(
                {
                    **value,
                    "allowed": gid in allowed,
                    "backend": self.backends.group_override(gid) or self.backends.default(),
                    "autoreply": self.auto.config(gid)["enabled"] if gid in allowed else False,
                }
            )
        items.sort(key=lambda item: (not item["allowed"], item["name"], item["id"]))
        return {
            "items": items,
            "at": cached["at"],
            "stale": cached["stale"],
            "error": cached["error"],
            "attempted_at": cached.get("attempted_at", 0),
        }

    def flags(self, *, conn=None):
        from packages.core.admin_management import FEATURES

        read = self.db.get_state if conn is None else partial(state, conn)
        return {
            key: bool(
                read(
                    "features",
                    key,
                    getattr(
                        self.settings, "chatgpt_chat_enabled" if key == "gpt" else key + "_enabled", True
                    ),
                )
            )
            for key in FEATURES
        }

    def group(self, gid):
        gid = self.require_group(gid, known=True)
        info = next(item for item in self.groups()["items"] if item["id"] == str(gid))
        flags = self.flags()
        profile = self.profiles.get_group(gid)
        override = self.db.get_state("sticker_auto_policy", f"{self.bot}:group:{gid}", {})
        with closing(self.db.connect()) as conn:
            learning = self.profiles.memory._doc(conn, gid, 0)
        return {
            "group": info,
            "flags": flags,
            "backend": {
                "override": self.backends.group_override(gid) or "default",
                "effective": self.backends.group_override(gid) or self.backends.default(),
                "global": self.backends.default(),
            },
            "autoreply": self.auto.config(gid),
            "hybrid": self.hybrid.view(gid),
            "group_image_stats": self.db.get_state("group_image_stats", f"{self.bot}:group:{gid}", {}),
            "url_auto_summary": self.url_auto.config(gid),
            "url_auto_summary_stats": self.url_auto.stats(gid),
            "profiles": {
                "enabled": profile["enabled"],
                "learning": learning["learning"],
                "count": len(profile["members"]),
            },
            "stickers": {"override": override, "effective": self.stickers.policy(f"{self.bot}:group:{gid}")},
            "limits": {
                "cooldown": [MIN_COOLDOWN, MAX_COOLDOWN],
                "check_interval": [MIN_CHECK_INTERVAL, MAX_CHECK_INTERVAL],
                "url_cooldown": [MIN_URL_COOLDOWN, MAX_URL_COOLDOWN],
            },
            "subscriptions": self.subscriptions(gid)
            if info["allowed"]
            else {"steam": False, "tibo": False, "cs": [], "top20": False, "default_cs": False},
        }

    def members(self, gid, query="", offset=0):
        gid = self.require_group(gid)
        if len(query) > 100 or not 0 <= offset <= 100000:
            raise ProfileError("成员查询参数无效。")
        directory = self.cache(f"members:{gid}")
        values = {item["id"]: dict(item) for item in directory["items"]}
        profiles = self.profiles.get_group(gid)["members"]
        for uid, profile in profiles.items():
            values.setdefault(
                uid,
                {
                    "id": uid,
                    "name": profile["card"] or profile["nickname"] or f"成员 {uid}",
                    "role": "unknown",
                    "cached_profile": True,
                },
            )
        with closing(self.db.connect()) as conn:
            blocks = (
                [
                    dict(r)
                    for r in conn.execute(
                        "SELECT group_id,user_id FROM group_reply_blacklist WHERE bot_id=? AND group_id IN (0,?)",
                        (self.bot, gid),
                    )
                ]
                if exists(conn, "group_reply_blacklist")
                else []
            )
            admins = state(conn, "reset_admins", f"{self.bot}:group:{gid}", [])
            for uid in {str(row["user_id"]) for row in blocks} | {str(uid) for uid in admins}:
                values.setdefault(
                    uid, {"id": uid, "name": f"成员 {uid}", "role": "unknown", "cached_profile": True}
                )
            for uid, value in values.items():
                profile = profiles.get(uid, {})
                value.update(
                    has_profile=bool(profile),
                    kind=profile.get("kind", "human"),
                    aliases=profile.get("aliases", []),
                    learning=self.profiles.memory._doc(conn, gid, int(uid))["learning"],
                    blocked_here=any(r["user_id"] == int(uid) and r["group_id"] == gid for r in blocks),
                    blocked_global=any(r["user_id"] == int(uid) and r["group_id"] == 0 for r in blocks),
                    reset_admin=int(uid) in admins or int(uid) == self.settings.owner_qq,
                    owner=int(uid) == self.settings.owner_qq,
                )
        items = [
            value
            for value in values.values()
            if query.casefold() in packed([value["id"], value["name"], value.get("aliases", [])]).casefold()
        ]
        items.sort(
            key=lambda item: (item["id"] != query, not item["has_profile"], item["name"], int(item["id"]))
        )
        return {
            "items": items[offset : offset + 50],
            "total": len(items),
            "at": directory["at"],
            "stale": directory["stale"],
            "error": directory["error"],
            "attempted_at": directory.get("attempted_at", 0),
        }

    def require_member(self, gid, uid):
        gid = self.require_group(gid)
        uid = number(uid)
        roster = self.cache(f"members:{gid}")["items"]
        if any(item["id"] == str(uid) for item in roster) or self.profiles.member(gid, uid):
            return uid
        raise ProfileError("成员目录中没有该账号，请先刷新当前群成员。", 409)

    def subscriptions(self, gid):
        gid = number(gid)
        directory = self.cs_directory()
        events = {str(item["id"]): item for item in directory["events"]}
        teams = {str(item["id"]): item for item in directory["teams"]}
        with closing(self.db.connect()) as conn:
            steam = (
                bool(
                    conn.execute(
                        "SELECT 1 FROM steam_subscriptions WHERE target_kind='group' AND target_id=?", (gid,)
                    ).fetchone()
                )
                if exists(conn, "steam_subscriptions")
                else False
            )
            section = state(conn, tibo_sections.NAMESPACE, gid, "all")
            tibo = (
                bool(conn.execute("SELECT 1 FROM tibo_subscriptions WHERE group_id=?", (gid,)).fetchone())
                if exists(conn, "tibo_subscriptions")
                else False
            )
            rules = (
                [
                    dict(row)
                    for row in conn.execute(
                        "SELECT * FROM cs_subscriptions WHERE group_id=? ORDER BY kind,source_id", (gid,)
                    )
                ]
                if exists(conn, "cs_subscriptions")
                else []
            )
            top20 = (
                bool(conn.execute("SELECT 1 FROM cs_top20_subscriptions WHERE group_id=?", (gid,)).fetchone())
                if exists(conn, "cs_top20_subscriptions")
                else False
            )
            defaults = state(conn, "cs", "subscriber_groups", None)
            if defaults is None:
                defaults = [gid] if rules or top20 else []
        for rule in rules:
            source = str(rule["source_id"])
            record = (events if rule["kind"] == "event" else teams).get(source, {})
            rule.update(
                source_id=source,
                name=record.get("name") or ("赛事 " if rule["kind"] == "event" else "战队 ") + source,
                url=record.get("url")
                or f"https://www.hltv.org/{'events' if rule['kind'] == 'event' else 'team'}/{source}/-",
            )
            rule.pop("group_id", None)
        return {"steam": steam, "tibo": tibo, "tibo_section": section, "cs": rules, "top20": top20, "default_cs": gid in defaults}

    def cs_directory(self):
        events = {str(item["id"]): dict(item) for item in self.cache("events")["items"]}
        teams = {}
        documents = list(self.db.get_state("cs", "chat_schedule", {}).get("matches", []))
        with closing(self.db.connect()) as conn:
            if exists(conn, "cs_reports"):
                for row in conn.execute(
                    "SELECT event_id,payload FROM cs_reports ORDER BY rowid DESC LIMIT 500"
                ):
                    value = json.loads(row["payload"])
                    if isinstance(value, dict):
                        documents.append({"event_id": row["event_id"], **value})
        for item in documents:
            eid, name = item.get("event_id"), item.get("event_name")
            if eid and name:
                events.setdefault(
                    str(eid),
                    {"id": str(eid), "name": str(name), "url": f"https://www.hltv.org/events/{eid}/-"},
                )
            for tid, name in zip(
                item.get("team_ids") or [], item.get("team_names") or item.get("teams") or [], strict=False
            ):
                if tid and isinstance(name, str) and name:
                    teams.setdefault(
                        str(tid), {"id": str(tid), "name": name, "url": f"https://www.hltv.org/team/{tid}/-"}
                    )
        for item in self.db.get_state("admin_workspace", f"{self.bot}:cs_sources", []):
            (events if item["kind"] == "event" else teams).setdefault(item["id"], item)
        return {
            "events": sorted(events.values(), key=lambda r: r["name"]),
            "teams": sorted(teams.values(), key=lambda r: r["name"]),
        }

    def tasks(self, gid=0, query="", provider="", status="", offset=0):
        from packages.tasks.downloads import page

        return page(self.db, self.settings, gid, query, provider, status, offset)

    def reminders(self):
        with closing(self.db.connect()) as conn:
            if not exists(conn, "ddl_reminders"):
                return {"items": []}
            rows = conn.execute(
                "SELECT id,title,due_at,remind_minutes,revision,status FROM ddl_reminders WHERE owner_id=? AND status<>'deleted' ORDER BY status='active' DESC,due_at LIMIT 200",
                (self.settings.owner_qq,),
            ).fetchall()
            return {
                "items": [
                    {
                        "id": str(row["id"]),
                        "title": row["title"],
                        "due_at": row["due_at"],
                        "offsets": json.loads(row["remind_minutes"]),
                        "revision": row["revision"],
                        "state": row["status"],
                    }
                    for row in rows
                ]
            }

    def global_view(self):
        from packages.core.admin_management import FEATURES
        from packages.core.reasoning_policy import policy

        flags = self.flags()
        allowed = self.allowed()
        with closing(self.db.connect()) as conn:
            blocks = (
                [
                    {"group_id": str(r["group_id"]), "user_id": str(r["user_id"])}
                    for r in conn.execute(
                        "SELECT group_id,user_id FROM group_reply_blacklist WHERE bot_id=? ORDER BY group_id,user_id",
                        (self.bot,),
                    )
                ]
                if exists(conn, "group_reply_blacklist")
                else []
            )
            issue = state(conn, "aidaily", f"{self.bot}:{self.settings.owner_qq}", {})
            tibo = tibo_admin.poll_summary(conn, enabled=flags["tibo"], allowed=allowed)
            announcements = (
                [
                    dict(r)
                    for r in conn.execute(
                        "SELECT post_id,body,queued_at FROM tibo_deliveries GROUP BY post_id ORDER BY queued_at DESC LIMIT 20"
                    )
                ]
                if exists(conn, "tibo_deliveries")
                else []
            )
        member_names = {}
        for gid in allowed:
            for uid, profile in self.profiles.get_group(gid)["members"].items():
                member_names.setdefault(uid, profile.get("card") or profile.get("nickname") or "")
            for member in self.cache(f"members:{gid}")["items"]:
                member_names[member["id"]] = member["name"]
        for item in blocks:
            item["name"] = member_names.get(item["user_id"], "")
        return {
            "reasoning": policy(self.settings, self.db),
            "owner_id": str(self.settings.owner_qq),
            "sticker_collection": bool(self.db.get_state("sticker_collect_global", str(self.bot), "default")),
            "features": [
                {"id": key, "name": FEATURES[key], "enabled": value} for key, value in flags.items()
            ],
            "backend": {
                "default": self.backends.default(),
                "private": self.backends.private_override() or "default",
                "private_effective": self.backends.resolve(SimpleNamespace(kind="private",target_id=self.settings.owner_qq)),
            },
            "hybrid": self.hybrid.view(),
            "models": self.cache("models"),
            "blacklist": blocks,
            "daily": {
                "day": issue.get("day"),
                "brief": issue.get("brief", ""),
                "forward": issue.get("forward", {}),
                "receipts": bool(issue.get("receipts")),
            },
            "tibo": {**tibo, "announcements": announcements},
        }


def workspace(app):
    if not hasattr(app, "admin_workspace"):
        app.admin_workspace = WorkspaceStore(app.settings, app.db)
    return app.admin_workspace


async def refresh_directory(app, kind, group=None, force=False):
    store = workspace(app)
    key = f"members:{number(group)}" if kind == "members" else kind
    if kind not in DIRECTORIES:
        raise ProfileError("目录类型无效。")
    try:
        async with asyncio.timeout(12):
            if kind in {"groups", "members"}:
                gateway = app.group_history.napcat
                identity = await gateway.call("get_login_info", {}, timeout=5)
                if not isinstance(identity, dict) or str(identity.get("user_id")) != str(app.settings.bot_qq):
                    raise ProfileError("机器人未登录或登录账号不匹配。", 503)
                if kind == "groups":
                    rows = await gateway.call(
                        "get_group_list", {}, timeout=6, max_response_bytes=2 * 1024 * 1024
                    )
                    if not isinstance(rows, list):
                        raise ValueError("invalid_directory")
                    items = [
                        {
                            "id": str(number(r["group_id"])),
                            "name": str(r.get("group_name") or r["group_id"])[:100],
                            "member_count": r.get("member_count"),
                        }
                        for r in rows[:3000]
                        if isinstance(r, dict)
                    ]
                else:
                    gid = store.require_group(group)
                    rows = await gateway.call(
                        "get_group_member_list",
                        {"group_id": gid, "no_cache": False},
                        timeout=6,
                        max_response_bytes=4 * 1024 * 1024,
                    )
                    if not isinstance(rows, list):
                        raise ValueError("invalid_members")
                    items = [
                        {
                            "id": str(number(r["user_id"])),
                            "name": str(r.get("card") or r.get("nickname") or r["user_id"])[:100],
                            "nickname": str(r.get("nickname") or "")[:80],
                            "card": str(r.get("card") or "")[:80],
                            "role": r.get("role")
                            if r.get("role") in {"owner", "admin", "member"}
                            else "member",
                        }
                        for r in rows[:5000]
                        if isinstance(r, dict)
                    ]
            elif kind == "models":
                client = app.chat.gpt_llm
                login = getattr(client, "login", None)
                status = login.status() if login and hasattr(login, "status") else {}
                if (
                    login
                    and status.get("connected")
                    and status.get("plan")
                    and (force or not status.get("models"))
                ):
                    await asyncio.to_thread(login.catalog)
                    status = login.status()
                models = status.get("models") or {}
                items = {
                    "connected": bool(status.get("connected") and status.get("plan")),
                    "selected": str(getattr(client, "model", "") or status.get("model") or "")[:120],
                    "models": [
                        {"id": str(slug)[:120], "name": str(name or slug)[:120]}
                        for slug, name in models.items()
                    ]
                    if isinstance(models, dict)
                    else [],
                    "deepseek_configured": bool(getattr(app.llm, "configured", False)),
                }
            elif kind == "events":
                items = []
                for event in await app.cs.big_events(refresh=force):
                    value = asdict(event)
                    items.append(
                        {
                            "id": str(value.get("id") or value.get("event_id")),
                            "name": value["name"],
                            "url": value["url"],
                            "start_at": value.get("start_at"),
                            "end_at": value.get("end_at"),
                        }
                    )
            store.cached(key, items)
            return {"message": "目录已更新。", "data": store.cache(key)}
    except Exception as exc:
        message = str(exc) if isinstance(exc, ProfileError) else "目录暂时无法刷新，保留上次数据。"
        store.cached(key, error=message)
        raise ProfileError(message, 503) from None


async def refresh_background(app):
    from packages.core.model_center import catalog

    store = workspace(app)
    for kind in ("groups", "models"):
        cached = store.cache(kind)
        if time.time() - cached.get("attempted_at", 0) < 300:
            continue
        try:
            await refresh_directory(app, kind)
        except ProfileError:
            pass
    await catalog.background(app)


def checked_text(value, limit=2000):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or "\x00" in value:
        raise ProfileError("请填写有效内容。")
    return value.strip()


def task_scope(app, store, gid):
    gid = number(gid, zero=True)
    if gid:
        store.require_group(gid)
    return (
        f"{app.settings.bot_qq}:group:{gid}"
        if gid
        else f"{app.settings.bot_qq}:private:{app.settings.owner_qq}"
    )


async def execute(app, action, params, operation_id):
    """Trusted owner jobs call services directly and return resource state, not command prose."""
    if action in MODEL_ACTIONS:
        from packages.core.model_center.probes import execute as manage_models
        return await manage_models(app,action,params,operation_id)
    if action == "ui.query":
        return await query(app, params, operation_id)

    from apps.qqbot.router import Request
    from packages.core.chat import ConversationScope

    store = workspace(app)
    if action == "ui.group.batch":
        return await asyncio.to_thread(admin_group_batch.apply, app, store, params, operation_id)
    owner = app.settings.owner_qq
    message = "设置已保存。"
    data = {}
    gid = number(params.get("group", 0), zero=True)
    if action == "ui.refresh":
        result = await refresh_directory(app, params["kind"], params.get("group"), params.get("force", False))
        return {"message": result["message"], "data": {"kind": params["kind"], "group_id": str(gid)}}
    if action == "ui.group.access":
        store.require_group(gid, known=True)
        if params["enabled"] and gid not in app.groups:
            directory = store.cache("groups")
            if (
                directory["stale"]
                or directory["error"]
                or not any(r["id"] == str(gid) for r in directory["items"])
            ):
                raise ProfileError("请先刷新群目录，确认机器人仍在此群。", 409)
        app.set_group_access(gid, params["enabled"])
        message = "已允许此群。" if params["enabled"] else "已移除此群授权，并清理该群配置和待发通知。"
        return {"message": message, "data": {"group_id": str(gid), "allowed": gid in app.groups}}
    if action.startswith("ui.group.") or action.startswith("ui.member.") or action.startswith("ui.cs."):
        store.require_group(gid)
    if action == "ui.hybrid.enabled":
        if params["enabled"] and not app.settings.hybrid_enabled:
            raise ProfileError("请先在 qqbot 服务配置 HYBRID_ENABLED。")
        app.hybrid.store.set_enabled(params["enabled"])
        app.hybrid.flush()
        return {"message": "已启用分流，只有选用混合模式的群会生效。" if params["enabled"]
                else "已停用全部分流，各群设置保留。", "data": {}}
    if action == "ui.hybrid.resume":
        app.hybrid.resume(params.get("kind"))
        return {"message": "已清除暂停状态，原有开关保持不变。", "data": {}}
    if action == "ui.hybrid.check":
        if params["kind"] not in ("models", "inference"):
            raise ProfileError("测试类型无效。")
        reason = await app.hybrid.probe(inference=params["kind"] == "inference")
        return {"message": "测试未通过，请检查配置或稍后重试。" if reason else "模型测试通过。",
                "data": {"reason": reason}, "outcome": "failed" if reason else "done"}
    if action == "ui.group.hybrid":
        try:
            app.hybrid.store.update(gid, params["changes"])
        except ValueError as exc:
            raise ProfileError(str(exc)) from None
    elif action == "ui.group.backend":
        backend = params["backend"]
        if backend not in {"gpt", "deepseek", "default"}:
            raise ProfileError("聊天后端无效。")
        app.chat.backends.set_group(gid, None if backend == "default" else backend)
    elif action == "ui.group.autoreply":
        changes = params["changes"]
        app.autoreply.update(gid, changes)
    elif action == "ui.group.url_auto_summary":
        try:
            app.url_auto_summary.update(gid, params["changes"])
        except ValueError as exc:
            raise ProfileError(str(exc)) from None
    elif action == "ui.group.stickers":
        app.stickers.notes.set_policy(gid, params["enabled"], params["level"])
    elif action == "ui.group.profiles":
        app.chat.profiles.set_enabled(gid, params["enabled"])
    elif action == "ui.group.learning":
        with closing(app.db.connect()) as conn:
            revision = app.chat.profiles.memory._doc(conn, gid, 0)["revision"]
        app.chat.profiles.memory.mutate(
            gid,
            0,
            "set_group_learning",
            {"enabled": params["enabled"]},
            actor=owner,
            expected_revision=revision,
            operation_id=operation_id,
        )
    elif action == "ui.group.subscription":
        service = params["service"]
        if service == "steam":
            (app.steam.subscribe if params["enabled"] else app.steam.unsubscribe)("group", gid)
        elif service == "tibo":
            if params["enabled"]:
                app.tibo.subscribe([gid], section=params.get("section"))
            else:
                app.tibo.unsubscribe_group(gid)
        else:
            raise ProfileError("订阅类型无效。")
        applied = store.subscriptions(gid)
        if applied[service] != params["enabled"] or ("section" in params and applied["tibo_section"] != params["section"]):
            raise ProfileError("订阅未能应用，请刷新状态。", 409)
        message = "已订阅本群。" if params["enabled"] else "已取消本群订阅。"
        if "section" in params:
            message = f"本群已订阅 Tibo「{tibo_sections.LABELS[params['section']]}」。"
    elif action == "ui.group.backfill":
        result = await app.tibo.backfill_today(groups=[gid])
        if result["state"] not in {"ok", "queued"}:
            raise ProfileError(
                {
                    "idle": "这个群没有有效的 Tibo 订阅。",
                    "disabled": "Tibo 总开关已关闭。",
                    "source_error": "推文来源暂不可用。",
                    "model_error": "公告识别暂不可用。",
                }.get(result["state"], "本次补发未完成。"),
                409,
            )
        message = f"已为本群新增排队 {result['queued']} 条公告；已有记录不会重复发送。"
        data = result
    elif action == "ui.group.reset":
        await app.chat.clear(
            ConversationScope(app.settings.bot_qq, "group", gid), guard=lambda: gid in app.groups
        )
        message = "已清空本群聊天记忆和动态画像，人工底稿保留。"
    elif action == "ui.group.clear_profiles":
        app.chat.profiles.clear_group(gid)
        message = "已清空本群人工与动态画像，本群画像功能已关闭。"
    elif action == "ui.member.setting":
        uid = number(params["user"])
        if params["enabled"]:
            store.require_member(gid, uid)
        setting = params["setting"]
        if setting == "blacklist":
            app.blacklist.add(uid, gid) if params["enabled"] else app.blacklist.remove(uid, gid)
        elif setting == "reset_admin":
            if uid == owner:
                raise ProfileError("主人始终拥有管理权限。")
            app.resets.manage(["grant-reset" if params["enabled"] else "revoke-reset", str(gid), str(uid)])
        elif setting == "profile_learning":
            current = app.chat.profiles.memory.detail(gid, uid)
            app.chat.profiles.memory.mutate(
                gid,
                uid,
                "set_member_learning",
                {"enabled": params["enabled"]},
                actor=owner,
                expected_revision=current["document"]["revision"],
                operation_id=operation_id,
            )
        else:
            raise ProfileError("成员设置无效。")
        return {"message": "成员设置已更新。", "data": {"group_id": str(gid), "user_id": str(uid)}}
    elif action == "ui.cs.defaults":
        (app.cs.add_subscriber_group if params["enabled"] else app.cs.remove_subscriber_group)(gid)
    elif action == "ui.cs.subscribe":
        kind = params["kind"]
        if kind == "top20":
            (app.cs.top20.subscribe if params["enabled"] else app.cs.top20.unsubscribe)(gid)
        elif kind in {"event", "team"}:
            source = params["source"]
            if isinstance(source, str) and source.startswith("https://"):
                from packages.core.cs_hltv import parse_hltv_subscription_url
                from urllib.parse import unquote, urlsplit

                url = source
                source = parse_hltv_subscription_url(url, kind)
                slug = unquote(urlsplit(url).path.rstrip("/").split("/")[-1]).replace("-", " ").strip()
                if slug and not slug.isdecimal():
                    saved = app.db.get_state("admin_workspace", f"{store.bot}:cs_sources", [])
                    saved = [r for r in saved if (r["id"], r["kind"]) != (str(source), kind)]
                    app.db.set_state(
                        "admin_workspace",
                        f"{store.bot}:cs_sources",
                        [*saved[-499:], {"id": str(source), "kind": kind, "name": slug[:150], "url": url}],
                    )
            source = number(source)
            (app.cs.subscribe if params["enabled"] else app.cs.unsubscribe)(gid, kind, source)
        else:
            raise ProfileError("关注类型无效。")
    elif action in {"ui.task.cancel", "ui.task.resend"}:
        scope = task_scope(app, store, gid)
        provider = params["provider"]
        if provider not in {"bili", "pixiv"}:
            raise ProfileError("任务类型无效。")
        service = app.bili if provider == "bili" else app.pixiv
        identifier = number(params["task"])
        previous = service.get(identifier, scope)
        if (
            not previous
            or previous["bot_id"] != app.settings.bot_qq
            or not gid
            and previous["user_id"] != owner
        ):
            raise ProfileError("当前范围没有这项任务。", 404)
        if previous["delivery_status"] in {"sending", "uncertain"}:
            raise ProfileError("投递结果尚未确认，请先核对，暂不重复执行。", 409)
        if action.endswith("cancel"):
            service.cancel(identifier, scope, owner)
            latest = service.get(identifier, scope)
            if latest["state"] != "cancelled" and not latest["cancel_requested"]:
                raise ProfileError("任务已结束或正在投递，无法取消。", 409)
            message = "已提交取消请求。" if latest["state"] == "downloading" else "任务已取消。"
        else:
            if (
                previous["state"] not in {"ready", "cancelled", "expired"}
                or previous["delivery_status"] == "pending"
            ):
                raise ProfileError("任务仍在处理或没有可重发的文件。", 409)
            if provider == "bili":
                service.resend(identifier, scope, owner, force_file=params.get("as_file", False))
            else:
                service.resend(identifier, scope, owner, as_file=params.get("as_file", False))
            latest = service.get(identifier, scope)
            if latest["delivery_key"] == previous["delivery_key"] and latest["state"] != "queued":
                raise ProfileError("缓存不可用或当前状态不允许重发。", 409)
            message = "重发任务已排队。"
        return {
            "message": message,
            "data": {"group_id": str(gid), "task_id": str(identifier), "provider": provider},
        }
    elif action == "ui.task.create":
        task_scope(app, store, gid)
        provider = params["provider"]
        if provider not in {"bili", "pixiv"}:
            raise ProfileError("下载类型无效。")
        if not store.flags()[provider]:
            raise ProfileError("这个下载功能已在全局关闭。", 409)
        source = checked_text(params["source"], 1500)
        if "\n" in source or source.startswith("#"):
            raise ProfileError("请填写作品链接或作品编号。")
        req = Request(
            app.settings.bot_qq,
            owner,
            "group" if gid else "private",
            gid or owner,
            source,
            message_id="admin:" + operation_id,
        )
        if provider == "bili":
            identifier = app.bili.submit(req, source)
        else:
            page = params.get("page", 0)
            if type(page) is not int or not 0 <= page <= 1000:
                raise ProfileError("页码无效。")
            argument = source + (f" {page}" if page else "") + (" -n" if params.get("original") else "")
            identifier = app.pixiv.submit(
                req, argument, default_kind="novel" if params.get("novel") else "illust"
            )
        return {
            "message": "下载任务已创建，完成后发送到所选目标。",
            "data": {"group_id": str(gid), "task_id": str(identifier), "provider": provider},
        }
    elif action == "ui.reminder.save":
        from datetime import datetime
        from zoneinfo import ZoneInfo

        title = checked_text(params["title"], 200)
        try:
            due = datetime.fromisoformat(params["due"])
            if due.tzinfo is None:
                due = due.replace(tzinfo=ZoneInfo("Asia/Shanghai"))
        except (ValueError, TypeError):
            raise ProfileError("请选择有效的北京时间。") from None
        offsets = params["offsets"]
        if not isinstance(offsets, list) or not offsets or any(type(v) is not int for v in offsets):
            raise ProfileError("请选择提醒时间。")
        if "reminder" in params:
            identifier = number(params["reminder"])
            if type(params.get("revision")) is not int:
                raise ProfileError("请刷新提醒后再编辑。", 409)
            app.reminders.edit(
                owner, identifier, title, due.isoformat(), offsets, expected_revision=params["revision"]
            )
        else:
            identifier = app.reminders.create(owner, title, due.isoformat(), offsets)
        return {"message": "提醒已保存。", "data": {"reminder_id": str(identifier)}}
    elif action in {"ui.reminder.complete", "ui.reminder.delete"}:
        identifier = number(params["reminder"])
        (app.reminders.complete if action.endswith("complete") else app.reminders.delete)(owner, identifier)
        return {
            "message": "提醒已完成。" if action.endswith("complete") else "提醒已删除。",
            "data": {"reminder_id": str(identifier)},
        }
    elif action == "ui.model.backend":
        backend = params["backend"]
        if backend not in {"deepseek", "gpt", "default"} or params["scope"] not in {"global", "private"}:
            raise ProfileError("模型设置无效。")
        if params["scope"] == "global":
            app.chat.backends.set_default(backend)
        else:
            app.chat.backends.set_private(None if backend == "default" else backend)
        return {"message": "聊天后端已更新。", "data": store.global_view()["backend"]}
    elif action == "ui.model.reasoning":
        from packages.core.reasoning_policy import save

        return {"message": "GPT 推理设置已保存。", "data": save(app.settings, app.db, params)}
    elif action == "ui.model.select":
        selected = checked_text(params["model"], 120)
        client = app.chat.gpt_llm
        login = getattr(client, "login", None)
        if not login:
            raise ProfileError("ChatGPT 尚未连接。", 409)
        status = login.status()
        if selected not in (status.get("models") or {}):
            raise ProfileError("模型列表已变化，请刷新后重新选择。", 409)
        from .model_center.legacy import selected as set_selected
        set_selected(app.db,app.settings.bot_qq,client,selected)
        await refresh_directory(app, "models")
        return {"message": "全局 GPT 模型已切换。", "data": {"model": selected}}
    elif action == "ui.daily.resend":
        from packages.core.ai_daily_delivery import DailyDigest

        if not DailyDigest(app.settings, app.db, app.llm).request_detail("admin:" + operation_id):
            raise ProfileError("日报尚未生成或功能已关闭。", 409)
        return {"message": "详细日报已排队发送给主人。", "data": {}}
    elif action == "ui.tibo.preview":
        post_id = tibo_admin.check_id(params["post_id"])
        return tibo_admin.preview_receipt(post_id, await app.tibo.preview(post_id))
    elif action == "ui.tibo.check":
        result = await app.tibo.tick(force=True)
        if result == "source_stale":
            raise ProfileError("数据源内容滞后，无法确认是否有新公告。请查看来源诊断。", 409)
        if result == "idle":
            raise ProfileError("没有已获准的订阅群，未检查公告。", 409)
        if result not in {"ok", "queued"}:
            raise ProfileError("检查尚未完成，请查看公告服务状态。", 409)
        return {"message": "已检查全部订阅群；符合条件的新公告按已有订阅推送。", "data": {"state": result}}
    elif action == "ui.private.reset":
        await app.chat.clear(ConversationScope(app.settings.bot_qq, "private", owner))
        return {"message": "主人私聊记忆已清空。", "data": {}}
    elif action == "ui.blacklist.add":
        store.require_member(gid, params["user"])
        app.blacklist.add(number(params["user"]), 0)
        return {"message": "已添加全局回复限制。", "data": {"user_id": params["user"]}}
    elif action == "ui.blacklist.remove":
        if gid:
            store.require_group(gid)
        app.blacklist.remove(number(params["user"]), gid)
        return {"message": "已移除所选限制。", "data": {}}
    elif action == "ui.sticker.collection":
        req = Request(app.settings.bot_qq, owner, "private", owner, "")
        app.stickers.set_collection(req, params["enabled"])
        return {"message": "表情收集设置已更新。", "data": {"enabled": params["enabled"]}}
    elif action == "ui.sticker.upload":
        task_scope(app, store, gid)
        with closing(app.db.connect()) as conn:
            asset = conn.execute(
                "SELECT image FROM admin_uploads WHERE bot=? AND id=? AND at>?",
                (app.settings.bot_qq, checked_text(params["asset"], 100), time.time() - 3600),
            ).fetchone()
        if not asset:
            raise ProfileError("上传图片已过期，请重新选择。", 404)
        req = Request(app.settings.bot_qq, owner, "group" if gid else "private", gid or owner, "")
        identifier = await app.stickers.add_bytes(
            req,
            checked_text(params["name"], 24),
            params.get("mood", ""),
            asset["image"],
            shared=params["shared"],
        )
        with app.db.transaction() as conn:
            conn.execute(
                "DELETE FROM admin_uploads WHERE bot=? AND id=?", (app.settings.bot_qq, params["asset"])
            )
        return {"message": "图片已保存，详细说明会自动补全。", "data": {"sticker_id": identifier}}
    elif action in {"ui.sticker.delete", "ui.sticker.send"}:
        task_scope(app, store, gid)
        identifier = number(params["sticker"])
        req = Request(app.settings.bot_qq, owner, "group" if gid else "private", gid or owner, "")
        if action.endswith("delete"):
            if not app.stickers.delete(req, identifier):
                raise ProfileError("这张图片不在当前范围内，或已被删除。", 404)
            return {"message": "图片已删除。", "data": {"sticker_id": identifier}}
        return await _send_sticker(app, req, identifier, operation_id)
    elif action == "ui.artifact.send":
        return await send_artifact(app, params, operation_id)
    else:
        raise ProfileError("不支持的管理操作。")
    return {"message": message, "data": {"group_id": str(gid), "workspace": store.group(gid), **data}}


def _preview_access(conn, settings, plugin, spec, values, gid):
    owner = settings.bot_qq, settings.owner_qq
    if not all(owner) or owner[0] == owner[1]:
        raise ProfileError("管理账号不可用。", 403)
    if gid and (plugin.private_only or gid not in state(conn, "access", "groups", settings.group_ids)):
        raise ProfileError("该群未获准使用此查询。", 403)
    if not spec.enabled(conn, settings, plugin):
        raise ProfileError(f"{spec.label}功能已关闭。", 409)
    return owner, spec.guard(conn, values) if spec.guard else None


async def query(app, params, operation_id):
    """Execute only declared read operations, outside the artifact transaction."""
    import base64
    import uuid
    from packages.core.outbound_media import MediaReply

    workspace(app)
    gid = number(params.get("group", 0), zero=True)
    match = next(((plugin, spec) for plugin in app.plugins for spec in plugin.previews
                  if spec.kind == params["kind"]), None)
    if match is None:
        raise ProfileError("查询类型无效。")
    plugin, spec = match
    values = spec.parse(params)
    with closing(app.db.connect()) as conn:
        initial = _preview_access(conn, app.settings, plugin, spec, values, gid)
    try:
        answer = await spec.callback(app, values)
    except ProfileError:
        raise
    except ValueError as exc:
        raise ProfileError(str(exc)) from None
    if not isinstance(answer, (str, MediaReply)):
        raise ProfileError("没有可展示的结果。", 409)
    content = {
        "text": answer.text if isinstance(answer, MediaReply) else str(answer),
        "image": base64.b64encode(answer.image).decode()
        if isinstance(answer, MediaReply) and answer.image
        else "",
    }
    with app.db.transaction() as conn:
        if _preview_access(conn, app.settings, plugin, spec, values, gid) != initial:
            raise ProfileError("查询权限或订阅已变化，请重新查询。", 409)
        if plugin.private_only or plugin.owner_only:
            # An owner-only result must never become a transferable QQ artifact.
            return {"message": "查询完成，仅供主人查看。", "data": {"text": content["text"], "has_image": False}}
        # Persist the authorization snapshot, never another copy of the user's query.
        content["source"] = {"kind": spec.kind, "plugin": plugin.name, "gid": gid, "access": packed(initial)}
        identifier = uuid.uuid4().hex
        conn.execute(
            "DELETE FROM admin_artifacts WHERE bot=? AND created_at<?",
            (app.settings.bot_qq, time.time() - 3600),
        )
        conn.execute(
            "INSERT INTO admin_artifacts VALUES(?,?,'preview',?,?)",
            (app.settings.bot_qq, identifier, packed(content).encode(), time.time()),
        )
    return {
        "message": "查询完成，结果只在网页展示。",
        "data": {"artifact_id": identifier, "text": content["text"], "has_image": bool(content["image"])},
    }


def require_preview(conn, settings, plugins, data):
    source = data.get("source") or {}
    gid = source.get("gid")
    for plugin in plugins:
        if plugin.name != source.get("plugin") or plugin.private_only or plugin.owner_only:
            continue
        for spec in plugin.previews:
            if spec.kind == source.get("kind"):
                values = {"group": gid, "kind": spec.kind}
                current = _preview_access(conn, settings, plugin, spec, values, gid)
                if packed(current) == source.get("access"):
                    return
    raise ProfileError("原查询授权或订阅已变化，请重新查询。", 409)


async def _send_sticker(app, req, identifier, operation_id):
    """The console selects an exact asset ID. Never fall back to a numeric name."""
    from packages.core.outbound_media import MediaReply
    from packages.core.stickers import AUTO_TTL, MAX_IMAGE_BYTES, StickerError, _digest

    service = app.stickers

    def asset():
        try:
            scope = service._require(req, owner=True)
        except StickerError as exc:
            raise ProfileError(str(exc), 403) from None
        with closing(app.db.connect()) as conn:
            row = conn.execute(
                """SELECT scope,digest,image FROM sticker_assets
                   WHERE id=? AND scope IN (?,?) AND face_id IS NULL
                   AND typeof(image)='blob' AND length(image)=size AND size BETWEEN 1 AND ?
                   AND (manual=1 OR seen_at>?)""",
                (identifier, scope, f"{req.bot_id}:global", MAX_IMAGE_BYTES, service.clock() - AUTO_TTL),
            ).fetchone()
        if not row or row["digest"] != _digest(row["image"]):
            raise ProfileError("图片不存在、已过期或内容已变化，请刷新图库。", 409)
        return tuple(row)

    original = asset()

    def allowed():
        try:
            return asset() == original
        except ProfileError:
            return False

    return await _deliver_reply(app, req, MediaReply(image=original[2], sticker=True), allowed, operation_id)


async def send_artifact(app, params, operation_id):
    import base64
    from apps.qqbot.router import Request
    from packages.core.outbound_media import MediaReply

    store = workspace(app)
    gid = number(params["group"], zero=True)
    task_scope(app, store, gid)
    identifier = checked_text(params["artifact"], 80)
    with closing(app.db.connect()) as conn:
        row = conn.execute(
            "SELECT payload FROM admin_artifacts WHERE bot=? AND id=? AND created_at>?",
            (app.settings.bot_qq, identifier, time.time() - 3600),
        ).fetchone()
    if not row:
        raise ProfileError("结果已过期，请重新查询。", 404)
    data = json.loads(row[0])
    with closing(app.db.connect()) as conn:
        require_preview(conn, app.settings, app.plugins, data)

    def allowed():
        if gid and gid not in app.groups:
            return False
        with closing(app.db.connect()) as conn:
            if not conn.execute("SELECT 1 FROM admin_artifacts WHERE bot=? AND id=? AND created_at>?",
                                (app.settings.bot_qq, identifier, time.time() - 3600)).fetchone():
                return False
            try:
                require_preview(conn, app.settings, app.plugins, data)
            except ProfileError:
                return False
        return True

    result = (
        MediaReply(text=data["text"], image=base64.b64decode(data["image"]))
        if data["image"]
        else data["text"]
    )
    req = Request(
        app.settings.bot_qq,
        app.settings.owner_qq,
        "group" if gid else "private",
        gid or app.settings.owner_qq,
        "",
    )
    return await _deliver_reply(app, req, result, allowed, operation_id)


async def _deliver_reply(app, req, result, allowed, operation_id):
    """Keep the reviewed recipient fixed across transport and delivery-log callbacks."""
    from apps.qqbot.transport import send_reply
    from packages.core.chat import ConversationScope
    from packages.core.napcat import NapCatClient, SendRejected

    bot, owner, kind, target = req.bot_id, req.user_id, req.kind, req.target_id
    gid = target if kind == "group" else 0
    req.message_id = "admin-send:" + operation_id

    def permitted():
        return (
            (app.settings.bot_qq, app.settings.owner_qq) == (bot, owner)
            and (req.bot_id, req.user_id, req.kind, req.target_id) == (bot, owner, kind, target)
            and (not gid or gid in app.groups)
            and allowed()
        )

    client = NapCatClient(app.settings)
    try:
        async def send(message, **kwargs):
            body = {
                "message": [{"type": segment.type, "data": segment.data} for segment in message],
                "group_id" if gid else "user_id": target,
            }
            if not permitted():
                raise SendRejected("Access revoked before submission")
            return await client.call("send_group_msg" if gid else "send_private_msg", body)

        report = await send_reply(
            app.chat.deliveries,
            ConversationScope(bot, kind, target),
            req,
            result,
            send,
            permitted,
            quote_reply=False,
        )
    finally:
        close_fn = getattr(client, "close", None)
        if callable(close_fn):
            await close_fn()
    if report and report.state == "failed" and not report.parts_sent:
        return {
            "message": "未能发送，请核对授权和目标。",
            "outcome": "failed",
            "data": {"group_id": str(gid)},
        }
    outcome = "done" if report and report.state == "sent" else "uncertain"
    return {
        "message": "发送回执已确认。" if outcome == "done" else "发送结果需核对，不会自动重发。",
        "outcome": outcome,
        "data": {"group_id": str(gid)},
    }
