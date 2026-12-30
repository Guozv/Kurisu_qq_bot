"""Interpret a narrow set of corrections against verified receipts. No arbitrary commands or copied text."""

from __future__ import annotations

import json
import re

from . import memory_candidates, memory_events
from .message_images import _message_id
from .profile_memory import ProfileError

KINDS = {
    "wrong": ("记忆有误", r"(?:这条|这里|这个)?(?:你|你又)?记错(?:了|啦|了吧)?"),
    "joke": ("本人澄清是玩笑", r"(?:那|这)?(?:个|句|条)?(?:是)?我(?:在)?开(?:个)?玩笑(?:的|而已)?"),
    "speaker": ("发言人归属有误", r"(?:那|这)?(?:句|条)?不是我说的(?:[，,。]?是.{1,20}说的)?"),
    "cancel": (
        "活动已取消",
        r"(?:那个|这个|那场|这场)?(?:活动|比赛|聚餐|会议|春游|团建)(?:早就|已经|已|早)?取消(?:了)?",
    ),
    "stopped": (
        "不再玩这款游戏",
        r"我(?:现在)?(?:已经|早就)?(?:不再玩|不玩)(?:这个|这款|那个|那款)?游戏(?:了)?",
    ),
}
_GAME = re.compile(r"游戏|打瓦|玩瓦|无畏契约|英雄联盟|CS(?:2|GO)?\b|LOL\b|DOTA|原神|开黑", re.I)


def classify(text):
    if not text or len(text) > 90:
        return ""
    normalized = "".join(text.split()).rstrip("。！!~～，,.")
    return next((kind for kind, (_, pattern) in KINDS.items() if re.fullmatch(pattern, normalized)), "")


def _trace(conn, bot, gid, receipt, actor, now):
    # Never infer an unrelated group member's source from an unquoted reaction.
    rows = conn.execute(
        # Include untraced deliveries in the uniqueness check. A reused receipt
        # must not resolve to an older message just because it has a trace.
        "SELECT t.* FROM chat_deliveries d LEFT JOIN group_memory_traces t "
        "ON t.delivery=d.id AND t.bot=? AND t.gid=? AND t.recipient=d.sender "
        "WHERE d.scope=? AND d.state='sent' AND d.created_at<=? "
        "AND d.created_at>=? AND "
        + (
            "EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(d.receipts) THEN d.receipts ELSE '[]' END) "
            "WHERE type IN ('text','integer') AND CAST(value AS TEXT)=?)"
            if receipt
            else (
                "d.sender=? AND NOT EXISTS(SELECT 1 FROM chat_deliveries latest "
                "WHERE latest.scope=d.scope AND latest.sender=d.sender AND latest.state='sent' "
                "AND latest.id<>d.id AND latest.created_at>=d.created_at)"
            )
        )
        + " LIMIT 2",
        (bot, gid, f"{bot}:group:{gid}", now + 1, now - (7 * 86400 if receipt else 120), receipt or actor),
    ).fetchall()
    return rows[0] if len(rows) == 1 and rows[0]["delivery"] is not None else None


def _suitable(kind, row):
    if kind == "cancel":
        return row["category"] in memory_events.CATEGORIES
    if kind == "stopped":
        return row["category"] == "fact" and _GAME.search(row["topic"] + row["summary"])
    return True


def _personal_fact(row, uid):
    subjects = set(json.loads(row["subjects_json"]))
    return subjects == {uid} if subjects else row["publisher"] == uid and row["origin"] == "self"


def _own(row, uid, kind):
    if row["origin"] == "owner" or row["pinned"]:
        return False
    if row["category"] == "fact":
        return _personal_fact(row, uid)
    return row["publisher"] == uid and kind in {"cancel", "wrong", "joke", "speaker"}


def apply(conn, store, row, kind, *, owner=False):
    updates = {"status": "invalid", "conflict": 0, "conflict_until": None}
    if kind == "cancel":
        summary = row["topic"] + "已取消"
        event = memory_events.load(row) or memory_events.extract(summary, row["topic"], store.clock())
        event.update(state="cancelled", revised=True)
        updates.update(
            status="active",
            summary=summary,
            event_json=json.dumps(event, ensure_ascii=False),
            confirmed_at=store.clock(),
            keywords_json="[]",
            end_at=store.clock(),
            expires_at=max(store.clock() + 86400, row["expires_at"] or 0),
        )
    elif kind == "stopped":
        updates.update(
            status="active",
            summary="本人已明确表示不再玩该游戏。",
            keywords_json="[]",
            confirmed_at=store.clock(),
            end_at=store.clock(),
            expires_at=None,
        )
    if kind in {"cancel", "stopped"}:
        updates.update(
            proofs_json="[]",
            evidence_speakers_json="[]",
            support_count=0,
            evidence_ids_json="[]",
            confidence=1.0,
            origin="owner" if owner or row["origin"] == "owner" else "self",
        )
    memory_candidates.purge(conn, store.bot, row["gid"], topic=row["topic"])
    store._close_pending(conn, row)
    store._change(conn, row, updates)
    store._bump_epoch(row["gid"], conn)


