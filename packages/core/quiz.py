"""Transactional group quiz store shared by QQ and the owner console."""
from contextlib import closing
from datetime import datetime
import hashlib
import json
import re
import secrets
import time

from .personal_delivery import state
from .quiz_rules import BJ, QuizError, checked_answer, integer, normalize, outcome, text
from .reply_blacklist import GroupReplyBlacklist

SCHEMA = """
CREATE TABLE IF NOT EXISTS quiz_rounds (
 bot INTEGER NOT NULL, gid INTEGER NOT NULL, id INTEGER NOT NULL, rules TEXT NOT NULL,
 status TEXT NOT NULL CHECK (status IN ('draft','open','closed','settled','cancelled')),
 version INTEGER NOT NULL DEFAULT 1, deadline INTEGER NOT NULL, answer TEXT NOT NULL DEFAULT '',
 created REAL NOT NULL, changed REAL NOT NULL, notice_digest TEXT,
 opened_version INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(bot,gid,id)
);
CREATE INDEX IF NOT EXISTS quiz_due ON quiz_rounds(bot,status,deadline);
CREATE TABLE IF NOT EXISTS quiz_accounts (
 bot INTEGER NOT NULL, gid INTEGER NOT NULL, uid INTEGER NOT NULL, name TEXT NOT NULL,
 balance INTEGER NOT NULL DEFAULT 0 CHECK(balance>=0), locked INTEGER NOT NULL DEFAULT 0 CHECK(locked>=0),
 plays INTEGER NOT NULL DEFAULT 0, wins INTEGER NOT NULL DEFAULT 0, profit INTEGER NOT NULL DEFAULT 0,
 best INTEGER NOT NULL DEFAULT 0, relief_day TEXT NOT NULL DEFAULT '', PRIMARY KEY(bot,gid,uid)
);
CREATE TABLE IF NOT EXISTS quiz_entries (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, bot INTEGER NOT NULL, gid INTEGER NOT NULL,
 qid INTEGER NOT NULL, uid INTEGER NOT NULL, answer TEXT NOT NULL, amount INTEGER NOT NULL CHECK(amount>0),
 payout INTEGER NOT NULL DEFAULT 0 CHECK(payout>=0), UNIQUE(bot,gid,qid,uid),
 FOREIGN KEY(bot,gid,qid) REFERENCES quiz_rounds(bot,gid,id),
 FOREIGN KEY(bot,gid,uid) REFERENCES quiz_accounts(bot,gid,uid)
);
CREATE INDEX IF NOT EXISTS quiz_history ON quiz_entries(bot,gid,uid,seq);
CREATE TABLE IF NOT EXISTS quiz_ledger (
 id INTEGER PRIMARY KEY, bot INTEGER NOT NULL,gid INTEGER NOT NULL,uid INTEGER NOT NULL,
 qid INTEGER NOT NULL,at REAL NOT NULL,delta INTEGER NOT NULL,reason TEXT NOT NULL,balance INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS quiz_user_ledger ON quiz_ledger(bot,gid,uid,id);
CREATE TABLE IF NOT EXISTS quiz_operations (
 bot INTEGER NOT NULL,gid INTEGER NOT NULL,uid INTEGER NOT NULL,op TEXT NOT NULL,
 fingerprint TEXT NOT NULL, action TEXT NOT NULL, qid INTEGER NOT NULL, at REAL NOT NULL,
 result TEXT NOT NULL,PRIMARY KEY(bot,gid,uid,op)
);
CREATE TABLE IF NOT EXISTS quiz_previews (
 token TEXT PRIMARY KEY, bot INTEGER NOT NULL,gid INTEGER NOT NULL,owner INTEGER NOT NULL,
 action TEXT NOT NULL, qid INTEGER NOT NULL,version INTEGER NOT NULL,answer TEXT NOT NULL,expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS quiz_quotes (
 bot INTEGER NOT NULL,gid INTEGER NOT NULL,mid TEXT NOT NULL,qid INTEGER NOT NULL,PRIMARY KEY(bot,gid,mid)
);
"""


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _allowed(c, settings, gid):
    return gid in state(c, "access", "groups", settings.group_ids)


