"""Group-local interaction evidence and reversible, receipt-bound feedback.

No table stores message text. Only labels from the fixed vocabulary below
can reach a prompt. Observations never create or edit profile facts.
"""
from __future__ import annotations

from dataclasses import dataclass
import time
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

from packages.core import chat_runtime
from packages.core.message_images import _message_id
from packages.core.profile_memory import ProfileError, ProfileMemory, number, packed, state

DAY = 86400
PAGE = 25
SCHEMA = """
CREATE TABLE IF NOT EXISTS interaction_authors (
 bot INTEGER NOT NULL, gid INTEGER NOT NULL, mid TEXT NOT NULL, uid INTEGER NOT NULL, at REAL NOT NULL,
 PRIMARY KEY(bot,gid,mid)
);
CREATE INDEX IF NOT EXISTS interaction_authors_age ON interaction_authors(bot,at);
CREATE TABLE IF NOT EXISTS interaction_evidence (
 bot INTEGER NOT NULL, gid INTEGER NOT NULL, mid TEXT NOT NULL, first INTEGER NOT NULL,
 second INTEGER NOT NULL, kind TEXT NOT NULL, at REAL NOT NULL, day TEXT NOT NULL,
 PRIMARY KEY(bot,gid,mid)
);
CREATE INDEX IF NOT EXISTS interaction_pair ON interaction_evidence(bot,gid,first,second,kind,at);
CREATE INDEX IF NOT EXISTS interaction_evidence_age ON interaction_evidence(bot,at);
CREATE TABLE IF NOT EXISTS interaction_feedback (
 id INTEGER PRIMARY KEY AUTOINCREMENT, bot INTEGER NOT NULL, gid INTEGER NOT NULL,
 mid TEXT NOT NULL, actor INTEGER NOT NULL, recipient INTEGER NOT NULL, receipt TEXT NOT NULL,
 kind TEXT NOT NULL, asset INTEGER NOT NULL, at REAL NOT NULL, status TEXT NOT NULL,
 authority TEXT NOT NULL, UNIQUE(bot,gid,mid), UNIQUE(bot,gid,receipt,actor,kind)
);
CREATE INDEX IF NOT EXISTS interaction_status ON interaction_feedback(bot,gid,status,kind);
"""

# Earlier authorized labels remain readable. New passive observations only
# record direct QQ interactions. A message alone cannot establish a habit.
HABITS = {
    "direct": "直接互动",
    "address": "称呼“大佬”",
    "casual": "称呼“老哥”",
    "mentor": "称呼“老师”",
    "serious": "认真回答的请求",
    "irony": "反串玩笑",
    "banter": "互相打趣",
    "meme": "接梗",
    "tease": "轻松调侃",
    "laugh": "笑声回应",
    "brief": "简短回复的请求",
    "detailed": "详细解释的请求",
    "tone": "轻松语气的请求",
    "spoiler": "避免剧透的请求",
    "hardware": "电脑硬件",
    "games": "游戏",
    "code": "编程",
    "food": "美食",
    "music": "音乐",
    "sport": "体育",
}
RULES = {
    "restrained": "收紧本群自动接话",
    "meme": "轻松闲聊时可适度接梗",
    "not_sticker": "本群自动配图排除此图",
    "gpu": "不再沿用本人过去的显卡信息",
    "no_name": "回复本人时不用昵称或外号",
}
PERSONAL = {"gpu", "no_name"}
ACKNOWLEDGEMENTS = {
    "gpu": "以后不沿用你以前的显卡信息，需要时再向你确认。",
    "no_name": "以后回复你时，我会省去昵称和外号。",
    "meme": "轻松聊天时我会适当接梗。",
    "restrained": "本群主动接话会更谨慎。",
    "not_sticker": "本群自动配图时会排除这张图。",
}
GUIDANCE = {
    "gpu": "当前发言人的旧显卡信息已不适用。需要型号时请本人重新确认，不推测新型号。",
    "no_name": "直接回答当前发言人，不使用昵称、外号或旧称呼。",
    "meme": "轻松闲聊中可适度接对方正在玩的梗，严肃话题保持克制。",
    "restrained": "回复尽量简洁，避免无必要的插话。",
}


