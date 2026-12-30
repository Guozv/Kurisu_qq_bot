"""Append-only application migrations, executed inside the startup write transaction."""
import sqlite3
import time


def _owner_operations(c):
    c.execute("""CREATE TABLE IF NOT EXISTS admin_jobs (
 bot INTEGER NOT NULL,id TEXT NOT NULL,owner INTEGER NOT NULL,action TEXT NOT NULL,params TEXT NOT NULL,
 fingerprint TEXT NOT NULL,state TEXT NOT NULL,created_at REAL NOT NULL,started_at REAL,
 finished_at REAL,result TEXT NOT NULL DEFAULT '',PRIMARY KEY(bot,id)
)""")
    c.execute("""
CREATE TABLE IF NOT EXISTS admin_uploads (
 bot INTEGER NOT NULL,id TEXT NOT NULL,image BLOB NOT NULL,at REAL NOT NULL,PRIMARY KEY(bot,id)
)""")
    if "result_data" not in {row[1] for row in c.execute("PRAGMA table_info(admin_jobs)")}:
        c.execute("ALTER TABLE admin_jobs ADD COLUMN result_data TEXT NOT NULL DEFAULT '{}'")
    c.execute("""CREATE TABLE IF NOT EXISTS agent_action_claims(
            bot INTEGER, owner INTEGER, mid TEXT, created REAL,
            PRIMARY KEY(bot,owner,mid))""")


def _usage(c):
    from .usage import SCHEMA
    c.execute(SCHEMA)


def _compaction(c):
    c.execute("""CREATE TABLE IF NOT EXISTS group_compaction_stages(
        bot INTEGER, gid INTEGER, chunk TEXT, signature TEXT NOT NULL, segment TEXT NOT NULL,
        PRIMARY KEY(bot,gid,chunk)) WITHOUT ROWID""")


MIGRATIONS = (
    (1, "owner_operations", _owner_operations),
    (2, "usage_daily", _usage),
    (3, "group_compaction_stages", _compaction),
)


def apply(c: sqlite3.Connection):
    """Caller owns BEGIN IMMEDIATE, commit and rollback. Never commit partial migrations."""
    if not c.in_transaction:
        raise RuntimeError("migration requires the startup transaction")
    c.execute("""CREATE TABLE IF NOT EXISTS kurisu_migrations(
        version INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, applied_at REAL NOT NULL)""")
    applied = dict(c.execute("SELECT version, name FROM kurisu_migrations"))
    for version, name, migrate in MIGRATIONS:
        if version in applied:
            if applied[version] != name:
                raise RuntimeError(f"Migration {version} does not match the installed schema")
            continue
        migrate(c)
        c.execute("INSERT INTO kurisu_migrations VALUES(?,?,?)", (version, name, time.time()))