def _enabled(c):
    return state(c, "features", "quiz", True) is True


def delivery_allowed(settings, db, row):
    parts = row["dedupe_key"].split(":")
    if (len(parts) != 5 or parts[:3] != ["quiz", str(settings.bot_qq), str(row["target_id"])]
            or row["target_kind"] != "group" or not re.fullmatch(r"[1-9][0-9]{0,17}", parts[3])):
        return False
    with closing(db.connect()) as c:
        if not _allowed(c, settings, row["target_id"]) or not _enabled(c):
            return False
        q = c.execute("SELECT status,deadline,notice_digest FROM quiz_rounds WHERE bot=? AND gid=? AND id=?",
                      (settings.bot_qq, row["target_id"], parts[3])).fetchone()
        expected_format = "image" if parts[4] in {"open", "settled"} else "text"
        return bool(q and q["notice_digest"] == hashlib.sha256(row["body"].encode()).hexdigest()
                    and row["message_format"] == expected_format and q["status"] == parts[4] and parts[4] in {"open", "closed", "settled", "cancelled"}
                    and (parts[4] != "open" or not q["deadline"] or time.time() < q["deadline"]))


def acknowledge(conn, row, message_id):
    _, bot, gid, qid, event = row["dedupe_key"].split(":")
    if event == "open" and re.fullmatch(r"-?[1-9][0-9]*", str(message_id)):
        conn.execute("INSERT INTO quiz_quotes VALUES(?,?,?,?) ON CONFLICT(bot,gid,mid) DO UPDATE SET "
                     "qid=CASE WHEN qid=excluded.qid THEN qid ELSE 0 END", (bot, gid, str(message_id), qid))


def _get(c, key):
    row = c.execute("SELECT * FROM quiz_rounds WHERE bot=? AND gid=? AND id=?", key).fetchone()
    if not row:
        raise QuizError("找不到本群这道竞猜。", 404)
    return row


def _entries(c, key):
    return c.execute("SELECT e.*,a.name FROM quiz_entries e JOIN quiz_accounts a USING(bot,gid,uid) "
                     "WHERE e.bot=? AND e.gid=? AND e.qid=? ORDER BY seq", key).fetchall()


def _account(c, key):
    return c.execute("SELECT * FROM quiz_accounts WHERE bot=? AND gid=? AND uid=?", key).fetchone()


def _post(c, key, qid, now, reason, delta, locked=0):
    if not c.execute("UPDATE quiz_accounts SET balance=balance+?,locked=locked+? WHERE bot=? AND gid=? "
                     "AND uid=? AND balance>=? AND locked>=?", (delta, locked, *key, -delta, -locked)).rowcount:
        raise QuizError("可用竞猜币不足。", 409)
    balance = _account(c, key)["balance"]
    c.execute("INSERT INTO quiz_ledger(bot,gid,uid,qid,at,delta,reason,balance) VALUES(?,?,?,?,?,?,?,?)",
              (*key, qid, now, delta, reason, balance))
    return balance


def _prior(c, user, op, args):
    if not isinstance(op, str) or not op.strip() or len(op) > 100:
        raise QuizError("缺少有效的消息或操作编号。")
    fingerprint = hashlib.sha256(_json(args).encode()).hexdigest()
    saved = c.execute("SELECT * FROM quiz_operations WHERE bot=? AND gid=? AND uid=? AND op=?", (*user, op)).fetchone()
    if saved and saved["fingerprint"] != fingerprint:
        raise QuizError("操作编号已用于其他请求，请查看原记录。", 409)
    return fingerprint, json.loads(saved["result"]) if saved else None


def _record(c, user, op, fp, action, qid, now, result):
    c.execute("INSERT INTO quiz_operations VALUES(?,?,?,?,?,?,?,?,?)",
              (*user, op, fp, action, qid, now, _json(result)))
    return result


