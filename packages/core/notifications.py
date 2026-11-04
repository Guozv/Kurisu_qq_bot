import time
import json

from packages.core.napcat import SendRejected, SendUncertain


class Dispatcher:
    def __init__(self, settings, db, client):
        self.settings, self.db, self.client = settings, db, client
        with db.transaction() as conn:
            conn.execute("UPDATE outbox SET status='uncertain',last_error='interrupted_send' WHERE status='sending'")

    async def tick(self):
        now = time.time()
        with self.db.transaction() as conn:
            conn.execute("UPDATE outbox SET status='expired' WHERE status='pending' AND expires_at<=?", (now,))
        if not await self.client.ready():
            return "waiting_for_qq_login"
        now = time.time()
        with self.db.transaction() as conn:
            conn.execute("UPDATE outbox SET status='expired' WHERE status='pending' AND expires_at<=?", (now,))
            row = conn.execute("SELECT * FROM outbox WHERE status='pending' AND next_attempt<=? ORDER BY id LIMIT 1", (now,)).fetchone()
            if not row:
                return "ok"
            feature = row["dedupe_key"].split(":", 1)[0]
            allowed = self.db.get_state("access", "groups", self.settings.group_ids)
            permitted = ((row["target_kind"] == "private" and row["target_id"] == self.settings.owner_qq)
                         or (row["target_kind"] == "group" and row["target_id"] in allowed and feature == "steam"))
            enabled = self.db.get_state("features", feature, getattr(self.settings, feature + "_enabled", True))
            if not permitted or not enabled:
                conn.execute("UPDATE outbox SET status='cancelled' WHERE id=?", (row["id"],))
                return "ok"
            conn.execute("UPDATE outbox SET status='sending',attempts=attempts+1 WHERE id=?", (row["id"],))
        # A task may have been completed or edited while readiness/claiming ran.
        with self.db.transaction() as conn:
            current = conn.execute("SELECT status,expires_at FROM outbox WHERE id=?", (row["id"],)).fetchone()
            if current["status"] != "sending":
                return "ok"
            if current["expires_at"] is not None and current["expires_at"] <= time.time():
                conn.execute("UPDATE outbox SET status='expired' WHERE id=?", (row["id"],))
                return "ok"
        try:
            if row["message_format"] == "forward":
                if row["target_kind"] != "group" or feature != "steam":
                    raise ValueError("Forward payload requires an authorized Steam group")
                payload = json.loads(row["body"])
                await self.client.send_group_forward(row["target_id"], payload["title"], payload["nodes"])
            elif feature == "steam" and row["target_kind"] == "group":
                await self.client.send_group_forward(row["target_id"], "Steam 国区播报", [row["body"]])
            else:
                await self.client.send(row["target_kind"], row["target_id"], row["body"])
        except SendUncertain:
            status, error = "uncertain", "acknowledgement_missing"
            next_attempt = 0
        except SendRejected:
            attempts = row["attempts"] + 1
            status, error = ("failed" if attempts >= 3 else "pending"), "onebot_rejected"
            next_attempt = now + 30 * 2 ** attempts
        except (ValueError, TypeError, KeyError):
            status, error, next_attempt = "failed", "invalid_notification_payload", 0
        else:
            status, error, next_attempt = "sent", None, 0
        with self.db.transaction() as conn:
            conn.execute("UPDATE outbox SET status=?,last_error=?,next_attempt=? WHERE id=? AND status='sending'",
                         (status, error, next_attempt, row["id"]))
        return "ok"