def _withdraw_preference(conn, profiles, gid, actor, versions):
    """A unique, visible game preference may be withdrawn by its subject. Never edit the base."""
    if str(actor) not in versions or not profiles.enabled(conn, gid):
        return False
    doc = profiles._doc(conn, gid, actor)
    if doc["revision"] != versions[str(actor)]:
        return False
    matches = [
        f
        for f in profiles._visible(doc)
        if f["source"] == "auto" and f["kind"] == "preference" and not f.get("pinned")
        and _GAME.search(f["topic"] + f["text"])
    ]
    if len(matches) != 1:
        return False
    profiles._initial_version(conn, gid, actor, doc)
    matches[0].update(status="deleted", updated_at=profiles.clock())
    profiles._version(conn, gid, actor, doc, "self:" + str(actor), "withdraw_game_preference")
    return True


def receive(chat, req):
    kind = classify(req.text)
    if not kind:
        return None
    interactions, store = chat.interactions, chat.group_memory
    receipt = _message_id(req.reply_message_id)
    if req.reply_message_id is not None and not receipt:
        return None
    if not receipt and not req.addressed:
        return None
    at = interactions._incoming(req)
    if at is None:
        return None
    gid, actor, bot = req.target_id, req.user_id, req.bot_id
    with chat.db.transaction() as conn:
        if (
            not interactions._enabled(conn, gid, "feedback")
            or not interactions._fresh(conn, gid, actor, at)
            or not chat.group_archive._ltm_enabled(conn)
            or not chat.group_archive._archive_enabled(conn)
            or interactions.profiles._base(conn, gid, actor)["kind"] == "bot"
        ):
            return None
        snapshot = _trace(conn, bot, gid, receipt, actor, at)
        if not snapshot or not interactions._fresh(conn, gid, actor, snapshot["at"]):
            return None
        matches = []
        refs = json.loads(snapshot["refs"])
        if len(refs) > 1 and kind in {"wrong", "joke", "speaker"}:
            return "这条回复参考了多条记忆。你想纠正哪一件事？请补充具体主题。"
        for identifier, (version, source) in refs.items():
            if source in {"timeline", "history"}:
                continue
            row = store._lookup(conn, gid, int(identifier))
            if not row or row["version"] != version or store._public_row(row)["status"] != "active":
                # Dropping a stale match can silently redirect a correction to
                # the remaining fact or to an unrelated profile preference.
                return "原回复引用的记忆已经变更或过期，请说明要改的具体内容。" if receipt else None
            if _suitable(kind, row) and (kind != "stopped" or _personal_fact(row, actor)):
                matches.append(row)
        if len(matches) > 1:
            return "这条回复参考了多条记忆。你想纠正哪一件事？请补充具体主题。"
        if not matches:
            if (
                not refs
                and kind == "stopped"
                and actor == snapshot["recipient"]
                and _withdraw_preference(
                    conn, interactions.profiles, gid, actor, json.loads(snapshot["profiles"])
                )
            ):
                return "已撤下你之前的游戏偏好。"
            return "这条回复没有可唯一核对的当前记忆，请说一下要改的具体内容。" if receipt else None
        row = matches[0]
        can_apply = (actor == chat.settings.owner_qq and kind != "stopped") or _own(row, actor, kind)
        result = conn.execute(
            "INSERT OR IGNORE INTO group_memory_reviews "
            "(bot,gid,mid,actor,kind,status,memory_id,version,at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                bot,
                gid,
                _message_id(req.message_id),
                actor,
                kind,
                "applied" if can_apply else "pending",
                row["id"],
                row["version"],
                at,
            ),
        )
        if not result.rowcount:
            return "这条反馈已经处理过了。"
        memory_candidates.count(conn, bot, gid, at, "feedback" if can_apply else "suggestion")
        if not can_apply:
            return "收到纠错建议，已交给主人审核，当前记忆保持原样。"
        apply(conn, store, row, kind, owner=actor == chat.settings.owner_qq)
        # A profile included in the same reply may concern a different game.
        # Correct only the particular group fact identified by the trace.
        return {
            "cancel": "已将这项活动更新为已取消。",
            "stopped": "已更新这条群记忆中的游戏偏好。",
            "speaker": "已撤下错误归属，未把它记到其他人名下。",
            "joke": "已撤下这条事实记录，后续不会再当真。",
        }.get(kind, "已将这条记忆标为失效，历史版本仍保留。")


def review(conn, store, gid, key, approve):
    record = conn.execute(
        "SELECT * FROM group_memory_reviews WHERE id=? AND bot=? AND gid=? AND status='pending'",
        (key, store.bot, gid),
    ).fetchone()
    if not record or record["at"] < store.clock() - 30 * 86400:
        raise ProfileError("建议已处理或不存在。", 409)
    if approve:
        row = store._lookup(conn, gid, record["memory_id"])
        if not row or store._public_row(row)["status"] != "active" or row["version"] != record["version"]:
            raise ProfileError("记忆已经变更，请刷新核对。", 409)
        if record["kind"] == "stopped" and not _personal_fact(row, record["actor"]):
            raise ProfileError("反馈人不是这条偏好的唯一当事人，请忽略该建议。", 409)
        apply(conn, store, row, record["kind"], owner=True)
    memory_candidates.count(conn, store.bot, gid, store.clock(), "approved" if approve else "rejected_review")
    conn.execute(
        "UPDATE group_memory_reviews SET status=? WHERE id=?", ("approved" if approve else "rejected", key)
    )