def _round_view(c, q, uid=None, *, detail=False, admin=False):
    rules = json.loads(q["rules"])
    key = (q["bot"], q["gid"], q["id"])
    items = _entries(c, key)
    pool = sum(x["amount"] for x in items)
    result = dict(rules, id=q["id"], version=q["version"], status=q["status"], answer=q["answer"],
                  count=len(items), pool=pool, distribution=[], winners=0, nearest="", top=[], mine=None)
    for i, label in enumerate(rules["options"]):
        letter = chr(65+i)
        bets = [e for e in items if e["answer"] == letter]
        stake = sum(e["amount"] for e in bets)
        result["distribution"].append(dict(answer=letter, label=label, amount=stake, count=len(bets),
                                           multiplier=f"{pool/stake:.2f}" if stake else "—"))
    prefix = "quiz:%s:%s:%s:" % key
    result["notices"] = [{"event": r[0][len(prefix):], "status": r[1]} for r in c.execute(
        "SELECT dedupe_key,status FROM outbox WHERE dedupe_key>=? AND dedupe_key<? ORDER BY id", (prefix, prefix+"~"))]
    if q["status"] == "settled":
        payouts = outcome(rules, q["answer"], items)
        result.update(winners=payouts["winners"], nearest=payouts["nearest"])
        rows = payouts["entries"]
        result["top"] = [{k: v for k, v in e.items() if k != "uid"} for e in sorted(
            (r for r in rows if r["winner"]), key=lambda r: -r["net"])[:3]]
    else:
        rows = [dict(uid=str(r["uid"]), name=r["name"], answer=r["answer"], amount=r["amount"],
                     payout=r["payout"], distance="", net=0) for r in items]
    for entry in rows:
        if str(uid) == entry["uid"]:
            result["mine"] = entry
    if detail and admin:
        result["entries"] = rows
    return result


