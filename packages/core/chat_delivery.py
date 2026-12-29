"""Local delivery metadata. Never queue a second send or persist unacknowledged prose."""
import hashlib
import json
import secrets
import time
from dataclasses import dataclass, field

from packages.core.message_images import _message_id


def _digest(key, body):
    return hashlib.sha256((key + body.strip()).encode()).hexdigest()


@dataclass
class Delivery:
    id: str
    total: int
    parts_total: int
    state: str = "generated"
    receipts: list[str] = field(default_factory=list)
    text: str = field(default="", repr=False)
    optional_state: str = "none"
    error: str = ""
    parts_sent: int = 0
    retried: bool = False


class DeliveryLog:
    def __init__(self, db):
        self.db = db

    def recover(self):
        # Called once by the serving process, before accepting incoming events.
        with self.db.transaction() as conn:
            conn.execute("UPDATE chat_deliveries SET state='uncertain' WHERE state='generated'")
            conn.execute("DELETE FROM chat_deliveries WHERE created_at < ?", (time.time() - 7 * 86400,))

    def seen(self, scope, req):
        incoming = _message_id(req.message_id)
        if incoming is None:
            return False
        conn = self.db.connect()
        try:
            existing = conn.execute("SELECT id FROM chat_deliveries WHERE scope=? AND sender=? AND incoming=? "
                                    "AND created_at>=?", (scope.key, req.user_id, incoming,
                                                          time.time() - 7 * 86400)).fetchone()
            if existing:
                with conn:
                    conn.execute("UPDATE chat_deliveries SET metrics=json_set(metrics,'$.qq_duplicates',"
                                 "coalesce(json_extract(metrics,'$.qq_duplicates'),0)+1) WHERE id=?", (existing[0],))
            return bool(existing)
        finally:
            conn.close()

    def last_problem(self, scope, sender):
        """Only the latest attempt for this speaker, without any text or identifiers."""
        conn = self.db.connect()
        try:
            row = conn.execute("SELECT state,receipts FROM chat_deliveries "
                               "WHERE scope=? AND sender=? AND created_at>=? ORDER BY created_at DESC LIMIT 1",
                               (scope.key, sender, time.time() - 900)).fetchone()
        finally:
            conn.close()
        if not row or row["state"] == "sent":
            return ""
        detail = "只有部分正文确认发出。" if json.loads(row["receipts"]) else (
            "发送失败。" if row["state"] == "failed" else "没有收到有效回执，不能确认是否发出。")
        return ("仅在对方问及上次是否发出时参考。与当前发言人上一次的发送记录为" + detail
                + "不要猜测对方是否看到了，不主动复述或重发。")

    def begin(self, scope, req, parts, metrics=None):
        primary = [p for p in parts if not p.optional]
        delivery = Delivery(secrets.token_hex(12), len(primary), len(parts))
        fingerprint = None
        incoming = _message_id(req.message_id)
        if scope.kind == "group" and incoming and len(primary) == 1 and primary[0].body:
            body = primary[0].message.extract_plain_text()
            if 0 < len(body.strip()) < 1000:
                fingerprint = _digest(delivery.id, body)
        with self.db.transaction() as conn:
            now = time.time()
            conn.execute("DELETE FROM chat_deliveries WHERE created_at < ?", (now - 7 * 86400,))
            conn.execute("DELETE FROM chat_deliveries WHERE id IN (SELECT id FROM chat_deliveries "
                         "ORDER BY created_at DESC LIMIT -1 OFFSET 2047)")
            inserted = conn.execute(
                "INSERT INTO chat_deliveries(id,scope,sender,incoming,created_at,state,body_total,fingerprint,metrics) "
                "VALUES(?,?,?,?,?,'generated',?,?,?) ON CONFLICT(scope,sender,incoming) DO NOTHING",
                (delivery.id, scope.key, req.user_id, incoming, now, delivery.total, fingerprint,
                 json.dumps(metrics or {}, separators=(",", ":"))))
            return delivery if inserted.rowcount else None

    def record(self, delivery):
        with self.db.transaction() as conn:
            reason = {
                "OfflineBeforeSend": "offline", "AccessRevoked": "revoked",
                "TimeoutError": "timeout", "SendUncertain": "no_receipt",
                "CancelledError": "cancelled", "SendRejected": "rejected", "ActionFailed": "adapter",
                "EmptyReply": "empty", "": "",
            }.get(delivery.error, "unknown")
            conn.execute("UPDATE chat_deliveries SET state=?,receipts=?,optional_state=?,body_total=?,"
                         "metrics=json_set(coalesce(metrics,'{}'),'$.qq_retry',?,'$.qq_reason',?),"
                         "fingerprint=CASE WHEN ? IN ('uncertain','generated') THEN fingerprint END WHERE id=?",
                         (delivery.state, json.dumps(delivery.receipts), delivery.optional_state, delivery.total,
                          int(delivery.retried), reason, delivery.state, delivery.id))

    @staticmethod
    def reconcile(db, scope, messages):
        """A verified QQ reply edge can recover a single missing group receipt.

        Recovered bodies remain normal QQ history. We never synthesize a stored
        prompt, private context, or an image from a partial or ambiguous echo.
        """
        parents = {m["message_id"]: m for m in messages if m["role"] == "user"}
        replies = [m for m in messages if m["role"] == "assistant" and m["speaker_id"] == scope.bot_id
                   and m.get("reply_to_message_id") in parents]
        if not replies:
            return
        conn = db.connect()
        try:
            pending = conn.execute("SELECT id,sender,incoming,fingerprint,created_at FROM chat_deliveries "
                                   "WHERE scope=? AND state='uncertain' AND body_total=1 AND fingerprint IS NOT NULL",
                                   (scope.key,)).fetchall()
        finally:
            conn.close()
        confirmed = []
        for row in pending:
            parent = parents.get(row["incoming"])
            if not parent or parent["speaker_id"] != row["sender"]:
                continue
            matches = [m for m in replies if m["reply_to_message_id"] == row["incoming"]
                       and parent["time"] <= m["time"] and -5 <= m["time"] - row["created_at"] <= 180
                       and _digest(row["id"], m["text"]) == row["fingerprint"]]
            if len(matches) == 1:
                confirmed.append((json.dumps([matches[0]["message_id"]]), row["id"]))
        if confirmed:
            with db.transaction() as conn:
                conn.executemany("UPDATE chat_deliveries SET state='sent',receipts=?,fingerprint=NULL,verified=1 "
                                 "WHERE id=? AND state='uncertain'", confirmed)
