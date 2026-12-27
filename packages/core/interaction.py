"""Group-local interaction evidence and reversible, receipt-bound feedback.

No table stores message text. Only labels from the fixed vocabulary below
can reach a prompt. Observations never create or edit profile facts.
"""
from __future__ import annotations

import re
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

# Mention of a subject, never an assertion of ownership, identity or affinity.
HABITS = {
    "address": ("称呼“大佬”", r"^大佬(?:[，,！!？?\s]|$|求|能|请|帮)"),
    "casual": ("称呼“老哥”", r"^老哥(?:[，,！!？?\s]|$|求|能|请|帮)"),
    "mentor": ("称呼“老师”", r"^老师(?:[，,！!？?\s]|$|求|能|请|帮)"),
    "serious": ("认真回答的请求", r"认真说|严肃点|别开玩笑|先别玩梗|不要玩梗"),
    "irony": ("反串玩笑", r"我(?:在|这是)反串|反串一下|反串的[，,。.！! ]*$"),
    "banter": ("互相打趣", r"又在互损|互损一下|咱们互损|我在损你"),
    "meme": ("接梗", r"接梗|这个梗|这梗|又玩梗|老梗|玩梗"),
    "tease": ("轻松调侃", r"开个玩笑|逗你玩|调侃一下"),
    "laugh": ("笑声回应", r"哈哈哈|笑死我了"),
    "brief": ("简短回复的请求", r"说短点|简短点|长话短说|直接说结论|我喜欢简短"),
    "detailed": ("详细解释的请求", r"请详细|展开讲讲|说详细点|多讲一点|具体说说"),
    "tone": ("轻松语气的请求", r"轻松点说|随意点说|不用这么正式|别这么严肃|语气随和点"),
    "spoiler": ("避免剧透的请求", r"别剧透|不要剧透|我怕剧透"),
    "hardware": ("电脑硬件", r"显卡|主板|装机|散热器|处理器|内存条"),
    "games": ("游戏", r"游戏|排位|开黑|上分|打副本"),
    "code": ("编程", r"编程|写代码|调试|编译|开源项目"),
    "food": ("美食", r"美食|菜谱|做菜|火锅|烧烤"),
    "music": ("音乐", r"音乐|歌单|演唱会|新专辑"),
    "sport": ("体育", r"篮球|足球|羽毛球|乒乓球"),
}
RULES = {
    "restrained": ("收紧本群自动接话", r"(?:这句(?:话)?|这条(?:消息)?)?(?:没必要|不用|不该)(?:你)?(?:接话|接|回|回复)"),
    "meme": ("轻松闲聊时可适度接梗", r"这(?:个)?梗(?:你)?接得(?:不错|好|挺好|真好)"),
    "not_sticker": ("本群自动配图排除此图", r"这(?:张)?图(?:片)?不是表情包"),
    "gpu": ("不再沿用本人过去的显卡信息", r"(?:你记错了[，,。]?)?我(?:已经)?换(?:了)?显卡了?"),
    "no_name": ("回复本人时不用昵称或外号", r"(?:以后)?(?:别|不要)(?:再)?(?:这样|这么)(?:叫|称呼)我了?"),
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


def _feedback_kind(text):
    if not text or len(text) > 80:
        return None
    clean = "".join(text.split()).rstrip("，,。.!！~～")
    return next((key for key, (_, pattern) in RULES.items() if re.fullmatch(pattern, clean)), None)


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
                or _feedback_kind(text)):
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
            kind = next((k for k, (_, pattern) in HABITS.items() if re.search(pattern, text)), None)
            if kind:
                day = datetime.fromtimestamp(at, self.zone).date().isoformat()
                conn.execute("INSERT OR IGNORE INTO interaction_evidence VALUES(?,?,?,?,?,?,?,?)",
                             (self.bot, gid, mid, *sorted((uid, peer)), kind, at, day))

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
                yield {"first": str(a), "second": str(b), "label": HABITS[kind][0], "n": row["n"],
                       "days": row["days"], "last_at": row["last_at"], "weight": .5**int(age//(30*DAY))}

    def _receipt(self, conn, gid, receipt, kind, at):
        # Match whole canonical QQ message IDs. Never trust quoted content or a claimed author.
        scope = self._scope(gid)
        since = self.clock()-7*DAY
        if kind == "not_sticker":
            if not _exists(conn, "sticker_auto_decisions"):
                return None
            matches = conn.execute(
                "SELECT s.asset_id,d.sender,s.at FROM sticker_auto_decisions s JOIN chat_deliveries d "
                "ON d.id=s.delivery_id AND d.scope=s.scope AND d.state='sent' WHERE s.scope=? AND s.status='sent' "
                "AND s.receipt=? AND s.at>=? AND s.at<=? AND s.asset_id>0 LIMIT 2",
                (scope, receipt, since, at+1),
            ).fetchall()
        else:
            matches = conn.execute(
                "SELECT 0,d.sender,d.created_at FROM chat_deliveries d WHERE d.scope=? AND d.state='sent' "
                "AND d.created_at>=? AND d.created_at<=? AND EXISTS (SELECT 1 FROM json_each("
                "CASE WHEN json_valid(d.receipts) THEN CASE WHEN json_type(d.receipts)='array' "
                "THEN d.receipts END END) "
                "WHERE type IN ('integer','text') AND CAST(value AS TEXT)=?) LIMIT 2",
                (scope, since, at+1, receipt),
            ).fetchall()
        return matches[0] if len(matches) == 1 else None

    def feedback(self, req):
        kind = _feedback_kind(req.text)
        receipt = _message_id(req.reply_message_id)
        if not kind or not receipt:
            return None
        at = self._incoming(req)
        if at is None:
            return None
        gid, uid, mid = req.target_id, req.user_id, _message_id(req.message_id)
        with self.db.transaction() as conn:
            if (not self._enabled(conn, gid, "feedback") or not self._fresh(conn, gid, uid, at)
                    or self.profiles._base(conn, gid, uid)["kind"] == "bot"):
                return None
            if _exists(conn, "group_reply_blacklist") and conn.execute(
                "SELECT 1 FROM group_reply_blacklist WHERE bot_id=? AND group_id IN (0,?) AND user_id=?",
                (self.bot, gid, uid),
            ).fetchone():
                return None
            source = self._receipt(conn, gid, receipt, kind, at)
            if not source:
                return None
            asset, recipient, sent = source
            if not self._fresh(conn, gid, uid, sent) or not self._fresh(conn, gid, recipient or 0, sent):
                return None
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
                feedback.append({"id": row["id"], "actor": str(row["actor"]), "label": RULES[row["kind"]][0],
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