class QuizStore:
    def __init__(self, settings, db, *, clock=time.time):
        self.settings, self.db, self.clock = settings, db, clock
        self.bot = settings.bot_qq
        GroupReplyBlacklist(db, self.bot)
        db.execute_script(SCHEMA)

    def _check(self, c, gid, uid, *, owner=False):
        if not self.bot or not _allowed(c, self.settings, gid):
            raise QuizError("该群尚未授权。", 403)
        if not _enabled(c):
            raise QuizError("竞猜功能已关闭。", 403)
        if owner:
            if not uid or uid != self.settings.owner_qq:
                raise QuizError("只有机器人的主人可以管理竞猜。", 403)
        elif uid == self.bot or (state(c, "features", "blacklist", True) and c.execute(
                "SELECT 1 FROM group_reply_blacklist WHERE bot_id=? AND group_id IN (0,?) AND user_id=?",
                (self.bot, gid, uid)).fetchone()):
            raise QuizError("当前不能参与本群竞猜。", 403)

    def saved_draft(self, gid, uid, message_id):
        with closing(self.db.connect()) as c:
            return c.execute(
                "SELECT 1 FROM quiz_operations WHERE bot=? AND gid=? AND uid=? AND op=? AND action='save'",
                (self.bot, gid, uid, f"qq:group:{gid}:{uid}:{message_id}"),
            ).fetchone() is not None

    def quoted(self, gid, message_id):
        with closing(self.db.connect()) as c:
            if not _allowed(c, self.settings, gid):
                return None
            row = c.execute("SELECT qid FROM quiz_quotes WHERE bot=? AND gid=? AND mid=? AND qid>0",
                            (self.bot, gid, str(message_id))).fetchone()
            return row[0] if row else None

    def play(self, gid, uid, name, action, qid, answer, amount, op_id):
        gid, uid = integer(gid), integer(uid)
        user = self.bot, gid, uid
        with self.db.transaction() as c:
            self._check(c, gid, uid)
            fp, saved = _prior(c, user, op_id, [action, qid, answer, amount])
            if saved is not None:
                return saved
            now = self.clock()
            acc = _account(c, user)
            if action == "relief":
                day = datetime.fromtimestamp(now, BJ).date().isoformat()
                if not acc or acc["balance"] + acc["locked"] >= 100:
                    raise QuizError("可用余额与未结算投入合计不足 100 币时才可领取救济。")
                if acc["relief_day"] == day:
                    raise QuizError("今天已领过救济，请明天再来。")
                c.execute("UPDATE quiz_accounts SET relief_day=? WHERE bot=? AND gid=? AND uid=?", (day, *user))
                extra = 100 - acc["balance"] - acc["locked"]
                balance = _post(c, user, 0, now, "每日救济", extra)
                return _record(c, user, op_id, fp, action, 0, now, f"已补 {extra} 竞猜币，可用余额 {balance} 币。")
            qid = integer(qid, "题号")
            key = (self.bot, gid, qid)
            q = _get(c, key)
            if q["status"] != "open" or (q["deadline"] and now >= q["deadline"]):
                raise QuizError("本题未开盘或已封盘，不能再参与或修改。", 409)
            rules = json.loads(q["rules"])
            old = c.execute("SELECT * FROM quiz_entries WHERE bot=? AND gid=? AND qid=? AND uid=?", (*key, uid)).fetchone()
            if action not in {"bet", "add", "change", "withdraw"}:
                raise QuizError("未知竞猜操作。")
            if old and action == "bet":
                raise QuizError(f"已参与本题，可用 #竞猜 修改 {qid} 或 #竞猜 追加 {qid} 调整。", 409)
            if not old and action != "bet":
                raise QuizError("尚未参与本题。")
            prior = old["amount"] if old else 0
            if action == "withdraw":
                value, stake = old["answer"], 0
            elif action == "add":
                if rules["kind"] != "choice":
                    raise QuizError("本题统一入场费，不能追加。")
                value, stake = old["answer"], prior + integer(amount, "追加金额")
            else:
                value = checked_answer(rules, answer)
                if rules["kind"] == "choice":
                    stake = prior if old and amount in (None, "") else integer(amount, "投入金额")
                else:
                    if amount not in (None, "") and integer(amount, "投入金额") != rules["fee"]:
                        raise QuizError(f"本题统一投入 {rules['fee']} 竞猜币。")
                    stake = rules["fee"]
            if stake == prior and old and old["answer"] == value:
                raise QuizError("答案和金额没有变化。")
            if stake > prior + (acc["balance"] if acc else 1000):
                raise QuizError("可用竞猜币不足。", 409)
            try:
                display = text(name, 40, "昵称")
                if display == str(uid):
                    display = "群友"
            except QuizError:
                display = "群友"
            if not acc:
                c.execute("INSERT INTO quiz_accounts(bot,gid,uid,name) VALUES(?,?,?,?)", (*user, display))
                _post(c, user, 0, now, "初始发币", 1000)
            elif acc["name"] != display:
                c.execute("UPDATE quiz_accounts SET name=? WHERE bot=? AND gid=? AND uid=?", (display, *user))
            verb = {"bet": "参与", "add": "追加", "change": "修改", "withdraw": "撤回"}[action]
            balance = _post(c, user, qid, now, verb+" · "+value, prior-stake, stake-prior)
            if old:
                c.execute("DELETE FROM quiz_entries WHERE seq=?", (old["seq"],))
            if stake:
                c.execute("INSERT INTO quiz_entries(bot,gid,qid,uid,answer,amount) VALUES(?,?,?,?,?,?)",
                          (*key, uid, value, stake))
            c.execute("UPDATE quiz_rounds SET version=version+1 WHERE bot=? AND gid=? AND id=?", key)
            summary = f"{value}，共投入 {stake} 币" if stake else f"已退回 {prior} 币"
            result = f"第 {qid} 题已{verb} · {summary}，可用 {balance} 币。"
            return _record(c, user, op_id, fp, action, qid, now, result)

    def manage(self, gid, uid, action, payload, op_id):
        gid, uid = integer(gid), integer(uid)
        user = self.bot, gid, uid
        if not isinstance(payload, dict) or action not in ("save", "close", "confirm", "open", "cancel", "settle"):
            raise QuizError("无效的竞猜操作。")
        with self.db.transaction() as c:
            self._check(c, gid, uid, owner=True)
            fp, saved = _prior(c, user, op_id, [action, payload])
            if saved is not None:
                return saved
            now = self.clock()
            c.execute("DELETE FROM quiz_previews WHERE expires<=?", (now,))
            preview = None
            token = ""
            confirm = action == "confirm"
            if confirm:
                if set(payload) != {"token"} or not isinstance(payload["token"], str):
                    raise QuizError("请先预览再确认。")
                row = c.execute("SELECT * FROM quiz_previews WHERE token=? AND bot=? AND gid=? AND owner=?",
                                (payload["token"], *user)).fetchone()
                if not row:
                    raise QuizError("预览已失效，请重新核对本群题目。", 409)
                action = row["action"]
                payload = {"id": row["qid"], "version": row["version"]}
                if action == "settle":
                    payload["answer"] = row["answer"]
            if action == "save" and "id" not in payload:
                if "version" in payload:
                    raise QuizError("缺少要编辑的题号。")
                qid = c.execute("SELECT coalesce(max(id),0)+1 FROM quiz_rounds WHERE bot=? AND gid=?",
                                (self.bot, gid)).fetchone()[0]
                key = self.bot, gid, qid
                rules = normalize(payload, now)
                c.execute("INSERT INTO quiz_rounds(bot,gid,id,rules,status,deadline,created,changed) "
                          "VALUES(?,?,?,?,'draft',?,?,?)", (*key, _json(rules), rules["deadline"], now, now))
                msg = "已保存草稿，尚未开盘。"
            else:
                qid = integer(payload.get("id"), "题号")
                key = self.bot, gid, qid
                q = _get(c, key)
                version = integer(payload.get("version"), "题目版本")
                # Once opened, only wagers can change this version before closing.
                # A busy round must remain closable while its owner is viewing it.
                live_close = (action == "close" and q["status"] == "open"
                              and q["opened_version"] <= version <= q["version"])
                if q["version"] != version and not live_close:
                    raise QuizError("题目或参与记录有变化，请刷新后重新核对。", 409)
                if action != "save" and set(payload) != ({"id", "version", "answer"} if action == "settle"
                                                       else {"id", "version"}):
                    raise QuizError("请检查本次操作参数。")
                valid = {"save": ("draft",), "open": ("draft",), "close": ("open",),
                         "settle": ("closed",), "cancel": ("draft", "open", "closed")}
                if q["status"] not in valid[action]:
                    raise QuizError("本题状态不允许此操作，结算前须先封盘。", 409)
                if action == "save":
                    rules = normalize(payload, now)
                    c.execute("UPDATE quiz_rounds SET rules=?,deadline=?,changed=?,version=version+1 "
                              "WHERE bot=? AND gid=? AND id=?", (_json(rules), rules["deadline"], now, *key))
                    msg = "已更新草稿，尚未开盘。"
                elif action == "close":
                    self._transition(c, key, now, "closed")
                    msg = "已封盘，等待公布答案。"
                else:
                    if action == "open" and q["deadline"] and now >= q["deadline"]:
                        raise QuizError("封盘时间已过，请先修改草稿。", 409)
                    answer = ""
                    if action == "settle":
                        preview = outcome(json.loads(q["rules"]), payload["answer"], _entries(c, key))
                        answer = preview["answer"]
                    if not confirm:
                        # Changing a proposed result invalidates the previous confirmation code.
                        c.execute("DELETE FROM quiz_previews WHERE bot=? AND gid=? AND qid=?", key)
                        token = secrets.token_hex(6)
                        c.execute("INSERT INTO quiz_previews VALUES(?,?,?,?,?,?,?,?,?)",
                                  (token, *user, action, qid, version, answer, now+300))
                        msg = {"open": "请确认开盘并向本群发送公告。", "settle": "请核对答案与奖励，确认后不可更改。",
                               "cancel": "请确认取消，本题全部投入将原路退回。"}[action]
                    else:
                        target = {"open": "open", "cancel": "cancelled", "settle": "settled"}[action]
                        self._transition(c, key, now, target, preview=preview, announce=target == "open" or q["status"] != "draft")
                        msg = {"open": "已开盘，公告已排队。", "settle": "已结算，奖励已入账。",
                               "cancel": "已取消，参与者的投入已全部退回。"}[action]
                        preview = None
            detail = _round_view(c, _get(c, key))
            result = dict(message=f"第 {qid} 题 · {msg}", round=detail, token=token, preview=preview)
            return _record(c, user, op_id, fp, ("preview_" if token else "")+action, qid, now, result)

    def _transition(self, c, key, now, target, *, preview=None, announce=True):
        bot, gid, qid = key
        if target == "settled":
            for item in preview["entries"]:
                uid = int(item["uid"])
                user = bot, gid, uid
                payout = item["payout"]
                _post(c, user, qid, now, "结算" if preview["winners"] else "无人猜中退款", payout, -item["amount"])
                c.execute("UPDATE quiz_entries SET payout=? WHERE bot=? AND gid=? AND qid=? AND uid=?",
                          (payout, *key, uid))
                c.execute("UPDATE quiz_accounts SET plays=plays+1,wins=wins+?,profit=profit+?,best=max(best,?) "
                          "WHERE bot=? AND gid=? AND uid=?", (int(item["winner"]), item["net"], item["net"], *user))
        if target == "cancelled":
            for entry in _entries(c, key):
                _post(c, (bot, gid, entry["uid"]), qid, now, "取消退款", entry["amount"], -entry["amount"])
            c.execute("UPDATE quiz_entries SET payout=amount WHERE bot=? AND gid=? AND qid=?", key)
        if target == "open":
            c.execute("UPDATE quiz_rounds SET opened_version=version+1 WHERE bot=? AND gid=? AND id=?", key)
        c.execute("UPDATE quiz_rounds SET status=?,version=version+1,answer=?,changed=? "
                  "WHERE bot=? AND gid=? AND id=?", (target, preview["answer"] if preview else "", now, *key))
        c.execute("DELETE FROM quiz_previews WHERE bot=? AND gid=? AND qid=?", key)
        prefix = f"quiz:{bot}:{gid}:{qid}:"
        c.execute("UPDATE outbox SET status='cancelled' WHERE dedupe_key>=? AND dedupe_key<? AND status='pending'",
                  (prefix, prefix+"~"))
        if announce and _enabled(c) and _allowed(c, self.settings, gid):
            info = _round_view(c, _get(c, key))
            expires = (info["deadline"] or None) if target == "open" else now+86400
            body = _json(dict(event=target, round=info))
            c.execute("UPDATE quiz_rounds SET notice_digest=? WHERE bot=? AND gid=? AND id=?",
                      (hashlib.sha256(body.encode()).hexdigest(), *key))
            self.db.enqueue(prefix+target, "group", gid, body, expires, c,
                            message_format="image" if target in {"open", "settled"} else "text")

    def tick(self):
        query = "SELECT gid,id FROM quiz_rounds WHERE bot=? AND status='open' AND deadline>0 AND deadline<=?"
        with closing(self.db.connect()) as c:
            if not c.execute(query+" LIMIT 1", (self.bot, self.clock())).fetchone():
                return
        with self.db.transaction() as c:
            now = self.clock()
            for row in c.execute(query, (self.bot, now)).fetchall():
                self._transition(c, (self.bot, row["gid"], row["id"]), now, "closed")

    def revoke(self, c, group):
        now = self.clock()
        for row in c.execute("SELECT id FROM quiz_rounds WHERE bot=? AND gid=? AND status IN ('draft','open','closed')",
                             (self.bot, group)).fetchall():
            self._transition(c, (self.bot, group, row[0]), now, "cancelled", announce=False)
        c.execute("DELETE FROM quiz_quotes WHERE bot=? AND gid=?", (self.bot, group))
        c.execute("UPDATE outbox SET status='cancelled' WHERE dedupe_key LIKE ? AND status='pending'",
                  (f"quiz:{self.bot}:{group}:%",))

    def view(self, gid, *, uid=None, qid=None, board="wealth", query="", offset=0, members_offset=0, admin=False):
        gid = integer(gid)
        if uid is not None:
            uid = integer(uid)
        if board not in ("wealth", "profit", "rate", "plays"):
            raise QuizError("排行榜类型无效。")
        offset = integer(offset, low=0)
        members_offset = integer(members_offset, low=0)
        group = self.bot, gid
        with closing(self.db.connect()) as c:
            c.execute("BEGIN")
            if not _allowed(c, self.settings, gid):
                raise QuizError("请先授权该群。", 403)
            status = "'open','closed','draft'" if admin else "'open','closed'"
            active = c.execute(f"SELECT * FROM quiz_rounds WHERE bot=? AND gid=? AND status IN ({status}) "
                               "ORDER BY id DESC", group).fetchall()
            ended = " FROM quiz_rounds WHERE bot=? AND gid=? AND status IN ('settled','cancelled')"
            # A discarded draft never had a public announcement, even on group revocation.
            if not admin:
                ended += " AND opened_version>0"
            total = c.execute("SELECT count(*)"+ended, group).fetchone()[0]
            archived = c.execute("SELECT *"+ended+" ORDER BY changed DESC,id DESC LIMIT 20 OFFSET ?", (*group, offset))
            rounds = [_round_view(c, r, uid) for r in [*active, *archived]]
            detail = None
            if qid is not None:
                q = _get(c, (*group, integer(qid)))
                if not admin and not q["opened_version"]:
                    raise QuizError("该题尚未开盘。", 404)
                detail = _round_view(c, q, uid, detail=True, admin=admin)
            accounts = []
            for r in c.execute("SELECT * FROM quiz_accounts WHERE bot=? AND gid=? ORDER BY uid", group):
                accounts.append(dict(uid=str(r["uid"]), name=r["name"], balance=r["balance"], locked=r["locked"],
                                     wealth=r["balance"]+r["locked"], wins=r["wins"], plays=r["plays"],
                                     best=r["best"], profit=r["profit"],
                                     rate=round(100*r["wins"]/r["plays"], 2) if r["plays"] else 0))
            leaderboard = sorted((a for a in accounts if board != "rate" or a["plays"] >= 10),
                                 key=lambda a: -a[board])
            for rank, item in enumerate(leaderboard, 1):
                item["rank"] = rank
            account = next((a for a in accounts if a["uid"] == str(uid)), None)
            matches = [a for a in accounts if query.casefold() in (a["name"]+" "+a["uid"]).casefold()] if admin else []
            stats = dict(open=sum(q["status"] == "open" for q in rounds),
                         closed=sum(q["status"] == "closed" for q in rounds),
                         pool=sum(a["locked"] for a in accounts), circulation=sum(a["wealth"] for a in accounts),
                         members=len(accounts))
            ledger, history = [], []
            if account:
                ledger = [dict(r) for r in c.execute(
                    "SELECT at,delta,reason,qid,balance FROM quiz_ledger WHERE bot=? AND gid=? AND uid=? "
                    "ORDER BY id DESC LIMIT 30", (*group, uid))]
                history = [dict(r) for r in c.execute(
                    "SELECT e.qid,json_extract(q.rules,'$.title') AS title,e.answer,e.amount,q.status,e.payout,"
                    "CASE WHEN q.status='settled' THEN e.payout-e.amount ELSE 0 END AS net "
                    "FROM quiz_entries e JOIN quiz_rounds q ON q.bot=e.bot AND q.gid=e.gid AND q.id=e.qid "
                    "WHERE e.bot=? AND e.gid=? AND e.uid=? ORDER BY e.seq DESC LIMIT 30", (*group, uid))]
            return dict(enabled=_enabled(c), rounds=rounds, total=total, detail=detail, stats=stats,
                        board=leaderboard[:10], rank=account.get("rank") if account else None, account=account,
                        members=matches[members_offset:members_offset+20], members_total=len(matches),
                        ledger=ledger, history=history)
