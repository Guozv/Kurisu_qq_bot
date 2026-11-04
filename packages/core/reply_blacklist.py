"""Persistent, bot-scoped group reply restrictions."""
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS group_reply_blacklist (
 bot_id INTEGER NOT NULL, group_id INTEGER NOT NULL CHECK(group_id>=0),
 user_id INTEGER NOT NULL CHECK(user_id>0), created_at REAL NOT NULL,
 PRIMARY KEY(bot_id,group_id,user_id)
);
"""


class GroupReplyBlacklist:
    def __init__(self, db, bot_id):
        self.db, self.bot_id = db, bot_id
        db.execute_script(SCHEMA)

    def blocked(self, group_id, user_id):
        if not self.db.get_state("features", "blacklist", True):
            return False
        conn = self.db.connect()
        try:
            return conn.execute("SELECT 1 FROM group_reply_blacklist WHERE bot_id=? AND user_id=? AND group_id IN (0,?) LIMIT 1",
                                (self.bot_id, user_id, group_id)).fetchone() is not None
        finally:
            conn.close()

    def add(self, user_id, group_id=0):
        with self.db.transaction() as conn:
            cursor = conn.execute("INSERT OR IGNORE INTO group_reply_blacklist VALUES(?,?,?,?)",
                                  (self.bot_id, group_id, user_id, time.time()))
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
