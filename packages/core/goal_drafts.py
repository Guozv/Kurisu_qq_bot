"""Versioned DDL proposals. A confirmation and its private reminder commit together."""

from __future__ import annotations

import json
import re
import secrets
import unicodedata

from packages.core.goal_event_facts import stamp
from packages.core.personal_delivery import state
from services.ddl_reminder import ReminderService
from services.ddl_reminder.service import DEFAULT_OFFSETS

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_goal_drafts(
 id TEXT PRIMARY KEY, goal TEXT NOT NULL REFERENCES agent_goals(id) ON DELETE CASCADE,
 goal_version INTEGER NOT NULL, event TEXT NOT NULL REFERENCES agent_events(id) ON DELETE CASCADE,
 version INTEGER NOT NULL, action TEXT NOT NULL, status TEXT NOT NULL,
 title TEXT NOT NULL, due REAL NOT NULL, old_due REAL NOT NULL, reminder_id INTEGER NOT NULL,
 original_revision INTEGER NOT NULL, url TEXT NOT NULL, created REAL NOT NULL, decided REAL NOT NULL DEFAULT 0,
 UNIQUE(event,version,goal_version));
CREATE INDEX IF NOT EXISTS goal_pending_drafts ON agent_goal_drafts(goal,goal_version,status);
"""


def allowed(c, s, goal):
    return (
        goal["owner"] == s.owner_qq
        and goal["bot"] == s.bot_qq
        and any(src["kind"] == "ddl" and not src.get("target") for src in goal["spec"]["sources"])
        and state(c, "features", "ddl", s.ddl_enabled)
        and c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='ddl_reminders'").fetchone()
        is not None
    )


def _subject(title):
    text = unicodedata.normalize("NFKC", title).casefold()
    text = re.sub(r"[\W_]+", "", text)
    return re.sub(r"(?:的?通知|公告|截止(?:日期|时间)?|提醒|ddl)+$", "", text).removeprefix("关于")


def _matches(c, goal, event):
    """Do not edit on a shared keyword, matching date or embedding alone."""
    subject = _subject(event["title"])
    for row in c.execute(
        "SELECT * FROM ddl_reminders WHERE owner_id=? AND status='active' ORDER BY id",
        (goal["owner"],),
    ):
        if row["id"] == event["reminder_id"] or (subject and _subject(row["title"]) == subject):
            yield row


def propose(c, s, goal, event, now):
    if event["status"] != "verified" or event["due"] <= now or not allowed(c, s, goal):
        return "", ""
    existing = list(_matches(c, goal, event))
    same = next((r for r in existing if r["due_at"] == event["due"]), None)
    if same:
        c.execute("UPDATE agent_events SET reminder_id=? WHERE id=?", (same["id"], event["id"]))
        return "", "已有相同的私人 DDL。"
    if len(existing) > 1:
        return "", "有多个相近的私人 DDL，请核对原提醒。"
    original = existing[0] if existing else None
    if original:
        if not any(event["due"] - offset * 60 >= now for offset in json.loads(original["remind_minutes"])):
            return "", "原有提前量已错过全部提醒时间，请手动核对。"
        c.execute("UPDATE agent_events SET reminder_id=? WHERE id=?", (original["id"], event["id"]))
    identifier = secrets.token_hex(8)
    c.execute(
        """INSERT INTO agent_goal_drafts(id,goal,goal_version,event,version,action,status,
        title,due,old_due,reminder_id,original_revision,url,created)
        VALUES(?,?,?,?,?,?,'pending',?,?,?,?,?,?,?)""",
        (
            identifier,
            goal["id"],
            goal["version"],
            event["id"],
            event["version"],
            "edit" if original else "create",
            original["title"] if original else event["title"],
            event["due"],
            original["due_at"] if original else 0,
            original["id"] if original else 0,
            original["revision"] if original else 0,
            event["url"],
            now,
        ),
    )
    if original:
        return identifier, f"待确认修改私人 DDL #{original['id']}，原截止 {stamp(original['due_at'])}。"
    return identifier, "待确认新增私人 DDL。"


def pending(c, s, goal, now):
    if not allowed(c, s, goal):
        return []
    return [
        dict(row)
        for row in c.execute(
            """SELECT d.* FROM agent_goal_drafts d JOIN agent_events e ON e.id=d.event
            WHERE d.goal=? AND d.goal_version=? AND d.status='pending' AND d.due>?
            AND e.version=d.version AND e.status='verified' ORDER BY d.due""",
            (goal["id"], goal["version"], now),
        )
    ]


def decide(c, s, goal, draft_id, action, now):
    if action not in ("confirm", "ignore"):
        raise ValueError("无效的草稿操作。")
    if not allowed(c, s, goal):
        raise PermissionError("目标未授权私人 DDL 或功能已关闭。")
    draft = c.execute(
        """SELECT * FROM agent_goal_drafts WHERE goal=? AND goal_version=? AND id=?""",
        (goal["id"], goal["version"], draft_id),
    ).fetchone()
    if not draft or draft["status"] != "pending" or draft["due"] <= now or now >= goal["ends"]:
        raise ValueError("草稿已处理或过期。")
    event = c.execute(
        """SELECT * FROM agent_events WHERE goal=? AND id=? AND version=? AND due=? AND status='verified'""",
        (goal["id"], draft["event"], draft["version"], draft["due"]),
    ).fetchone()
    if not event:
        raise ValueError("公告版本已变化，请查看最新证据。")
    if action == "ignore":
        c.execute("UPDATE agent_goal_drafts SET status='ignored',decided=? WHERE id=?", (now, draft_id))
        return "已忽略此版本的提醒草稿。"
    previous = list(_matches(c, goal, event))
    service = ReminderService(s, None)
    options = dict(require_feature=True, now=now, connection=c)
    if draft["action"] == "edit":
        if len(previous) != 1 or (
            previous[0]["id"],
            previous[0]["revision"],
            previous[0]["due_at"],
            previous[0]["title"],
        ) != (draft["reminder_id"], draft["original_revision"], draft["old_due"], draft["title"]):
            raise ValueError("原提醒已变化，请重新核对。")
        offsets = json.loads(previous[0]["remind_minutes"])
        if not any(draft["due"] - offset * 60 >= now for offset in offsets):
            raise ValueError("原有提前量已错过全部提醒时间。")
        result, _ = service.edit_with_snapshot(
            goal["owner"],
            draft["reminder_id"],
            draft["title"],
            draft["due"],
            offsets,
            expected_revision=draft["original_revision"],
            **options,
        )
        message = "已修改私人 DDL"
    else:
        if previous:
            raise ValueError("已有相同事项，请重新核对。")
        result, _ = service.create_with_snapshot(
            goal["owner"],
            draft["title"],
            draft["due"],
            DEFAULT_OFFSETS,
            **options,
        )
        message = "已新增私人 DDL"
    c.execute("UPDATE agent_events SET reminder_id=? WHERE id=?", (result["id"], event["id"]))
    c.execute(
        "UPDATE agent_goal_drafts SET status='confirmed',decided=?,reminder_id=? WHERE id=?",
        (now, result["id"], draft_id),
    )
    return f"{message} #{result['id']}。"