def _valid_id(uid):
    return type(uid) is int and 0 < uid < 2**63


@dataclass(frozen=True, repr=False)
class Receipt:
    delivery: str
    message_id: str
    recipient: int
    sent: float
    asset: int = 0


def _exists(conn, table):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()


class InteractionStore:
    def __init__(self, settings, db, *, clock=time.time):
        self.settings, self.db, self.clock = settings, db, clock
        self.bot = settings.bot_qq
        self.zone = ZoneInfo(getattr(settings, "timezone", "Asia/Hong_Kong"))
        self.profiles = ProfileMemory(settings, db, clock=clock)
        db.execute_script(SCHEMA)

    def _enabled(self, conn, gid, key):
        return self.profiles._allowed(conn, gid) and chat_runtime.controls(self.db, self.bot, gid)[key] is True

    def _scope(self, gid):
        return f"{self.bot}:group:{gid}"

    def _fresh(self, conn, gid, uid, at):
        scope = self._scope(gid)
        group = state(conn, "group_context_reset", scope, {}) or {}
        member = state(conn, "group_member_reset", f"{scope}:{uid}", {}) or {}
        return at > max(group.get("at", 0), member.get("at", 0))

    def _learn(self, conn, gid, uid, at):
        return (self.profiles.learning(conn, gid, uid) and self._fresh(conn, gid, uid, at)
                and at > max(self.profiles._doc(conn, gid, i)["since"] for i in (0, uid)))

    def _incoming(self, req):
        if (req.kind != "group" or req.bot_id != self.bot or req.user_id == self.bot
                or not _valid_id(req.user_id) or not _valid_id(req.target_id)
                or req.forward_ids or req.share_cards or req.has_nonchat_segments or not _message_id(req.message_id)):
            return None
        now = self.clock()
        at = now if req.message_time is None else req.message_time
        return at if type(at) in (int, float) and now-300 <= at <= now+30 else None

    def _peer(self, conn, gid, uid, mentioned, reply_id, at):
        targets = {v for v in mentioned if _valid_id(v) and v != self.bot}
        if reply_id is not None:
            row = conn.execute(
                "SELECT uid FROM interaction_authors WHERE bot=? AND gid=? AND mid=? AND at>? AND at<=?",
                (self.bot, gid, _message_id(reply_id), at-DAY, at),
            ).fetchone()
            if not row:
                return None
            targets.add(row["uid"])
        if len(targets) == 1 and uid not in targets:
            return targets.pop()
        return None

    def observe(self, req):
        at = self._incoming(req)
        text = (req.text or "").strip()
        if (at is None or not text or text.startswith(("#", "/")) or len(text) > 2000
                or req.feedback):
            return
        gid, uid, mid = req.target_id, req.user_id, _message_id(req.message_id)
        with self.db.transaction() as conn:
            if not self._enabled(conn, gid, "relations") or not self._learn(conn, gid, uid, at):
                return
            self._expire(conn)
            if not conn.execute("INSERT OR IGNORE INTO interaction_authors VALUES(?,?,?,?,?)",
                                (self.bot, gid, mid, uid, at)).rowcount:
                return
            peer = self._peer(conn, gid, uid, req.mentioned_user_ids, req.reply_message_id, at)
            if not peer or not self._learn(conn, gid, peer, at):
                return
            day = datetime.fromtimestamp(at, self.zone).date().isoformat()
            conn.execute("INSERT OR IGNORE INTO interaction_evidence VALUES(?,?,?,?,?,?,?,?)",
                         (self.bot, gid, mid, *sorted((uid, peer)), "direct", at, day))

    def habit_candidates(self, conn, gid, rows):
        """Expose only an opaque marker for verified edges already in the learning batch."""
        if not self._enabled(conn, gid, "relations"):
            return {}
        sources = {}
        for row in rows:
            edge = conn.execute(
                "SELECT first,second,at FROM interaction_evidence WHERE bot=? AND gid=? AND mid=? "
                "AND kind='direct' AND at=?",
                (self.bot, gid, row["message_id"], row["at"]),
            ).fetchone()
            if not edge or row["uid"] not in edge[:2] or not all(
                self._learn(conn, gid, uid, edge["at"]) for uid in edge[:2]
            ):
                continue
            sources[row["message_id"]] = tuple(edge)
        return sources

    def label_habits(self, conn, gid, rows, offered, labels):
        """Update one existing edge per model label. Never create an edge from a model output."""
        if not isinstance(labels, dict) or not labels or len(labels) > len(offered):
            return
        allowed = self.habit_candidates(conn, gid, rows)
        for n, (mid, edge) in enumerate(offered.items(), 1):
            kind = labels.get(f"D{n}")
            if not isinstance(kind, str) or kind not in HABITS or allowed.get(mid) != edge:
                continue
            conn.execute(
                "UPDATE interaction_evidence SET kind=? WHERE bot=? AND gid=? AND mid=? AND kind='direct'",
                (kind, self.bot, gid, mid),
            )

    def _habits(self, conn, gid, pair=None):
        now = self.clock()
        params = (self.bot, gid, now-90*DAY, *(sorted(pair) if pair else ()))
        rows = conn.execute(
            "SELECT first,second,kind,count(*) AS n,count(DISTINCT day) AS days,max(at) AS last_at "
            "FROM interaction_evidence WHERE bot=? AND gid=? AND at>?"
            + (" AND first=? AND second=?" if pair else "")
            + " GROUP BY first,second,kind HAVING n>=3 AND days>=2 ORDER BY last_at DESC,first,second,kind",
            params,
        )
        allowed = {}
        for row in rows:
            a, b, kind = row["first"], row["second"], row["kind"]
            for uid in (a, b):
                if uid not in allowed:
                    allowed[uid] = self.profiles.learning(conn, gid, uid)
            if allowed[a] and allowed[b] and kind in HABITS:
                age = max(0, now-row["last_at"])
                yield {"first": str(a), "second": str(b), "label": HABITS[kind], "n": row["n"],
                       "days": row["days"], "last_at": row["last_at"], "weight": .5**int(age//(30*DAY))}

    def receipt(self, conn, gid, receipt, at):
        """Require one unique successful text or sticker delivery, even across receipt types."""
        if not receipt:
            return None
        scope = self._scope(gid)
        since = self.clock()-7*DAY
        matches = conn.execute(
            "SELECT id,sender,created_at,0 FROM chat_deliveries WHERE scope=? AND state='sent' "
            "AND created_at BETWEEN ? AND ? AND EXISTS (SELECT 1 FROM json_each("
            "CASE WHEN json_valid(receipts) THEN CASE WHEN json_type(receipts)='array' THEN receipts END END) "
            "WHERE type IN ('integer','text') AND CAST(value AS TEXT)=?) LIMIT 2",
            (scope, since, at+1, receipt),
        ).fetchall()
        if _exists(conn, "sticker_auto_decisions"):
            matches += conn.execute(
                "SELECT d.id,d.sender,s.at,s.asset_id FROM sticker_auto_decisions s JOIN chat_deliveries d "
                "ON d.id=s.delivery_id AND d.scope=s.scope AND d.state='sent' WHERE s.scope=? AND s.status='sent' "
                "AND s.receipt=? AND s.at BETWEEN ? AND ? AND s.asset_id>0 LIMIT 2",
                (scope, receipt, since, at+1),
            ).fetchall()
        if len(matches) == 1:
            delivery, recipient, sent, asset = matches[0]
            if self._fresh(conn, gid, recipient, sent):
                return Receipt(delivery, receipt, recipient, sent, asset)
        return None

    def accepts(self, conn, req, at):
        gid, uid = req.target_id, req.user_id
        return (at is not None and self._enabled(conn, gid, "feedback")
                and self._fresh(conn, gid, uid, at)
                and self.profiles._base(conn, gid, uid)["kind"] != "bot"
                and not (_exists(conn, "group_reply_blacklist") and conn.execute(
                    "SELECT 1 FROM group_reply_blacklist WHERE bot_id=? AND group_id IN (0,?) AND user_id=?",
                    (self.bot, gid, uid),
                ).fetchone()))

    def feedback(self, req, kind, *, conn=None):
        """Apply a validated model choice. No user text or inferred identities reach storage."""
        if conn is None:
            with self.db.transaction() as tx:
                return self.feedback(req, kind, conn=tx)
        at = self._incoming(req)
        if kind not in RULES or not self.accepts(conn, req, at):
            return None
        gid, uid, mid = req.target_id, req.user_id, _message_id(req.message_id)
        receipt = _message_id(req.reply_message_id)
        source = self.receipt(conn, gid, receipt, at)
        if (not source or not self._fresh(conn, gid, uid, source.sent)
                or bool(source.asset) != (kind == "not_sticker")):
            return None
        recipient, asset = source.recipient, source.asset
        # A first-person correction can only affect the writer's own future replies.
        if kind in PERSONAL and recipient == uid:
            authority = "self"
        elif uid == self.settings.owner_qq:
            authority = "owner"
        else:
            authority = "member"
        status = "pending" if authority == "member" else "active"
        inserted = conn.execute(
            "INSERT OR IGNORE INTO interaction_feedback "
            "(bot,gid,mid,actor,recipient,receipt,kind,asset,at,status,authority) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (self.bot, gid, mid, uid, recipient or 0, receipt, kind, asset, at, status, authority),
        )
        if not inserted.rowcount:
            return "这条反馈已经处理过了。"
        if status == "pending":
            return "收到建议，已交给主人审核。"
        return "已生效。" + ACKNOWLEDGEMENTS[kind]

    def _active(self, conn, gid, uid=None):
        if not self._enabled(conn, gid, "feedback"):
            return []
        return [r for r in conn.execute(
            "SELECT DISTINCT kind,asset,actor FROM interaction_feedback WHERE bot=? AND gid=? AND status='active'",
            (self.bot, gid),
        ) if r["kind"] not in PERSONAL or uid == r["actor"]]

    def restrained(self, gid):
        with closing(self.db.connect()) as conn:
            return any(r["kind"] == "restrained" for r in self._active(conn, gid))

    def blocked_assets(self, gid):
        with closing(self.db.connect()) as conn:
            return {r["asset"] for r in self._active(conn, gid) if r["kind"] == "not_sticker"}

    def prompt(self, gid, uid, mentioned=(), reply_id=None):
        lines = []
        with closing(self.db.connect()) as conn:
            active = {r["kind"] for r in self._active(conn, gid, uid)}
            lines.extend(text for k, text in GUIDANCE.items() if k in active)
            if "no_name" not in active and self._enabled(conn, gid, "relations"):
                peer = self._peer(conn, gid, uid, mentioned, reply_id, self.clock()+30)
                if peer:
                    habits = list(self._habits(conn, gid, (uid, peer)))
                    if habits:
                        recent = [h["label"] for h in habits if h["weight"] == 1]
                        labels = recent[:2] or [habits[0]["label"]]
                        when = "近期" if recent else "较早"
                        caveat = "" if recent else "近期没有新证据，可能已变化。"
                        lines.append(when + "的直接互动中出现过" + "、".join(labels) + "。" + caveat
                                     + "只作语气参考，不推断双方关系、身份或经历，不主动套用称呼。")
        return "\n".join(lines)

    def reset(self, gid, uid=None, *, conn=None):
        if conn is None:
            with self.db.transaction() as tx:
                return self.reset(gid, uid, conn=tx)
        for table, members in (
            ("interaction_authors", ("uid",)),
            ("interaction_evidence", ("first", "second")),
            ("interaction_feedback", ("actor", "recipient")),
        ):
            predicate = " AND (" + " OR ".join(f"{col}=?" for col in members) + ")" if uid is not None else ""
            params = (self.bot, gid, *((uid,)*len(members) if uid is not None else ()))
            conn.execute(f"DELETE FROM {table} WHERE bot=? AND gid=?" + predicate, params)
        if _exists(conn, "sticker_auto_decisions"):
            # Do not let an old, detached sticker receipt be reused after a reset.
            scope = self._scope(gid)
            conn.execute(
                "UPDATE sticker_auto_decisions SET receipt=NULL WHERE scope=?"
                + (" AND delivery_id IN (SELECT id FROM chat_deliveries WHERE scope=? AND sender=?)"
                   if uid is not None else ""),
                (scope, scope, uid) if uid is not None else (scope,),
            )

    def _expire(self, conn):
        now = self.clock()
        conn.execute("DELETE FROM interaction_authors WHERE bot=? AND at<=?", (self.bot, now-DAY))
        conn.execute("DELETE FROM interaction_evidence WHERE bot=? AND at<=?", (self.bot, now-90*DAY))

    def sweep(self):
        with self.db.transaction() as conn:
            self._expire(conn)

    def _authorize(self, conn, gid):
        if not self.profiles._allowed(conn, number(gid)):
            raise ProfileError("此群未获准。", 403)

    def view(self, gid, offset=0, relation_offset=0):
        gid = number(gid)
        with closing(self.db.connect()) as conn:
            conn.execute("BEGIN")
            self._authorize(conn, gid)
            flags = chat_runtime.controls(self.db, self.bot, gid)
            feedback = []
            for row in conn.execute(
                "SELECT id,actor,kind,status,authority,asset,at FROM interaction_feedback "
                "WHERE bot=? AND gid=? ORDER BY status='pending' DESC,at DESC,id DESC LIMIT ? OFFSET ?",
                (self.bot, gid, PAGE, offset),
            ):
                feedback.append({"id": row["id"], "actor": str(row["actor"]), "label": RULES[row["kind"]],
                                 "scope": "本人" if row["kind"] in PERSONAL else "本群",
                                 "authority": row["authority"], "status": row["status"], "at": row["at"],
                                 "asset": str(row["asset"]) if row["asset"] else ""})
            total = conn.execute("SELECT count(*) FROM interaction_feedback WHERE bot=? AND gid=?",
                                 (self.bot, gid)).fetchone()[0]
            habits = list(self._habits(conn, gid)) if flags["relations"] else []
            return {"group_id": str(gid), "feedback": feedback, "total": total, "page_size": PAGE,
                    "relations": habits[relation_offset:relation_offset+PAGE], "relation_total": len(habits),
                    "learning": bool(self.profiles.learning(conn, gid)),
                    "controls": {k: flags[k] for k in ("feedback", "relations")}}

    def review(self, gid, identifier, action):
        gid, identifier = number(gid), number(identifier)
        transitions = {"approve": ("pending", "active"), "reject": ("pending", "rejected"),
                       "revoke": ("active", "revoked")}
        if action not in transitions:
            raise ProfileError("不支持的操作。")
        old, new = transitions[action]
        with self.db.transaction() as conn:
            self._authorize(conn, gid)
            if action == "approve" and not self._enabled(conn, gid, "feedback"):
                raise ProfileError("请先开启本群反馈。", 409)
            if not conn.execute(
                "UPDATE interaction_feedback SET status=? WHERE id=? AND bot=? AND gid=? AND status=?",
                (new, identifier, self.bot, gid, old),
            ).rowcount:
                raise ProfileError("记录不存在或状态已变化，请刷新。", 409)

    def set_enabled(self, gid, key, enabled):
        gid = number(gid)
        if key not in ("relations", "feedback") or type(enabled) is not bool:
            raise ProfileError("开关无效。")
        with self.db.transaction() as conn:
            self._authorize(conn, gid)
            scope = self._scope(gid)
            flags = state(conn, "chat_controls", scope, {})
            flags[key] = enabled
            conn.execute("INSERT OR REPLACE INTO state VALUES('chat_controls',?,?)", (scope, packed(flags)))
            if key == "relations" and not enabled:
                conn.execute("DELETE FROM interaction_authors WHERE bot=? AND gid=?", (self.bot, gid))
