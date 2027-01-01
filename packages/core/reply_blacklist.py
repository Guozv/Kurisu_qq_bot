"""Persistent, bot-scoped group reply restrictions."""
import time

from packages.core.group_context import revoke_group_summaries
from packages.core.personal_delivery import state

SCHEMA = """
CREATE TABLE IF NOT EXISTS group_reply_blacklist (
 bot_id INTEGER NOT NULL, group_id INTEGER NOT NULL CHECK(group_id>=0),
 user_id INTEGER NOT NULL CHECK(user_id>0), created_at REAL NOT NULL,
 PRIMARY KEY(bot_id,group_id,user_id)
);
CREATE TABLE IF NOT EXISTS group_reply_origins (
 bot_id INTEGER NOT NULL, dedupe_prefix TEXT NOT NULL, group_id INTEGER NOT NULL,
 user_id INTEGER NOT NULL, expires_at REAL NOT NULL, PRIMARY KEY(bot_id,dedupe_prefix)
);
CREATE INDEX IF NOT EXISTS group_reply_origins_expiry ON group_reply_origins(expires_at);
"""


class GroupReplyBlacklist:
    def __init__(self, db, bot_id):
        self.db, self.bot_id = db, bot_id
        db.execute_script(SCHEMA)

    def blocked(self, group_id, user_id, *, respect_feature=True):
        conn = self.db.connect()
        try:
            conn.execute("BEGIN")
            if respect_feature and not state(conn, "features", "blacklist", True):
                return False
            return conn.execute("SELECT 1 FROM group_reply_blacklist WHERE bot_id=? AND user_id=? AND group_id IN (0,?) LIMIT 1",
                                (self.bot_id, user_id, group_id)).fetchone() is not None
        finally:
            conn.close()

    def add(self, user_id, group_id=0):
        with self.db.transaction() as conn:
            cursor = conn.execute("INSERT OR IGNORE INTO group_reply_blacklist VALUES(?,?,?,?)",
                                  (self.bot_id, group_id, user_id, time.time()))
            revoke_group_summaries(conn, self.bot_id, group_id, user_id)
            return cursor.rowcount > 0

    def remove(self, user_id, group_id=None):
        with self.db.transaction() as conn:
            if group_id is None:
                cursor = conn.execute("DELETE FROM group_reply_blacklist WHERE bot_id=? AND user_id=?", (self.bot_id, user_id))
            else:
                cursor = conn.execute("DELETE FROM group_reply_blacklist WHERE bot_id=? AND user_id=? AND group_id=?",
                                      (self.bot_id, user_id, group_id))
            return cursor.rowcount

    def entries(self, group_id=None):
        conn = self.db.connect()
        try:
            if group_id is None:
                rows = conn.execute("SELECT group_id,user_id FROM group_reply_blacklist WHERE bot_id=? ORDER BY group_id,user_id", (self.bot_id,))
            else:
                rows = conn.execute("SELECT group_id,user_id FROM group_reply_blacklist WHERE bot_id=? AND group_id IN (0,?) ORDER BY group_id,user_id",
                                    (self.bot_id, group_id))
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def remember_notification(self, prefix, group_id, user_id):
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM group_reply_origins WHERE expires_at<=?", (time.time(),))
            conn.execute("INSERT OR REPLACE INTO group_reply_origins VALUES(?,?,?,?,?)",
                         (self.bot_id, prefix, group_id, user_id, time.time() + 3600))

    def notification_allowed(self, key, group_id):
        parts = key.split(":")
        conn = self.db.connect()
        try:
            if len(parts) >= 3 and parts[:2] == ["steam", "query"]:
                row = conn.execute("SELECT group_id,user_id FROM group_reply_origins WHERE bot_id=? AND dedupe_prefix=? AND expires_at>?",
                                   (self.bot_id, ":".join(parts[:3]), time.time())).fetchone()
                if row and row["group_id"] != group_id:
                    return False
                user_id = row["user_id"] if row else None
            elif (len(parts) >= 2 and parts[0] in {"bili", "pixiv"} and parts[1].isascii()
                  and parts[1].isdigit() and len(parts[1]) <= 19 and int(parts[1]) <= 2 ** 63 - 1):
                table = "bili_jobs" if parts[0] == "bili" else "pixiv_jobs"
                exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
                if not exists:
                    return True
                row = conn.execute(f"SELECT bot_id,user_id,target_kind,target_id FROM {table} WHERE id=?", (int(parts[1]),)).fetchone()
                if row and (row["bot_id"] != self.bot_id or row["target_kind"] != "group" or row["target_id"] != group_id):
                    return False
                user_id = row["user_id"] if row else None
            else:
                return True
        finally:
            conn.close()
        return user_id is None or not self.blocked(group_id, user_id)
