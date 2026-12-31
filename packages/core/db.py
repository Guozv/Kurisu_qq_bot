import json
from packages.core.agent_metrics import span
from packages.platform import migrations
from packages.platform.read_view import read_view
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS state (
 namespace TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
 PRIMARY KEY(namespace,key)
);
CREATE TABLE IF NOT EXISTS outbox (
 id INTEGER PRIMARY KEY, dedupe_key TEXT NOT NULL UNIQUE,
 target_kind TEXT NOT NULL CHECK(target_kind IN ('private','group')),
 target_id INTEGER NOT NULL, body TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending', created_at REAL NOT NULL,
 expires_at REAL, next_attempt REAL NOT NULL DEFAULT 0,
 attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
 message_format TEXT NOT NULL DEFAULT 'text' CHECK(message_format IN ('text','forward','video','file','image','image_forward'))
);
CREATE INDEX IF NOT EXISTS outbox_ready ON outbox(status,next_attempt,id);
CREATE TABLE IF NOT EXISTS conversations (
 scope TEXT PRIMARY KEY, summary TEXT NOT NULL DEFAULT '', messages TEXT NOT NULL DEFAULT '[]',
 updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_deliveries (
 id TEXT PRIMARY KEY, scope TEXT NOT NULL, sender INTEGER NOT NULL, incoming TEXT,
 created_at REAL NOT NULL, state TEXT NOT NULL CHECK(state IN ('generated','sent','failed','uncertain')),
 body_total INTEGER NOT NULL, receipts TEXT NOT NULL DEFAULT '[]', optional_state TEXT NOT NULL DEFAULT 'none',
 fingerprint TEXT, verified INTEGER NOT NULL DEFAULT 0, metrics TEXT NOT NULL DEFAULT '{}',
 UNIQUE(scope,sender,incoming)
);
CREATE INDEX IF NOT EXISTS chat_deliveries_age ON chat_deliveries(created_at);
"""


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = self.connect()
        try:
            for attempt in range(30):
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                    break
                except sqlite3.OperationalError as exc:
                    if getattr(exc, "sqlite_errorcode", None) not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} or attempt == 29:
                        raise
                    time.sleep(.1)
            conn.executescript(SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(outbox)")}
            if "message_format" not in columns:
                conn.execute("ALTER TABLE outbox ADD COLUMN message_format TEXT NOT NULL DEFAULT 'text' "
                             "CHECK(message_format IN ('text','forward'))")
            definition = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='outbox'").fetchone()[0]
            if any(f"'{kind}'" not in definition for kind in ("video", "file", "image", "image_forward")):
                conn.execute("ALTER TABLE outbox RENAME TO outbox_before_media")
                conn.execute("DROP INDEX IF EXISTS outbox_ready")
                outbox_schema = SCHEMA[SCHEMA.index("CREATE TABLE IF NOT EXISTS outbox"):SCHEMA.index("CREATE TABLE IF NOT EXISTS conversations")]
                for statement in outbox_schema.split(";"):
                    if statement.strip():
                        conn.execute(statement)
                names = [row["name"] for row in conn.execute("PRAGMA table_info(outbox)")]
                fields = ",".join(names)
                conn.execute(f"INSERT INTO outbox({fields}) SELECT {fields} FROM outbox_before_media")
                conn.execute("DROP TABLE outbox_before_media")
            migrations.apply(conn)
            conn.commit()
        finally:
            conn.close()

    def connect(self):
        if read_view.get():
            conn = sqlite3.connect(self.path.absolute().as_uri() + "?mode=ro", uri=True, timeout=5, isolation_level=None)
            conn.execute("PRAGMA query_only=ON")
        else:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    @contextmanager
    def transaction(self):
        conn = self.connect()
        try:
            with span("sqlite_wait"):
                conn.execute("BEGIN" if read_view.get() else "BEGIN IMMEDIATE")
            with span("sqlite_tx"):
                yield conn
                conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def execute_script(self, sql):
        conn = self.connect()
        try:
            conn.executescript(sql)
        finally:
            conn.close()

    def get_state(self, namespace, key, default=None):
        conn = self.connect()
        try:
            row = conn.execute("SELECT value FROM state WHERE namespace=? AND key=?", (namespace, key)).fetchone()
            return json.loads(row[0]) if row else default
        finally:
            conn.close()

    def set_state(self, namespace, key, value):
        with self.transaction() as conn:
            conn.execute("INSERT INTO state VALUES (?,?,?) ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
                         (namespace, key, json.dumps(value, ensure_ascii=False)))

    def enqueue(self, key, target_kind, target_id, body, expires_at=None, conn=None, *, message_format="text"):
        if target_kind not in {"private", "group"} or target_id <= 0:
            raise ValueError("Invalid notification target")
        if message_format not in {"text", "forward", "video", "file", "image", "image_forward"}:
            raise ValueError("Invalid notification format")
        if conn is None:
            with self.transaction() as tx:
                return self.enqueue(key, target_kind, target_id, body, expires_at, conn=tx, message_format=message_format)
        parts = [body] if message_format != "text" else [body[i:i + 3500] for i in range(0, len(body), 3500)] or [""]
        inserted = False
        for i, part in enumerate(parts):
            part_key = key if len(parts) == 1 else f"{key}:part:{i}"
            cur = conn.execute(
                "INSERT OR IGNORE INTO outbox(dedupe_key,target_kind,target_id,body,created_at,expires_at,message_format) VALUES(?,?,?,?,?,?,?)",
                (part_key, target_kind, target_id, part, time.time(), expires_at, message_format))
            inserted |= cur.rowcount > 0
        return inserted
