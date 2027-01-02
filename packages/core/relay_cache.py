"""Short lived, per-bot QQ material. Nothing in this DB belongs in bot.sqlite3."""

from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import sqlite3
import stat
import threading
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

from packages.platform.read_view import ProjectionPending, read_view
from . import relay_correction, relay_labels, relay_prescreen_queue, relay_ratings
from .relay_input import InputBuffer
from .relay_v2 import (
    ALL_CATEGORIES,
    ART,
    ART_PRIMARIES,
    LIVE_SCORING_VERSION,
    CANCELLABLE_CANDIDATE_STATUSES,
    CANCELLABLE_JOB_STATUSES,
    CATEGORY_TO_PRIMARY,
    CONTEXT_PRIMARIES,
    LEGACY_CATEGORY_MAP,
    LANE_CATEGORY,
    PRIORITY_HISTORY,
    PRIORITY_LIVE,
    PRIORITY_MANUAL,
    PRIORITY_RETRY,
    PROMPT_VERSION,
    REVIEW_STATUSES,
    assessment_matches,
    display_category,
    review_status_for,
)

TTL = 72 * 3600
MAX_BYTES = 2 * 1024**3

_SCHEMA = """
PRAGMA auto_vacuum=FULL;
CREATE TABLE IF NOT EXISTS items(
 id TEXT PRIMARY KEY, gid TEXT NOT NULL, mid TEXT NOT NULL, at REAL NOT NULL,
 kind TEXT NOT NULL, reply TEXT NOT NULL, excluded INTEGER NOT NULL DEFAULT 0,
 collected REAL NOT NULL, payload TEXT NOT NULL, size INTEGER NOT NULL, UNIQUE(gid,mid)
);
CREATE INDEX IF NOT EXISTS by_age ON items(at,collected);
CREATE INDEX IF NOT EXISTS by_group ON items(gid,at,collected);
CREATE TABLE IF NOT EXISTS images(
 item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
 id TEXT PRIMARY KEY, mime TEXT NOT NULL, body BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS by_item ON images(item_id);
CREATE TABLE IF NOT EXISTS attachments(
 item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
 body TEXT, expires REAL NOT NULL, deps TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reviews(
 item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
 owner TEXT NOT NULL, body TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS count_review AFTER INSERT ON reviews
 BEGIN UPDATE items SET size=size+length(CAST(new.body AS BLOB)) WHERE id=new.item_id; END;
CREATE TRIGGER IF NOT EXISTS change_review AFTER UPDATE OF body ON reviews
 BEGIN UPDATE items SET size=size+length(CAST(new.body AS BLOB))-length(CAST(old.body AS BLOB))
 WHERE id=new.item_id; END;
CREATE TRIGGER IF NOT EXISTS count_context AFTER INSERT ON attachments
 BEGIN UPDATE items SET size=size+coalesce(length(CAST(new.body AS BLOB)),0) WHERE id=new.item_id; END;
CREATE TRIGGER IF NOT EXISTS change_context AFTER UPDATE OF body ON attachments
 BEGIN UPDATE items SET size=size+coalesce(length(CAST(new.body AS BLOB)),0)-coalesce(length(CAST(old.body AS BLOB)),0)
 WHERE id=new.item_id; END;
CREATE TRIGGER IF NOT EXISTS resize AFTER UPDATE OF size ON items
 BEGIN UPDATE usage SET bytes=bytes+new.size-old.size WHERE id=1; END;
CREATE TABLE IF NOT EXISTS removed(key TEXT PRIMARY KEY, expires REAL NOT NULL);
CREATE INDEX IF NOT EXISTS by_expiry ON removed(expires);
CREATE TABLE IF NOT EXISTS usage(id INTEGER PRIMARY KEY, bytes INTEGER NOT NULL);
INSERT OR IGNORE INTO usage VALUES (1,0);
CREATE TRIGGER IF NOT EXISTS charge AFTER INSERT ON items
 BEGIN UPDATE usage SET bytes=bytes+new.size WHERE id=1; END;
CREATE TRIGGER IF NOT EXISTS release AFTER DELETE ON items
 BEGIN UPDATE usage SET bytes=bytes-old.size WHERE id=1; END;

-- Relay V2 unified tables (additive & idempotent, never stored in bot.sqlite3).
CREATE TABLE IF NOT EXISTS relay_assessments (
 id TEXT PRIMARY KEY,
 item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
 owner TEXT NOT NULL,
 gid TEXT NOT NULL,
 stage TEXT NOT NULL CHECK(stage IN ('intake','outbound','compare','legacy')),
 rule_id TEXT NOT NULL DEFAULT '',
 model TEXT NOT NULL,
 model_version TEXT NOT NULL DEFAULT '',
 prompt_version TEXT NOT NULL DEFAULT 'relay-v2.0',
 cache_key TEXT NOT NULL DEFAULT '',
 category TEXT NOT NULL DEFAULT '',
 primary_category TEXT NOT NULL DEFAULT '',
 description TEXT NOT NULL DEFAULT '',
 humor_score INTEGER CHECK(humor_score IS NULL OR (humor_score BETWEEN 0 AND 100)),
 art_score INTEGER CHECK(art_score IS NULL OR (art_score BETWEEN 0 AND 100)),
 quality_score INTEGER CHECK(quality_score IS NULL OR (quality_score BETWEEN 0 AND 100)),
 score INTEGER CHECK(score IS NULL OR (score BETWEEN 0 AND 100)),
 recommend INTEGER,
 context_required INTEGER NOT NULL DEFAULT 0,
 context_reason TEXT NOT NULL DEFAULT '',
 context_fp TEXT NOT NULL DEFAULT '',
 tags TEXT NOT NULL DEFAULT '[]',
 reason TEXT NOT NULL DEFAULT '',
 confidence REAL CHECK(confidence IS NULL OR (confidence BETWEEN 0 AND 1)),
 status TEXT NOT NULL CHECK(status IN ('completed','failed','unavailable','invalid_output','excluded','legacy')),
 error TEXT NOT NULL DEFAULT '',
 views INTEGER NOT NULL DEFAULT 0,
 input_tokens INTEGER,
 output_tokens INTEGER,
 ms REAL,
 config_version INTEGER NOT NULL DEFAULT 1,
 legacy INTEGER NOT NULL DEFAULT 0,
 created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ra_item_stage ON relay_assessments(owner,item_id,stage,created_at DESC);
CREATE INDEX IF NOT EXISTS ra_cache_lookup ON relay_assessments(owner,cache_key,status,created_at DESC);
CREATE INDEX IF NOT EXISTS ra_owner_time ON relay_assessments(owner,gid,stage,created_at DESC);

CREATE TABLE IF NOT EXISTS relay_evaluation_jobs (
 id TEXT PRIMARY KEY,
 item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
 owner TEXT NOT NULL,
 gid TEXT NOT NULL,
 rule_id TEXT NOT NULL DEFAULT '',
 stage TEXT NOT NULL CHECK(stage IN ('intake','context','outbound','delivery','rescore','compare')),
 model TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL,
 attempts INTEGER NOT NULL DEFAULT 0,
 max_attempts INTEGER NOT NULL DEFAULT 3,
 next_attempt_at REAL NOT NULL DEFAULT 0,
 lease_owner TEXT NOT NULL DEFAULT '',
 lease_until REAL NOT NULL DEFAULT 0,
 config_version INTEGER NOT NULL DEFAULT 1,
 context_required INTEGER NOT NULL DEFAULT 0,
 priority_score INTEGER NOT NULL DEFAULT 0,
 manual_boost INTEGER NOT NULL DEFAULT 0,
 skip_reason TEXT NOT NULL DEFAULT '',
 error TEXT NOT NULL DEFAULT '',
 created_at REAL NOT NULL,
 updated_at REAL NOT NULL,
 UNIQUE(owner,item_id,stage,rule_id)
);
CREATE INDEX IF NOT EXISTS rej_poll ON relay_evaluation_jobs(owner,status,next_attempt_at,stage);
CREATE INDEX IF NOT EXISTS rej_item ON relay_evaluation_jobs(owner,item_id,updated_at DESC);
CREATE INDEX IF NOT EXISTS rej_lease ON relay_evaluation_jobs(owner,lease_until) WHERE lease_owner!='';
CREATE TABLE IF NOT EXISTS relay_scheduler (
 owner TEXT NOT NULL, stage TEXT NOT NULL,
 live_batches INTEGER NOT NULL DEFAULT 0, nonhistory_batches INTEGER NOT NULL DEFAULT 0,
 groups_json TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(owner,stage)
);

CREATE TABLE IF NOT EXISTS relay_candidates (
 id TEXT PRIMARY KEY,
 item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
 owner TEXT NOT NULL,
 gid TEXT NOT NULL,
 rule_id TEXT NOT NULL,
 target_key TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL,
 priority_score INTEGER NOT NULL DEFAULT 0,
 manual_boost INTEGER NOT NULL DEFAULT 0,
 intake_assessment_id TEXT NOT NULL DEFAULT '',
 outbound_assessment_id TEXT NOT NULL DEFAULT '',
 context_status TEXT NOT NULL DEFAULT '',
 context_reason TEXT NOT NULL DEFAULT '',
 skip_reason TEXT NOT NULL DEFAULT '',
 enqueued_at REAL NOT NULL,
 expires_at REAL NOT NULL DEFAULT 0,
 updated_at REAL NOT NULL,
 UNIQUE(owner,item_id,rule_id)
);
CREATE INDEX IF NOT EXISTS rc_queue ON relay_candidates(owner,rule_id,status,manual_boost DESC,priority_score DESC,enqueued_at ASC);

-- No ON DELETE CASCADE: when an item expires, scrub item_id and raw summary text
-- while retaining anonymous category statistics and manual feedback signals.
CREATE TABLE IF NOT EXISTS relay_feedback (
 id TEXT PRIMARY KEY,
 item_id_hash TEXT NOT NULL,
 item_id TEXT,
 owner TEXT NOT NULL,
 gid TEXT NOT NULL DEFAULT '',
 category TEXT NOT NULL DEFAULT '',
 corrected_category TEXT NOT NULL DEFAULT '',
 signal TEXT NOT NULL,
 manual_score INTEGER CHECK(manual_score IS NULL OR (manual_score BETWEEN 0 AND 100)),
 note TEXT NOT NULL DEFAULT '',
 tags TEXT NOT NULL DEFAULT '[]',
 intake_score INTEGER,
 outbound_score INTEGER,
 model_diff INTEGER,
 sample_summary TEXT NOT NULL DEFAULT '',
 active INTEGER NOT NULL DEFAULT 1,
 created_at REAL NOT NULL,
 updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS rf_owner_cat ON relay_feedback(owner,active,category,created_at DESC);
CREATE INDEX IF NOT EXISTS rf_item ON relay_feedback(owner,item_id,updated_at DESC);

CREATE TABLE IF NOT EXISTS relay_model_usage (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 owner TEXT NOT NULL,
 day TEXT NOT NULL,
 hour_bucket TEXT NOT NULL,
 stage TEXT NOT NULL,
 model TEXT NOT NULL,
 gid TEXT NOT NULL DEFAULT '',
 requests INTEGER NOT NULL DEFAULT 0,
 failures INTEGER NOT NULL DEFAULT 0,
 cache_hits INTEGER NOT NULL DEFAULT 0,
 input_tokens INTEGER NOT NULL DEFAULT 0,
 output_tokens INTEGER NOT NULL DEFAULT 0,
 preview_images INTEGER NOT NULL DEFAULT 0,
 total_ms REAL NOT NULL DEFAULT 0,
 last_error TEXT NOT NULL DEFAULT '',
 updated_at REAL NOT NULL,
 UNIQUE(owner,day,hour_bucket,stage,model,gid)
);
CREATE INDEX IF NOT EXISTS rmu_owner_day ON relay_model_usage(owner,day,model);
CREATE TABLE IF NOT EXISTS relay_usage_origins(
 owner TEXT, day TEXT, model TEXT, origin TEXT, requests INTEGER, failures INTEGER, hits INTEGER,
 input_tokens INTEGER, output_tokens INTEGER, PRIMARY KEY(owner,day,model,origin)
) WITHOUT ROWID;

-- A comparison is never a selection or a delivery credential. Do not join
-- these rows into relay_assessments, the production queue or its caches.
CREATE TABLE IF NOT EXISTS relay_comparisons(
 owner TEXT NOT NULL, id TEXT NOT NULL, started_at REAL NOT NULL,
 window_start REAL NOT NULL, window_end REAL NOT NULL,
 PRIMARY KEY(owner,id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS relay_comparison_items(
 owner TEXT NOT NULL, batch TEXT NOT NULL, item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
 source_rev INTEGER NOT NULL, rules TEXT NOT NULL, old_reason TEXT NOT NULL,
 old_intake TEXT, old_outbound TEXT, new_intake TEXT, new_outbound TEXT,
 status TEXT NOT NULL DEFAULT 'pending_intake', reason TEXT NOT NULL DEFAULT '',
 recommended INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
 next_attempt_at REAL NOT NULL DEFAULT 0, input_level INTEGER NOT NULL DEFAULT 0,
 isolated INTEGER NOT NULL DEFAULT 0, lease TEXT NOT NULL DEFAULT '', lease_until REAL NOT NULL DEFAULT 0,
 PRIMARY KEY(owner,batch,item_id),
 FOREIGN KEY(owner,batch) REFERENCES relay_comparisons(owner,id) ON DELETE CASCADE
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS relay_comparison_due ON relay_comparison_items(owner,status,next_attempt_at);
-- Recent review batches are independent of the earlier rejected-item comparison.
-- A review or vote never inserts a live assessment, candidate or delivery.
CREATE TABLE IF NOT EXISTS relay_recent_batches(
 owner TEXT NOT NULL, batch TEXT NOT NULL, requested INTEGER NOT NULL,
 PRIMARY KEY(owner,batch),
 FOREIGN KEY(owner,batch) REFERENCES relay_comparisons(owner,id) ON DELETE CASCADE
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS relay_recent_votes(
 feedback_id TEXT PRIMARY KEY REFERENCES relay_feedback(id) ON DELETE CASCADE,
 owner TEXT NOT NULL, batch TEXT NOT NULL, item_id TEXT NOT NULL,
 FOREIGN KEY(owner,batch) REFERENCES relay_recent_batches(owner,batch) ON DELETE CASCADE,
 FOREIGN KEY(owner,batch,item_id) REFERENCES relay_comparison_items(owner,batch,item_id) ON DELETE CASCADE
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS rrv_item ON relay_recent_votes(owner,batch,item_id);
""" + relay_correction.SCHEMA + relay_prescreen_queue.SCHEMA

_SELECT = """SELECT i.payload,i.scoring_version,i.excluded,i.archived,i.archive_reason,a.expires,a.body AS related FROM items i
 LEFT JOIN attachments a ON a.item_id=i.id"""


def _key(gid, mid):
    return hashlib.sha256(f"{gid}:{mid}".encode()).hexdigest()


def _item(row, now):
    if row is not None:
        item = dict(json.loads(row["payload"]), excluded=bool(row["excluded"]), reply="")
        keys = row.keys()
        if "scoring_version" in keys and row["scoring_version"] < LIVE_SCORING_VERSION:
            item["legacy_material"] = True
        if "archived" in keys:
            item["archived"] = bool(row["archived"])
            item["archive_reason"] = str(row["archive_reason"] or "")
        if row["expires"] is not None:
            item["context_required"] = True
            if row["related"] and row["expires"] > now:
                item["context"] = json.loads(row["related"])
        return item


def fingerprint(nodes, digests):
    content = [
        (
            " ".join(unicodedata.normalize("NFKC", node["text"]).casefold().split()),
            [digests[key] for key in node["images"]],
        )
        for node in nodes
    ]
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


class RelayCache:
    def __init__(self, settings, *, clock=time.time):
        self.clock = clock
        self.owner = str(getattr(settings, "owner_qq", None) or "")
        self.zone = ZoneInfo(getattr(settings, "timezone", "Asia/Hong_Kong"))
        self.path = settings.data_dir / "relay" / f"{int(settings.bot_qq)}.sqlite3"
        self._ready = False
        self._qwen_inputs = InputBuffer()
        self._init_lock = threading.Lock()

    def qwen_inputs(self, item, policy):
        return self._qwen_inputs.get(item, policy, self.clock() - TTL)

    def _prepare(self):
        # qqbot may run as container root while the host UI runs as the data owner.
        # Use SQLite's default DELETE journal, with no persistent WAL/SHM to share.
        directory = self.path.parent
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        owner = directory.parent.stat()

        def permissions(path, mode):
            info = path.lstat()
            if not (
                stat.S_ISDIR(info.st_mode)
                if path == directory
                else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            ):
                raise OSError("Unexpected relay cache path")
            if stat.S_IMODE(info.st_mode) != mode:
                path.chmod(mode)
            if (
                hasattr(os, "geteuid")
                and os.geteuid() == 0
                and (info.st_uid, info.st_gid) != (owner.st_uid, owner.st_gid)
            ):
                os.chown(path, owner.st_uid, owner.st_gid, follow_symlinks=False)

        permissions(directory, 0o700)
        # Never open and close an existing DB outside SQLite. That can drop
        # other connections' POSIX locks in this process.
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)
        permissions(self.path, 0o600)

    @contextmanager
    def _projection(self):
        # A fresh install may not have a cache yet. Show an empty view without
        # creating a file or running a migration on the live cache.
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise OSError("Unexpected relay cache path")
        exists = self.path.exists()
        if exists:
            meta = self.path.lstat()
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                raise OSError("Unexpected relay cache path")
            exists = meta.st_size > 0
        path = self.path.absolute().as_uri() + "?mode=ro" if exists else ":memory:"
        conn = sqlite3.connect(path, uri=True, timeout=5, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            if not exists:
                conn.executescript(_SCHEMA)
                self._migrate_v2_columns(conn)
                relay_ratings.ensure_columns(conn)
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            if exists:
                if not conn.execute("PRAGMA table_info(relay_reaction_corrections)").fetchone():
                    raise ProjectionPending
                jobs = {row["name"] for row in conn.execute("PRAGMA table_info(relay_evaluation_jobs)")}
                scores = {row["name"] for row in conn.execute("PRAGMA table_info(relay_assessments)")}
                if not {"qwen_retry", "paused", "last_error_code"} <= jobs or not {"origin", "samples", "review_status", "is_portrait", "is_reaction"} <= scores:
                    raise ProjectionPending
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _db(self, *, write=False):
        if read_view.get():
            if write:
                raise sqlite3.OperationalError("read-only relay projection")
            with self._projection() as conn:
                yield conn
            return
        if not self._ready:
            with self._init_lock:
                if not self._ready:
                    self._prepare()
                    init_conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
                    try:
                        init_conn.row_factory = sqlite3.Row
                        init_conn.execute("PRAGMA foreign_keys=ON")
                        init_conn.execute("PRAGMA secure_delete=ON")
                        init_conn.execute("PRAGMA temp_store=MEMORY")
                        init_conn.executescript(_SCHEMA)
                        # Workers and the admin API may open this file concurrently during an upgrade.
                        init_conn.execute("BEGIN IMMEDIATE")
                        self._migrate_v2_columns(init_conn)
                        relay_ratings.ensure_columns(init_conn)
                        self._migrate_legacy_reviews(init_conn)
                        relay_ratings.migrate(init_conn, self.owner, self.clock() - TTL)
                        init_conn.commit()
                        self._ready = True
                    finally:
                        init_conn.close()
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA secure_delete=ON")
            conn.execute("PRAGMA temp_store=MEMORY")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _migrate_v2_columns(conn):
        """Idempotently add V2 Round-2/3 columns to existing SQLite tables."""
        relay_prescreen_queue.ensure_columns(conn)
        job_cols = {r["name"] for r in conn.execute("PRAGMA table_info(relay_evaluation_jobs)")}
        migrating_priority = ("priority_tier" not in job_cols) or ("source_kind" not in job_cols)
        for col, ddl in (
            ("rule_rev", "INTEGER NOT NULL DEFAULT 0"),
            ("cancel_generation", "INTEGER NOT NULL DEFAULT 0"),
            ("batch_group", "TEXT NOT NULL DEFAULT ''"),
            ("batch_limit", "INTEGER NOT NULL DEFAULT 0"),
            ("input_level", "INTEGER NOT NULL DEFAULT 0"),
            ("split_depth", "INTEGER NOT NULL DEFAULT 0"),
            ("truncation_count", "INTEGER NOT NULL DEFAULT 0"),
            ("priority_tier", "INTEGER NOT NULL DEFAULT 1"),
            ("source_kind", "TEXT NOT NULL DEFAULT 'live'"),
            ("last_error_code", "TEXT NOT NULL DEFAULT ''"),
            ("enqueued_at", "REAL NOT NULL DEFAULT 0"),
            ("qwen_retry", "INTEGER NOT NULL DEFAULT 0"),
            ("review_only", "INTEGER NOT NULL DEFAULT 0"),
            ("paused", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in job_cols:
                conn.execute(f"ALTER TABLE relay_evaluation_jobs ADD COLUMN {col} {ddl}")
        # Backfill enqueued_at & priority_tier idempotently for pre-V2.1 rows (P1-3).
        conn.execute("UPDATE relay_evaluation_jobs SET enqueued_at=created_at WHERE enqueued_at=0")
        if migrating_priority:
            # First-time upgrade from pre-V2.1 table: preserve manual P0 and active leases,
            # classify retries as P2, and classify historical & pre-upgrade backlog as P3.
            conn.execute(
                "UPDATE relay_evaluation_jobs SET priority_tier=0, source_kind='manual' "
                "WHERE rule_id LIKE 'manual:%' OR manual_boost!=0"
            )
            conn.execute(
                "UPDATE relay_evaluation_jobs SET priority_tier=2, source_kind='retry' "
                "WHERE NOT (rule_id LIKE 'manual:%' OR manual_boost!=0) AND attempts>0"
            )
            conn.execute(
                "UPDATE relay_evaluation_jobs SET priority_tier=3, source_kind='history' "
                "WHERE NOT (rule_id LIKE 'manual:%' OR manual_boost!=0) AND attempts=0 "
                "AND EXISTS (SELECT 1 FROM items i WHERE i.id=relay_evaluation_jobs.item_id "
                "AND coalesce(json_extract(i.payload,'$.historical'),0)=1)"
            )
            conn.execute(
                "UPDATE relay_evaluation_jobs SET priority_tier=3, source_kind='migration' "
                "WHERE NOT (rule_id LIKE 'manual:%' OR manual_boost!=0) AND attempts=0 "
                "AND NOT EXISTS (SELECT 1 FROM items i WHERE i.id=relay_evaluation_jobs.item_id "
                "AND coalesce(json_extract(i.payload,'$.historical'),0)=1)"
            )
        else:
            conn.execute(
                "UPDATE relay_evaluation_jobs SET priority_tier=0, source_kind='manual' "
                "WHERE (rule_id LIKE 'manual:%' OR manual_boost!=0) AND priority_tier!=0"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS rej_priority "
            "ON relay_evaluation_jobs(owner,stage,status,priority_tier,next_attempt_at,created_at)"
        )
        cand_cols = {r["name"] for r in conn.execute("PRAGMA table_info(relay_candidates)")}
        for col, ddl in (
            ("next_attempt_at", "REAL NOT NULL DEFAULT 0"),
            ("target_statuses", "TEXT NOT NULL DEFAULT '{}'"),
            ("cancel_generation", "INTEGER NOT NULL DEFAULT 0"),
            ("manual_approved", "INTEGER NOT NULL DEFAULT 0"),
            ("delivery_attempt", "INTEGER NOT NULL DEFAULT 0"),
            ("retry_after_at", "REAL NOT NULL DEFAULT 0"),
            ("candidate_version", "INTEGER NOT NULL DEFAULT 1"),
        ):
            if col not in cand_cols:
                conn.execute(f"ALTER TABLE relay_candidates ADD COLUMN {col} {ddl}")
        assessment_cols = {r["name"] for r in conn.execute("PRAGMA table_info(relay_assessments)")}
        for col, ddl in (
            ("share_score", "INTEGER CHECK(share_score BETWEEN 0 AND 100)"),
            ("samples", "TEXT NOT NULL DEFAULT '{}'"),
            ("review_status", "TEXT NOT NULL DEFAULT ''"),
            ("is_portrait", "INTEGER NOT NULL DEFAULT 0"),
            ("is_reaction", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if col not in assessment_cols:
                conn.execute(f"ALTER TABLE relay_assessments ADD COLUMN {col} {ddl}")
        item_cols = {r["name"] for r in conn.execute("PRAGMA table_info(items)")}
        for col, ddl in (
            ("scoring_version", "INTEGER NOT NULL DEFAULT 0"),
            ("archived", "INTEGER NOT NULL DEFAULT 0"),
            ("archive_reason", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in item_cols:
                conn.execute(f"ALTER TABLE items ADD COLUMN {col} {ddl}")
        if "qwen_retry" not in job_cols or "scoring_version" not in item_cols:
            # The pre-upgrade failed backlog has never been approved for automatic catch-up.
            # This is a one-time fence; a normal restart must not change a new retry's eligibility.
            conn.execute(
                """UPDATE relay_evaluation_jobs
                   SET review_only=1, qwen_retry=1, max_attempts=0,
                       priority_tier=CASE WHEN priority_tier=1 THEN 2 ELSE priority_tier END,
                       source_kind=CASE WHEN priority_tier=1 THEN 'retry' ELSE source_kind END
                   WHERE stage IN ('intake','outbound') AND model='qwen'
                     AND status IN ('model_unavailable','pending_intake','pending_outbound',
                                    'waiting_quota','waiting_intake_quota','waiting_outbound_quota','waiting_vision')
                     AND (status='model_unavailable' OR attempts>0 OR last_error_code!='' OR split_depth>0)"""
            )

        if "scoring_version" not in item_cols:
            # Leave authorized intake/manual reviews and already approved deliveries alone.
            # Mark pre-upgrade automatic routing only. Old scores remain readable as-is.
            states = ("pending_context", "pending_outbound", "waiting_outbound_quota",
                      "waiting_quota", "waiting_vision", "waiting_manual", "qwen_retry", "paused")
            placeholders = ",".join("?" for _ in states)
            for table, stages in (("relay_evaluation_jobs", "AND stage IN ('context','outbound') AND NOT (review_only=1 AND qwen_retry=1)"),
                                  ("relay_candidates", "")):
                conn.execute(
                    f"UPDATE {table} SET status='review_only',skip_reason='V2.2 上线前采集，仅供审阅' "
                    f"WHERE status IN ({placeholders}) AND rule_id NOT LIKE 'manual:%' {stages}",
                    states,
                )
        conn.execute("CREATE INDEX IF NOT EXISTS items_archived ON items(archived, at DESC)")

    @staticmethod
    def _migrate_legacy_reviews(conn, item_id=None):
        """Project a V1 result without granting automatic intake or outbound approval."""
        sql = "SELECT r.item_id,r.owner,r.body,i.gid FROM reviews r JOIN items i ON i.id=r.item_id"
        rows = conn.execute(sql + " WHERE i.id=?", (item_id,)) if item_id is not None else conn.execute(sql)
        for row in rows:
            try:
                body = json.loads(row["body"])
            except (TypeError, ValueError):
                continue
            if not isinstance(body, dict):
                continue
            status_map = {"scored": "legacy", "excluded": "excluded", "unavailable": "unavailable"}
            st = status_map.get(body.get("status"), "unavailable")
            score = body.get("score") if st == "legacy" else None
            if type(score) is not int or not 0 <= score <= 100:
                score = None
            raw_cat = str(body.get("category") or "")
            mapped = LEGACY_CATEGORY_MAP.get(raw_cat, raw_cat if raw_cat in CATEGORY_TO_PRIMARY else "无法分类")
            primary = CATEGORY_TO_PRIMARY.get(mapped, "其他")
            if not raw_cat and (st != "legacy" or body.get("review_status") in ("skipped", "pending")):
                mapped = primary = ""
            needs_ctx = bool(body.get("context_required")) or primary in CONTEXT_PRIMARIES
            if body.get("status") == "scored" and needs_ctx:
                relay_ratings.require_context(conn, row["item_id"])
            humor = score if primary not in ART_PRIMARIES else None
            art = score if primary in ART_PRIMARIES else None
            # Early versions mirrored only the first review. An unavailable result
            # could conceal a later successful retry indefinitely, even after restart.
            updated = conn.execute(
                """INSERT INTO relay_assessments(
                    id,item_id,owner,gid,stage,rule_id,model,model_version,prompt_version,
                    category,primary_category,humor_score,art_score,score,reason,status,
                    views,legacy,created_at,origin,review_status,is_portrait,is_reaction,context_required
                ) VALUES (?,?,?,?,'legacy','','qwen','legacy-v1','relay-v1',?,?,?,?,?,?,?,?,1,?,'history',?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    category=excluded.category, primary_category=excluded.primary_category,
                    humor_score=excluded.humor_score, art_score=excluded.art_score,
                    score=excluded.score, reason=excluded.reason, status=excluded.status,
                    views=excluded.views, created_at=excluded.created_at, origin='history',
                    review_status=excluded.review_status,is_portrait=excluded.is_portrait,
                    is_reaction=excluded.is_reaction,context_required=excluded.context_required
                WHERE relay_assessments.stage='legacy' AND relay_assessments.legacy=1
                  AND relay_assessments.owner=excluded.owner AND relay_assessments.gid=excluded.gid
                  AND relay_assessments.item_id=excluded.item_id AND excluded.score IS NOT NULL
                  AND (relay_assessments.score IS NULL OR excluded.created_at>relay_assessments.created_at)""",
                (
                    f"legacy:{row['item_id']}",
                    row["item_id"],
                    row["owner"],
                    row["gid"],
                    mapped,
                    primary,
                    humor,
                    art,
                    score,
                    str(body.get("reason") or "")[:100],
                    st,
                    int(body.get("views") or 0) if type(body.get("views")) is int else 0,
                    float(body.get("at") or 0),
                    body.get("review_status") or "", int(bool(body.get("is_portrait"))),
                    int(bool(body.get("is_reaction"))), int(needs_ctx),
                ),
            )
            if updated.rowcount and score is not None:
                relay_ratings.hydrate_feedback(conn, row["owner"], row["item_id"])

    def _prune(self, conn):
        now = self.clock()
        relay_prescreen_queue.prune(conn, now - TTL)
        conn.execute(
            """UPDATE relay_feedback SET item_id=NULL, sample_summary='', note='', tags='[]'
               WHERE item_id IS NOT NULL AND item_id IN (SELECT id FROM items WHERE at<=?)""",
            (now - TTL,),
        )
        # Keep archived reaction stickers past 72h TTL exclusively for model testing (bounded by MAX_BYTES).
        conn.execute("DELETE FROM items WHERE at<=? AND archived=0", (now - TTL,))
        conn.execute("DELETE FROM relay_comparisons WHERE window_end<=?", (now - TTL,))
        conn.execute("DELETE FROM removed WHERE expires<=?", (now,))
        conn.execute(
            "UPDATE attachments SET body=NULL,deps='[]' WHERE expires<=? AND body IS NOT NULL", (now,)
        )
        excess = conn.execute("SELECT bytes FROM usage WHERE id=1").fetchone()[0] - MAX_BYTES
        while excess > 0:
            rows = conn.execute("SELECT id,size FROM items ORDER BY at,collected,rowid LIMIT 256").fetchall()
            for row in rows:
                conn.execute(
                    "UPDATE relay_feedback SET item_id=NULL, sample_summary='', note='', tags='[]' WHERE item_id=?",
                    (row["id"],),
                )
                conn.execute("DELETE FROM items WHERE id=?", (row["id"],))
                excess -= row["size"]
                if excess <= 0:
                    break

    def prune(self):
        with self._db(write=True) as conn:
            self._prune(conn)
            self._qwen_inputs.prune(conn, self.clock() - TTL)

    def stats(self):
        now = self.clock()
        start = datetime.fromtimestamp(now, self.zone).replace(hour=0, minute=0, second=0, microsecond=0)
        with self._db() as conn:
            archived = relay_correction.VISIBLE_ARCHIVE
            result = dict(conn.execute(
                f"""SELECT count(*) FILTER (WHERE NOT {archived}) AS count,
                    count(*) FILTER (WHERE {archived}) AS archived_count,
                    coalesce(sum(i.size) FILTER (WHERE NOT {archived}),0) AS bytes,
                    count(*) FILTER (WHERE NOT {archived} AND i.collected>=?) AS today_collected
                    FROM items i {relay_correction.ITEM_JOIN}
                    WHERE i.kind IN ('image','forward') AND (i.at>? OR i.archived=1)""",
                (start.timestamp(), self.owner, now - TTL),
            ).fetchone())
            return result | relay_prescreen_queue.counts(conn, now, self.owner)

    def _filters(self, gids, query, kind, since, *, library=False):
        cutoff = self.clock() - TTL
        age = "(i.at>? OR i.archived=1)" if library else "i.at>?"
        where, args = f" WHERE i.kind IN ('image','forward') AND {age} AND i.at>=?", [cutoff, since]
        if gids is not None:
            where += " AND i.gid IN (" + ",".join("?" for _ in gids) + ")"
            args.extend(str(gid) for gid in gids)
        if kind:
            where += " AND i.kind=?"
            args.append(kind)
        if query:
            where += """ AND (instr(lower(json_extract(i.payload,'$.name')),lower(?))
              OR json_extract(i.payload,'$.uid')=? OR i.mid=?
              OR EXISTS (SELECT 1 FROM json_each(i.payload,'$.nodes') n
                         WHERE instr(lower(json_extract(n.value,'$.text')),lower(?))))"""
            args += [query] * 4
        return where, args

    def list(self, gid=None, *, query="", kind="", offset=0, limit=40, since=0):
        where, args = self._filters(None if gid is None else [gid], query, kind, since)
        with self._db() as conn:
            total = conn.execute("SELECT count(*) FROM items i" + where, args).fetchone()[0]
            rows = conn.execute(
                _SELECT + where + " ORDER BY i.at DESC,i.collected DESC,i.rowid DESC LIMIT ? OFFSET ?",
                [*args, max(0, limit), max(0, offset)],
            )
            return [_item(row, self.clock()) for row in rows], total

    def review_items(
        self,
        gids,
        *,
        query="",
        kind="",
        offset=0,
        limit=40,
        sort="recent",
        category="",
        review_status="",
        intake_model="",
        intake_origin="",
        outbound_model="",
        intake_min=None,
        intake_max=None,
        outbound_min=None,
        outbound_max=None,
        manual_status="",
        divergence="",
        queue_status="",
        queue_statuses=None,
        context_only=False,
        excluded_only=False,
        failed_only=False,
        archived_only=False,
        sent_ids=None,
        delivery_status="",
    ):
        """Only the owner library may join review/V2 metadata. Keep get/list isolated."""
        if not gids:
            return [], 0, 0
        where, args = self._filters(tuple(gids), query, kind, 0, library=True)
        where += f" AND {relay_correction.VISIBLE_ARCHIVE}=?"
        args.append(int(archived_only))
        # Keep SQL clean with correlated subqueries for latest intake, outbound, manual feedback & job.
        intake_id_sql = (
            "(SELECT a.id FROM relay_assessments a WHERE a.item_id=i.id AND a.owner=? "
            "AND a.stage IN ('intake','legacy') ORDER BY (a.status IN ('completed','legacy') AND a.score IS NOT NULL) DESC, "
            "(a.stage='intake') DESC, a.created_at DESC, a.rowid DESC LIMIT 1)"
        )
        outbound_id_sql = (
            "(SELECT a.id FROM relay_assessments a WHERE a.item_id=i.id AND a.owner=? "
            "AND a.stage='outbound' ORDER BY (a.status='completed' AND a.score IS NOT NULL) DESC, "
            "a.created_at DESC, a.rowid DESC LIMIT 1)"
        )
        def last_error(rating, stage):
            return (
                "(SELECT CASE WHEN la.status IN ('failed','unavailable','invalid_output') "
                "THEN coalesce(nullif(la.error,''),la.status) ELSE '' END FROM relay_assessments la "
                f"WHERE la.owner={rating}.owner AND la.item_id=i.id AND la.stage='{stage}' "
                "ORDER BY la.created_at DESC,la.rowid DESC LIMIT 1)"
            )
        intake_error = last_error("ia", "intake")
        outbound_error = last_error("oa", "outbound")
        manual_score_sql = (
            "(SELECT f.manual_score FROM relay_feedback f WHERE f.item_id=i.id AND f.owner=? "
            "AND f.active=1 AND f.manual_score IS NOT NULL ORDER BY f.updated_at DESC, f.rowid DESC LIMIT 1)"
        )
        job_id_sql = (
            "(SELECT j.id FROM relay_evaluation_jobs j WHERE j.item_id=i.id AND j.owner=? "
            "ORDER BY j.updated_at DESC, j.rowid DESC LIMIT 1)"
        )
        join = (
            " LEFT JOIN reviews r ON r.item_id=i.id AND r.owner=?"
            f" LEFT JOIN relay_assessments ia ON ia.id={intake_id_sql}"
            f" LEFT JOIN relay_assessments oa ON oa.id={outbound_id_sql}"
            f" LEFT JOIN relay_evaluation_jobs lj ON lj.id={job_id_sql}"
            " LEFT JOIN relay_feedback cf ON cf.id=(SELECT f.id FROM relay_feedback f "
            "WHERE f.owner=? AND f.item_id=i.id AND f.signal='wrong_category' AND f.active=1 "
            "ORDER BY f.updated_at DESC,f.rowid DESC LIMIT 1)"
        )
        join += relay_correction.ITEM_JOIN
        args = [self.owner] * 6 + args
        ci = ("CASE WHEN ia.status IN ('completed','legacy') THEN ia.category "
              "WHEN json_extract(r.body,'$.status')='scored' THEN json_extract(r.body,'$.category') END")
        co = "CASE WHEN oa.status='completed' THEN oa.category END"
        category_expr = (
            "CASE rx.decision WHEN 'fun' THEN '屎' WHEN 'art' THEN '涩图' WHEN 'reaction' THEN '' "
            f"ELSE relay_label({ci},{co},cf.corrected_category) END"
        )
        status_expr = (
            f"relay_status({ci},ia.review_status,{co},oa.review_status,"
            "CASE WHEN json_extract(r.body,'$.status')='scored' THEN json_extract(r.body,'$.category') "
            "WHEN ia.stage='legacy' AND ia.status='legacy' THEN ia.category END,"
            "json_extract(r.body,'$.review_status'))"
        )
        status_expr = (
            "CASE WHEN lj.status='missing_context' OR json_extract(i.payload,'$.purpose_gate')='disputed' "
            f"THEN 'pending' ELSE {status_expr} END"
        )
        if review_status:
            where += f" AND {status_expr}=?"
            args.append(review_status)
        if category in ALL_CATEGORIES:
            where += f" AND {category_expr}=?"
            args.append(category)
        elif category:
            where += (
                " AND (json_extract(r.body,'$.category')=? OR ia.category=? OR ia.primary_category=? "
                "OR oa.category=? OR oa.primary_category=?)"
            )
            args.extend([category] * 5)
        if intake_origin:
            where += " AND ia.origin=?"
            args.append(intake_origin)
        if intake_model:
            where += " AND ia.model=?"
            args.append(intake_model)
        if outbound_model:
            where += " AND oa.model=?"
            args.append(outbound_model)
        intake_score_expr = "coalesce(ia.score, json_extract(r.body,'$.score'))"
        if intake_min is not None:
            where += f" AND {intake_score_expr}>=?"
            args.append(int(intake_min))
        if intake_max is not None:
            where += f" AND {intake_score_expr}<=?"
            args.append(int(intake_max))
        if outbound_min is not None:
            where += " AND oa.score>=?"
            args.append(int(outbound_min))
        if outbound_max is not None:
            where += " AND oa.score<=?"
            args.append(int(outbound_max))
        if manual_status == "scored":
            where += (
                " AND EXISTS (SELECT 1 FROM relay_feedback f WHERE f.item_id=i.id AND f.owner=? "
                "AND f.active=1 AND f.manual_score IS NOT NULL)"
            )
            args.append(self.owner)
        elif manual_status == "unscored":
            where += (
                " AND NOT EXISTS (SELECT 1 FROM relay_feedback f WHERE f.item_id=i.id AND f.owner=? "
                "AND f.active=1 AND f.manual_score IS NOT NULL)"
            )
            args.append(self.owner)
        if divergence or outbound_min is not None or outbound_max is not None:
            where += f" AND {status_expr}!='pending'"
        if divergence == "high":
            where += " AND ia.score IS NOT NULL AND oa.score IS NOT NULL AND abs(ia.score-oa.score)>=20"
        elif divergence == "qwen_high":
            where += " AND ia.model='qwen' AND oa.model='gpt' AND ia.score IS NOT NULL AND oa.score IS NOT NULL AND ia.score-oa.score>=15"
        elif divergence == "gpt_high":
            where += " AND ia.model='qwen' AND oa.model='gpt' AND ia.score IS NOT NULL AND oa.score IS NOT NULL AND oa.score-ia.score>=15"
        queue_label = ("CASE WHEN i.archived=1 AND i.archive_reason='reaction' "
                       "AND lj.status='category_mismatch' THEN 'archived' ELSE lj.status END")
        if queue_status:
            where += f" AND {queue_label}=?"
            args.append(queue_status)
        if queue_statuses:
            qlist = [str(s) for s in queue_statuses if s]
            if qlist:
                ph_q = ",".join("?" for _ in qlist)
                where += f" AND {queue_label} IN ({ph_q})"
                args.extend(qlist)
        if context_only:
            where += " AND (ia.context_required=1 OR a.expires IS NOT NULL)"
        if excluded_only:
            where += " AND i.excluded=1"
        if failed_only:
            where += (
                f" AND ({intake_error}!='' OR {outbound_error}!='' OR ia.status IN ('failed','unavailable','invalid_output') "
                "OR oa.status IN ('failed','unavailable','invalid_output') "
                "OR lj.status IN ('model_unavailable','waiting_vision','delivery_failed','delivery_uncertain','missing_context') "
                "OR json_extract(r.body,'$.status')='unavailable')"
            )
        if delivery_status in ("sent", "unsent") and sent_ids is not None:
            if delivery_status == "sent":
                if not sent_ids:
                    return [], 0, 0
                where += " AND i.id IN (" + ",".join("?" for _ in sent_ids) + ")"
                args.extend(sent_ids)
            elif sent_ids:
                where += " AND i.id NOT IN (" + ",".join("?" for _ in sent_ids) + ")"
                args.extend(sent_ids)

        score = "json_extract(r.body,'$.score')"
        v2_score = intake_score_expr
        comparable = f"CASE WHEN {status_expr}!='pending' THEN oa.score END"
        div_expr = f"abs(ia.score-({comparable}))"
        order_map = {
            "recent": "",
            "score_desc": f"{v2_score} DESC NULLS LAST,",
            "score_asc": f"{v2_score} ASC NULLS LAST,",
            "intake_desc": "ia.score DESC NULLS LAST,",
            "outbound_desc": f"{comparable} DESC NULLS LAST,",
            "manual_desc": "manual_score DESC NULLS LAST,",
            "divergence_desc": f"{div_expr} DESC NULLS LAST,",
        }
        order = order_map[sort]
        with self._db() as conn:
            relay_labels.register_filters(conn)
            total, reviewed = conn.execute(
                f"SELECT count(*), count(coalesce({score}, CASE WHEN ia.status='completed' THEN ia.score END)) "
                "FROM items i LEFT JOIN attachments a ON a.item_id=i.id"
                + join
                + where,
                args,
            ).fetchone()
            rows = conn.execute(
                "SELECT i.payload,i.scoring_version,i.excluded,i.archived,i.archive_reason,a.expires,a.body AS related,r.body AS review,"
                f"{intake_error} AS ia_last_error, {outbound_error} AS oa_last_error,"
                "ia.cached_from AS ia_cache,ia.origin AS ia_origin,ia.preference_used AS ia_pref,"
                "oa.cached_from AS oa_cache,oa.origin AS oa_origin,oa.preference_used AS oa_pref,"
                "ia.id AS ia_id,ia.stage AS ia_stage,ia.model AS ia_model,ia.model_version AS ia_mv,"
                "ia.prompt_version AS ia_pv,ia.category AS ia_cat,ia.primary_category AS ia_pcat,"
                "ia.share_score AS ia_share,ia.samples AS ia_samples,oa.samples AS oa_samples,"
                "ia.review_status AS ia_review,ia.is_portrait AS ia_portrait,ia.is_reaction AS ia_reaction,"
                "oa.review_status AS oa_review,oa.is_portrait AS oa_portrait,oa.is_reaction AS oa_reaction,"
                f"{category_expr} AS display_category, {status_expr} AS review_status,"
                "rx.decision AS correction, rx.created_at AS corrected_at,"
                "ia.description AS ia_desc,ia.humor_score AS ia_humor,ia.art_score AS ia_art,"
                "ia.quality_score AS ia_qual,ia.score AS ia_score,ia.context_required AS ia_ctx,"
                "ia.context_reason AS ia_ctx_reason,ia.tags AS ia_tags,ia.reason AS ia_reason,"
                "ia.confidence AS ia_conf,ia.status AS ia_status,ia.error AS ia_err,"
                "ia.views AS ia_views,ia.legacy AS ia_legacy,ia.created_at AS ia_at,"
                "oa.id AS oa_id,oa.model AS oa_model,oa.model_version AS oa_mv,"
                "oa.prompt_version AS oa_pv,oa.category AS oa_cat,oa.primary_category AS oa_pcat,"
                "oa.score AS oa_score,oa.recommend AS oa_rec,oa.reason AS oa_reason,"
                "oa.confidence AS oa_conf,oa.status AS oa_status,oa.error AS oa_err,"
                "oa.views AS oa_views,oa.created_at AS oa_at,"
                "lj.id AS job_id,lj.paused AS job_paused,lj.lease_until AS job_lease,"
                "lj.last_error_code AS job_code,lj.status AS job_status,lj.stage AS job_stage,lj.skip_reason AS job_skip,"
                "lj.error AS job_err,lj.attempts AS job_attempts,lj.next_attempt_at AS job_next,"
                f"{manual_score_sql} AS manual_score "
                "FROM items i LEFT JOIN attachments a ON a.item_id=i.id"
                + join
                + where
                + f" ORDER BY {order}i.at DESC,i.collected DESC,i.rowid DESC LIMIT ? OFFSET ?",
                [self.owner, *args, max(0, limit), max(0, offset)],
            ).fetchall()
            item_ids = [json.loads(r["payload"])["id"] for r in rows]
            fb_map = {}
            if item_ids:
                ph = ",".join("?" for _ in item_ids)
                for fb in conn.execute(
                    f"SELECT * FROM relay_feedback WHERE owner=? AND active=1 AND item_id IN ({ph}) "
                    "ORDER BY updated_at ASC, rowid ASC",
                    (self.owner, *item_ids),
                ):
                    fb_map.setdefault(fb["item_id"], []).append(
                        {
                            "id": fb["id"],
                            "signal": fb["signal"],
                            "corrected_category": fb["corrected_category"],
                            "manual_score": fb["manual_score"],
                            "note": fb["note"],
                            "updated_at": fb["updated_at"],
                        }
                    )
            items = []
            for row in rows:
                item = _item(row, self.clock())
                relay_correction.annotate(item, row)
                if row["review"]:
                    item["review"] = json.loads(row["review"])
                if row["ia_id"]:
                    item["intake"] = {
                        "id": row["ia_id"],
                        "last_error": row["ia_last_error"] or "",
                        "cached_from": row["ia_cache"],
                        "origin": row["ia_origin"],
                        "preference_used": bool(row["ia_pref"]),
                        "stage": row["ia_stage"],
                        "model": row["ia_model"],
                        "model_version": row["ia_mv"],
                        "prompt_version": row["ia_pv"],
                        "category": row["ia_cat"],
                        "review_status": row["ia_review"],
                        "is_portrait": bool(row["ia_portrait"]),
                        "is_reaction": bool(row["ia_reaction"]),
                        "primary_category": row["ia_pcat"],
                        "description": row["ia_desc"],
                        "share_score": row["ia_share"],
                        "samples": json.loads(row["ia_samples"]),
                        "humor_score": row["ia_humor"],
                        "art_score": row["ia_art"],
                        "quality_score": row["ia_qual"],
                        "score": row["ia_score"],
                        "context_required": bool(row["ia_ctx"]),
                        "context_reason": row["ia_ctx_reason"],
                        "tags": json.loads(row["ia_tags"] or "[]"),
                        "reason": row["ia_reason"],
                        "confidence": row["ia_conf"],
                        "status": row["ia_status"],
                        "error": row["ia_err"],
                        "views": row["ia_views"],
                        "legacy": bool(row["ia_legacy"]) or row["ia_pv"] in ("relay-v2.0", "relay-v2.1"),
                        "at": row["ia_at"],
                    }
                if row["oa_id"]:
                    item["outbound"] = {
                        "id": row["oa_id"],
                        "last_error": row["oa_last_error"] or "",
                        "cached_from": row["oa_cache"],
                        "origin": row["oa_origin"],
                        "preference_used": bool(row["oa_pref"]),
                        "stage": "outbound",
                        "model": row["oa_model"],
                        "model_version": row["oa_mv"],
                        "prompt_version": row["oa_pv"],
                        "category": row["oa_cat"],
                        "review_status": row["oa_review"],
                        "is_portrait": bool(row["oa_portrait"]),
                        "is_reaction": bool(row["oa_reaction"]),
                        "primary_category": row["oa_pcat"],
                        "score": row["oa_score"],
                        "recommend": None if row["oa_rec"] is None else bool(row["oa_rec"]),
                        "reason": row["oa_reason"],
                        "confidence": row["oa_conf"],
                        "status": row["oa_status"],
                        "error": row["oa_err"],
                        "views": row["oa_views"],
                        "samples": json.loads(row["oa_samples"]),
                        "legacy": row["oa_pv"] in ("relay-v2.0", "relay-v2.1"),
                        "at": row["oa_at"],
                    }
                for stage in ("intake", "outbound"):
                    if stage in item:
                        item[stage]["reaction_check"] = item[stage]["samples"].get("reaction_check", "")
                if row["ia_id"] or row["oa_id"] or row["review"] or row["display_category"]:
                    info = relay_labels.annotations(item.get("intake"), item.get("outbound"), item.get("review"))
                    item.update(info, display_category=row["display_category"], review_status=row["review_status"])
                if item.get("purpose_gate") == "disputed":
                    item.update(review_status="pending", review_reason="表情用途预检有分歧，待核")
                if row["review_status"] != "pending" and row["ia_score"] is not None and row["oa_score"] is not None:
                    item["divergence"] = row["oa_score"] - row["ia_score"]
                if row["manual_score"] is not None:
                    item["manual_score"] = row["manual_score"]
                if row["job_status"]:
                    item["queue"] = {
                        "id": row["job_id"],
                        "paused": bool(row["job_paused"]),
                        "lease_until": row["job_lease"],
                        "last_error_code": row["job_code"],
                        "status": row["job_status"],
                        "stage": row["job_stage"],
                        "skip_reason": row["job_skip"],
                        "error": row["job_err"],
                        "attempts": row["job_attempts"],
                        "next_attempt_at": row["job_next"],
                    }
                if item["id"] in fb_map:
                    item["feedback"] = fb_map[item["id"]]
                if sent_ids is not None:
                    item["sent"] = item["id"] in sent_ids
                items.append(item)
            return items, total, reviewed

    # ----- Relay V2 persistence methods -----

    def save_assessment(self, item_id, gid, assessment, *, allowed=None, cache_key="", rule_id="", config_version=1, context_fp="", views=0, input_tokens=None, output_tokens=None, ms=None, allow_excluded=False, origin=None, preference_used=False, job=None):
        """Persist a single V2 intake/outbound/compare/failure assessment."""
        if not self.owner:
            return None
        aid = secrets.token_hex(10)
        now = float(assessment.get("at") or self.clock())
        stage = assessment.get("stage", "intake")
        status = assessment.get("status", "completed")
        tags = json.dumps(assessment.get("tags", []), ensure_ascii=False, separators=(",", ":"))
        needs_context = bool(assessment.get("context_required")) or (
            CATEGORY_TO_PRIMARY.get(assessment.get("category")) in CONTEXT_PRIMARIES
        )
        rec = assessment.get("recommend")
        rec_int = None if rec is None else int(bool(rec))
        with self._db(write=True) as conn:
            if job and not conn.execute(
                """SELECT 1 FROM relay_evaluation_jobs
                   WHERE id=? AND owner=? AND item_id=? AND cancel_generation=? AND paused=0
                     AND lease_owner!='' AND lease_until>? AND status NOT IN ('cancelled','excluded','revoked')""",
                (job["id"], self.owner, item_id, job["cancel_generation"], self.clock()),
            ).fetchone():
                return None
            if allowed and not allowed():
                return None
            row = conn.execute(
                "SELECT id,gid,excluded,at,payload FROM items WHERE id=? AND gid=? AND at>?",
                (item_id, str(gid), self.clock() - TTL),
            ).fetchone()
            if not row:
                return None
            if row["excluded"] and status == "completed" and not allow_excluded:
                return None
            if origin is None:
                origin = relay_ratings.origin(job or {"rule_id": rule_id}, json.loads(row["payload"]))
            conn.execute(
                """INSERT INTO relay_assessments(
                    id,item_id,owner,gid,stage,rule_id,model,model_version,prompt_version,cache_key,
                    category,primary_category,description,humor_score,art_score,quality_score,score,
                    recommend,context_required,context_reason,context_fp,tags,reason,confidence,
                    status,error,views,input_tokens,output_tokens,ms,config_version,legacy,created_at,origin,preference_used,share_score,samples,
                    review_status,is_portrait,is_reaction
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?)""",
                (
                    aid, item_id, self.owner, str(gid), stage, str(rule_id or ""),
                    str(assessment.get("model") or ""), str(assessment.get("model_version") or ""),
                    str(assessment.get("prompt_version") or PROMPT_VERSION), str(cache_key or ""),
                    str(assessment.get("category") or ""), str(assessment.get("primary_category") or ""),
                    str(assessment.get("description") or "")[:150],
                    assessment.get("humor_score", assessment.get("share_score")), assessment.get("art_score"),
                    assessment.get("quality_score"), assessment.get("score"),
                    rec_int, int(needs_context),
                    str(assessment.get("context_reason") or "")[:100], str(context_fp or ""),
                    tags, str(assessment.get("reason") or "")[:100],
                    assessment.get("confidence"), status,
                    str(assessment.get("error") or "")[:200],
                    int(views or 0), input_tokens, output_tokens, ms,
                    int(config_version or 1), now, origin, int(bool(preference_used)), assessment.get("share_score"),
                    json.dumps(assessment.get("samples") or {}, separators=(",", ":")),
                    assessment.get("review_status", ""), int(bool(assessment.get("is_portrait"))),
                    int(bool(assessment.get("is_reaction"))),
                ),
            )
            # A manual review is a separate assessment for the library, never
            # a change to the owner's feedback or to live delivery requirements.
            if status == "completed" and origin != "manual":
                relay_ratings.hydrate_feedback(conn, self.owner, item_id)
                if needs_context:
                    relay_ratings.require_context(conn, item_id)
            if allowed and not allowed():
                conn.rollback()
                return None
            return aid

    def reuse_assessment(self, job, cache_key, config_version):
        if not self.owner or not cache_key:
            return None
        with self._db(write=True) as conn:
            now = self.clock()
            row = relay_ratings.reuse(conn, job, cache_key, self.owner, now, now - TTL, config_version)
            return self._assessment_dict(row) if row else None

    def lookup_assessment_cache(self, cache_key, *, gid=None):
        """Return a completed cached assessment matching cache_key within this owner & gid scope."""
        if not self.owner or not cache_key:
            return None
        sql = (
            "SELECT a.* FROM relay_assessments a JOIN items i ON i.id=a.item_id AND i.gid=a.gid "
            "WHERE a.owner=? AND a.cache_key=? AND a.status='completed' AND a.score IS NOT NULL AND a.cached_from='' AND i.excluded=0 AND i.at>? "
            "AND a.rule_id NOT LIKE 'manual:%' AND a.origin NOT IN ('manual','repair')"
            + relay_correction.CACHE_SCOPE
        )
        args = [self.owner, cache_key, self.clock() - TTL]
        if gid is not None:
            sql += " AND a.gid=?"
            args.append(str(gid))
        sql += " ORDER BY a.created_at DESC, a.rowid DESC LIMIT 1"
        with self._db() as conn:
            row = conn.execute(sql, args).fetchone()
            return self._assessment_dict(row) if row else None

    def allows_selection(self, item_id, rule=None):
        """Check holds again before selection, approval and final dispatch.

        A manual or repaired record never grants (or alters) live permission.
        A direct owner send additionally respects holds visible in the library.
        The caller must still check authorization, approval, time, score and target.
        """
        if not self.owner:
            return True
        rid = (rule or {}).get("id", "")
        with self._db() as conn:
            item = conn.execute(
                f"""SELECT i.archived,rx.decision,{relay_correction.EXACT_DECISION} AS exact,
                           json_extract(i.payload,'$.purpose_gate') AS gate
                    FROM items i {relay_correction.ITEM_JOIN} WHERE i.id=?""",
                (self.owner, self.owner, item_id),
            ).fetchone()
            if (not item or item["archived"] or item["decision"] or item["exact"] == "reaction"
                    or item["gate"] == "disputed"):
                return False
            if rule and item["exact"] and item["exact"] != rule.get("lane", "fun"):
                return False
            # The purpose of an item does not vary per destination. A
            # disagreement must stop any other target still awaiting delivery.
            if rid and conn.execute(
                """SELECT 1 FROM relay_assessments a
                   WHERE a.owner=? AND a.item_id=? AND a.stage='outbound' AND a.status='completed'
                     AND a.origin NOT IN ('manual','repair') AND a.rule_id NOT LIKE 'manual:%'
                     AND json_extract(a.samples,'$.reaction_check') IN ('disputed','unavailable')
                     AND a.id=(SELECT b.id FROM relay_assessments b
                               WHERE b.owner=a.owner AND b.item_id=a.item_id AND b.stage=a.stage
                                 AND b.rule_id=a.rule_id AND b.status='completed'
                                 AND b.origin NOT IN ('manual','repair')
                               ORDER BY b.created_at DESC,b.rowid DESC LIMIT 1)
                   LIMIT 1""",
                (self.owner, item_id),
            ).fetchone():
                return False
            records = conn.execute(
                """SELECT stage,rule_id,category,context_required,is_portrait,is_reaction,review_status,origin
                   FROM relay_assessments WHERE owner=? AND item_id=? AND status IN ('completed','legacy')
                   AND stage IN ('intake','outbound','legacy') AND origin!='repair'
                   AND (?='' OR (origin!='manual' AND rule_id NOT LIKE 'manual:%' AND rule_id IN ('',?)))
                   ORDER BY created_at DESC,rowid DESC""",
                (self.owner, item_id, rid, rid),
            ).fetchall()
            private = conn.execute("SELECT body FROM reviews WHERE owner=? AND item_id=?",
                                   (self.owner, item_id)).fetchone()
        latest = {}
        for row in records:
            latest.setdefault((row["stage"], row["rule_id"]), dict(row))
        if private:
            review = json.loads(private["body"])
            if review.get("status") == "scored":
                if review_status_for(review):
                    return False
                latest["legacy", ""] = review
        if rule and ("intake", "") not in latest and any(
            a["stage"] == "outbound" and a["category"] in ALL_CATEGORIES
            for a in latest.values() if "stage" in a
        ):
            # Stage 2 gets its label from the rule. It cannot prove that a
            # matching intake existed, even if the model returned a high score.
            return False
        if ("intake", "") in latest and not review_status_for(latest.get(("legacy", ""))):
            latest.pop(("legacy", ""), None)
        if item["exact"]:
            intake = latest.get(("intake", "")) or latest.get(("legacy", ""))
            if not intake or display_category(intake.get("category")) != LANE_CATEGORY[item["exact"]]:
                return False
        for assessment in latest.values():
            if review_status_for(assessment) or assessment.get("is_reaction"):
                return False
            if rule and assessment.get("category") and not assessment_matches(
                assessment, rule, context_required=bool(assessment.get("context_required"))
            ):
                return False
        return True

    def delivery_categories(self, item_ids):
        """Select the least revealing manual preview when labels disagree.

        A label may restrict the projection to pictures. It can never grant
        permission to send. Shadow comparisons are kept in separate tables.
        """
        result = dict.fromkeys(item_ids, "")
        if not result or not self.owner:
            return result
        marks = ",".join("?" for _ in result)
        with self._db() as conn:
            rows = conn.execute(
                f"""SELECT item_id,category FROM relay_assessments
                    WHERE owner=? AND item_id IN ({marks}) AND origin!='repair'
                    AND status IN ('completed','legacy') AND stage IN ('intake','legacy','outbound')
                    UNION ALL SELECT item_id, corrected_category FROM relay_feedback
                    WHERE owner=? AND item_id IN ({marks}) AND active=1 AND signal='wrong_category'
                    UNION ALL SELECT item_id, json_extract(body,'$.category') FROM reviews
                    WHERE owner=? AND item_id IN ({marks}) AND json_valid(body)
                    AND json_extract(body,'$.status')='scored'""",
                (self.owner, *result) * 3,
            )
            for key, label in rows:
                mapped = display_category(label)
                if mapped and (not result[key] or mapped == ART):
                    result[key] = mapped
        return result

    def delivery_category(self, item_id):
        return self.delivery_categories([item_id])[item_id]

    def latest_assessment(self, item_id, stage="intake", *, rule_id=None, valid_only=False):
        if not self.owner:
            return None
        sql = "SELECT * FROM relay_assessments WHERE owner=? AND item_id=? AND stage=?"
        args = [self.owner, item_id, stage]
        if valid_only:
            sql += " AND status='completed' AND score IS NOT NULL"
        else:
            # Library-only records are not automatic approvals.
            sql += " AND origin!='repair'"
            if rule_id is not None and not str(rule_id).startswith('manual:'):
                sql += " AND origin!='manual'"
        if rule_id is not None:
            sql += " AND rule_id=?"
            args.append(str(rule_id))
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT 1"
        with self._db() as conn:
            row = conn.execute(sql, args).fetchone()
            return self._assessment_dict(row) if row else None

    @staticmethod
    def _assessment_dict(row):
        samples = json.loads(row["samples"])
        return {
            "id": row["id"],
            "item_id": row["item_id"],
            "gid": row["gid"],
            "stage": row["stage"],
            "rule_id": row["rule_id"],
            "model": row["model"],
            "model_version": row["model_version"],
            "prompt_version": row["prompt_version"],
            "cache_key": row["cache_key"],
            "cached_from": row["cached_from"],
            "origin": row["origin"],
            "preference_used": bool(row["preference_used"]),
            "category": row["category"],
            "primary_category": row["primary_category"],
            "review_status": row["review_status"],
            "is_portrait": bool(row["is_portrait"]),
            "is_reaction": bool(row["is_reaction"]),
            "description": row["description"],
            "share_score": row["share_score"],
            "samples": samples,
            "reaction_check": samples.get("reaction_check", ""),
            "humor_score": row["humor_score"],
            "art_score": row["art_score"],
            "quality_score": row["quality_score"],
            "score": row["score"],
            "recommend": None if row["recommend"] is None else bool(row["recommend"]),
            "context_required": bool(row["context_required"]),
            "context_reason": row["context_reason"],
            "context_fp": row["context_fp"],
            "tags": json.loads(row["tags"] or "[]"),
            "reason": row["reason"],
            "confidence": row["confidence"],
            "status": row["status"],
            "error": row["error"],
            "views": row["views"],
            "input_tokens": row["input_tokens"],
            "output_tokens": row["output_tokens"],
            "ms": row["ms"],
            "config_version": row["config_version"],
            "legacy": bool(row["legacy"]) or row["prompt_version"] in ("relay-v2.0", "relay-v2.1"),
            "at": row["created_at"],
        }

    def enqueue_job(
        self,
        item_id,
        gid,
        stage,
        *,
        rule_id="",
        rule_rev=0,
        model="",
        status="pending_intake",
        max_attempts=3,
        config_version=1,
        context_required=False,
        priority_score=0,
        manual_boost=0,
        next_attempt_at=0.0,
        skip_reason="",
        priority_tier=None,
        source_kind=None,
        last_error_code="",
    ):
        if not self.owner:
            return None
        now = self.clock()
        rid = str(rule_id or "")
        if priority_tier is None:
            if rid.startswith("manual:") or manual_boost:
                priority_tier = PRIORITY_MANUAL
            elif source_kind == "history":
                priority_tier = PRIORITY_HISTORY
            elif source_kind == "retry":
                priority_tier = PRIORITY_RETRY
            else:
                priority_tier = PRIORITY_LIVE
        if source_kind is None:
            source_kind = (
                "manual" if priority_tier == PRIORITY_MANUAL
                else "history" if priority_tier == PRIORITY_HISTORY
                else "retry" if priority_tier == PRIORITY_RETRY
                else "live"
            )
        jid = secrets.token_hex(10)
        with self._db(write=True) as conn:
            is_manual_job = rid.startswith("manual:")
            if not conn.execute(
                "SELECT 1 FROM items WHERE id=? AND (at>? OR (archived=1 AND ?))",
                (item_id, now - TTL, int(is_manual_job)),
            ).fetchone():
                return None
            existing = conn.execute(
                "SELECT id,status FROM relay_evaluation_jobs WHERE owner=? AND item_id=? AND stage=? AND rule_id=?",
                (self.owner, item_id, stage, rid),
            ).fetchone()
            if existing:
                return existing["id"]
            conn.execute(
                """INSERT INTO relay_evaluation_jobs(
                    id,item_id,owner,gid,rule_id,rule_rev,stage,model,status,attempts,max_attempts,
                    next_attempt_at,lease_owner,lease_until,config_version,context_required,
                    priority_score,manual_boost,skip_reason,error,priority_tier,source_kind,
                    last_error_code,enqueued_at,created_at,updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,0,?,?,'',0,?,?,?,?,?,'',?,?,?,?,?,?)""",
                (
                    jid, item_id, self.owner, str(gid), rid, int(rule_rev or 0), stage,
                    str(model or ""), status, int(max_attempts), float(next_attempt_at or now),
                    int(config_version or 1), int(bool(context_required)),
                    int(priority_score or 0), int(manual_boost or 0), str(skip_reason or "")[:120],
                    int(priority_tier), str(source_kind)[:16], str(last_error_code or "")[:32],
                    now, now, now,
                ),
            )
            return jid

    def update_job(self, job_id, **fields):
        allowed_cols = {
            "model", "rule_rev", "status", "attempts", "max_attempts", "next_attempt_at",
            "lease_owner", "lease_until", "config_version", "context_required",
            "priority_score", "manual_boost", "skip_reason", "error",
            "cancel_generation", "batch_group", "batch_limit", "input_level", "split_depth", "truncation_count",
            "priority_tier", "source_kind", "last_error_code", "enqueued_at", "qwen_retry", "review_only",
        }
        updates = {k: v for k, v in fields.items() if k in allowed_cols}
        if not updates:
            return False
        updates["updated_at"] = self.clock()
        cols = ",".join(f"{k}=?" for k in updates)
        with self._db(write=True) as conn:
            return bool(
                conn.execute(
                    f"UPDATE relay_evaluation_jobs SET {cols} WHERE id=? AND owner=?",
                    (*updates.values(), job_id, self.owner),
                ).rowcount
            )

    def update_job_if_active(self, job_id, expected_generation, **fields):
        """Atomically update a job ONLY if not cancelled/excluded/revoked and generation matches."""
        allowed_cols = {
            "model", "rule_rev", "status", "attempts", "max_attempts", "next_attempt_at",
            "lease_owner", "lease_until", "config_version", "context_required",
            "priority_score", "manual_boost", "skip_reason", "error",
            "cancel_generation", "batch_group", "batch_limit", "input_level", "split_depth", "truncation_count",
            "priority_tier", "source_kind", "last_error_code", "enqueued_at", "qwen_retry", "review_only",
        }
        updates = {k: v for k, v in fields.items() if k in allowed_cols}
        if not updates:
            return False
        updates["updated_at"] = self.clock()
        cols = ",".join(f"{k}=?" for k in updates)
        with self._db(write=True) as conn:
            return bool(
                conn.execute(
                    f"UPDATE relay_evaluation_jobs SET {cols} "
                    "WHERE id=? AND owner=? "
                    "AND status NOT IN ('cancelled','excluded','revoked') "
                    "AND cancel_generation=? AND paused=0 AND (lease_owner='' OR lease_until>?)",
                    (*updates.values(), job_id, self.owner, int(expected_generation or 0), self.clock()),
                ).rowcount
            )

    def update_leased_job(self, job, **fields):
        return self.update_job_if_active(job["id"], job["cancel_generation"], **fields)

    @staticmethod
    def _runnable_predicate(stage, statuses, *, skip_qwen=False):
        ph = ",".join("?" for _ in statuses)
        where = f"WHERE owner=? AND stage=? AND status IN ({ph}) AND paused=0 "
        if stage in ("intake", "outbound"):
            where += "AND (status!='model_unavailable' OR (model='qwen' AND qwen_retry=1)) "
            if skip_qwen:
                where += "AND model!='qwen' "
        return where

    def lease_jobs(
        self,
        stage,
        statuses,
        *,
        limit=4,
        lease_owner="worker",
        lease_seconds=180,
        gid=None,
        model=None,
        last_gid="",
        prefer_history=False,
        exclude_history=False,
        allowed_gids=None,
        gpt_only_gids=None,
        skip_qwen=False,
    ):
        if allowed_gids is not None and not allowed_gids:
            return []
        now = self.clock()
        where = self._runnable_predicate(stage, statuses, skip_qwen=skip_qwen)
        where += "AND next_attempt_at<=? AND (lease_until<=? OR lease_owner='')"
        args = [self.owner, stage, *statuses, now, now]
        if exclude_history:
            where += f" AND priority_tier<{PRIORITY_HISTORY}"
        if allowed_gids is not None:
            g_ph = ",".join("?" for _ in allowed_gids)
            where += f" AND gid IN ({g_ph})"
            args.extend(str(g) for g in allowed_gids)
        if gpt_only_gids is not None:
            if gpt_only_gids:
                gg_ph = ",".join("?" for _ in gpt_only_gids)
                where += f" AND ((rule_id NOT LIKE 'manual:%' AND gid IN ({gg_ph})) OR (rule_id LIKE 'manual:%' AND model!='qwen'))"
                args.extend(str(g) for g in gpt_only_gids)
            else:
                where += " AND (rule_id LIKE 'manual:%' AND model!='qwen')"
        if gid is not None:
            where += " AND gid=?"
            args.append(str(gid))
        if model is not None:
            where += " AND model=?"
            args.append(model)
        # P2-2: Lightweight read-only short-circuit before opening any write transaction!
        with self._db() as rconn:
            if not rconn.execute(f"SELECT 1 FROM relay_evaluation_jobs {where} LIMIT 1", args).fetchone():
                return []
        with self._db(write=True) as conn:
            # Expire stale leases on items already past 72h TTL.
            conn.execute(
                "DELETE FROM relay_evaluation_jobs WHERE owner=? AND item_id IN (SELECT id FROM items WHERE at<=? AND archived=0)",
                (self.owner, now - TTL),
            )
            # Book the turn in the same transaction as the lease, including across restarts.
            tiers = {r[0] for r in conn.execute(
                f"SELECT DISTINCT priority_tier FROM relay_evaluation_jobs {where}", args
            )}
            if not tiers:
                return []
            scheduler = conn.execute(
                "SELECT * FROM relay_scheduler WHERE owner=? AND stage=?", (self.owner, stage)
            ).fetchone()
            live = scheduler["live_batches"] if scheduler else 0
            nonhistory = scheduler["nonhistory_batches"] if scheduler else 0
            groups = json.loads(scheduler["groups_json"]) if scheduler else {}
            if PRIORITY_MANUAL in tiers:
                chosen_tier = PRIORITY_MANUAL
            elif PRIORITY_RETRY in tiers and live >= 3:
                chosen_tier = PRIORITY_RETRY
            elif PRIORITY_HISTORY in tiers and (prefer_history or nonhistory >= 4):
                chosen_tier = PRIORITY_HISTORY
            else:
                chosen_tier = min(tiers)
            tier_where = f"{where} AND priority_tier=?"
            tier_args = [*args, chosen_tier]
            # Fair round-robin across source groups within the chosen tier!
            chosen_gid = str(gid) if gid is not None else ""
            if gid is None:
                last_gid = groups.get(str(chosen_tier), last_gid)
                gids_rows = [
                    r[0]
                    for r in conn.execute(
                        f"SELECT DISTINCT gid FROM relay_evaluation_jobs {tier_where} ORDER BY gid ASC",
                        tier_args,
                    ).fetchall()
                ]
                if not gids_rows:
                    return []
                if last_gid and len(gids_rows) > 1:
                    after = [g for g in gids_rows if g > str(last_gid)]
                    chosen_gid = after[0] if after else gids_rows[0]
                else:
                    chosen_gid = gids_rows[0]
            group_where = f"{tier_where} AND gid=?"
            group_args = [*tier_args, chosen_gid]
            # FIFO within priority tier (except split batches & manual boost go first).
            fetch_limit = max(1, limit) * 6
            rows = conn.execute(
                "SELECT *, COALESCE((SELECT json_extract(i.payload, '$.model_revision') FROM items i "
                "WHERE i.id=relay_evaluation_jobs.item_id),0) AS model_revision "
                f"FROM relay_evaluation_jobs {group_where} "
                "ORDER BY split_depth DESC, manual_boost DESC, created_at ASC, priority_score DESC LIMIT ?",
                (*group_args, fetch_limit),
            ).fetchall()
            if not rows:
                return []
            # All stages share the item's immutable revision, including new
            # follow-up jobs and retries after restart. Old payloads map to 0.
            rows = [r for r in rows if r["model_revision"] == rows[0]["model_revision"]]
            first_model = rows[0]["model"]
            first_rule = rows[0]["rule_id"]
            first_group = rows[0]["batch_group"] or ""
            first_limit = int(rows[0]["batch_limit"] or 0)
            if first_group:
                # Persisted split batch: NEVER re-merge with other groups or unsplit rows!
                rows = [r for r in rows if (r["batch_group"] or "") == first_group]
            else:
                rows = [
                    r for r in rows
                    if r["model"] == first_model
                    and (r["batch_group"] or "") == ""
                    and r["rule_id"] == first_rule
                ]
            cap = min(max(1, limit), first_limit) if first_limit > 0 else max(1, limit)
            unique_rows, seen_ids = [], set()
            for r in rows:
                if r["item_id"] in seen_ids:
                    continue
                seen_ids.add(r["item_id"])
                unique_rows.append(r)
                if len(unique_rows) >= cap:
                    break
            rows = unique_rows
            until = now + lease_seconds
            ids_ = [r["id"] for r in rows]
            # Each acquisition gets a fresh generation. A late response from an expired
            # lease cannot commit after another process takes over, even with the same name.
            conn.execute(
                "UPDATE relay_evaluation_jobs SET lease_owner=?, lease_until=?, updated_at=?, "
                "cancel_generation=cancel_generation+1 "
                f"WHERE owner=? AND id IN ({','.join('?' for _ in ids_)})",
                (lease_owner, until, now, self.owner, *ids_),
            )
            groups[str(chosen_tier)] = chosen_gid
            if PRIORITY_RETRY not in tiers or chosen_tier == PRIORITY_RETRY:
                live = 0
            elif chosen_tier == PRIORITY_LIVE:
                live = min(3, live + 1)
            if PRIORITY_HISTORY not in tiers or chosen_tier == PRIORITY_HISTORY:
                nonhistory = 0
            else:
                nonhistory = min(4, nonhistory + 1)
            conn.execute(
                "INSERT OR REPLACE INTO relay_scheduler VALUES(?,?,?,?,?)",
                (self.owner, stage, live, nonhistory, json.dumps(groups)),
            )
            return [dict(r, lease_owner=lease_owner, lease_until=until,
                         cancel_generation=r["cancel_generation"] + 1) for r in rows]

    def next_runnable_time(self, stage, statuses, *, exclude_history=False, allowed_gids=None, gpt_only_gids=None, skip_qwen=False):
        """Read-only earliest next_attempt_at for waiting jobs (zero writes when idle)."""
        if not self.owner or not statuses:
            return None
        if allowed_gids is not None and not allowed_gids:
            return None
        now = self.clock()
        where = self._runnable_predicate(stage, statuses, skip_qwen=skip_qwen)
        where += "AND (lease_until<=? OR lease_owner='')"
        args = [self.owner, stage, *statuses, now]
        if exclude_history:
            where += f" AND priority_tier<{PRIORITY_HISTORY}"
        if allowed_gids is not None:
            g_ph = ",".join("?" for _ in allowed_gids)
            where += f" AND gid IN ({g_ph})"
            args.extend(str(g) for g in allowed_gids)
        if gpt_only_gids is not None:
            if gpt_only_gids:
                gg_ph = ",".join("?" for _ in gpt_only_gids)
                where += f" AND ((rule_id NOT LIKE 'manual:%' AND gid IN ({gg_ph})) OR (rule_id LIKE 'manual:%' AND model!='qwen'))"
                args.extend(str(g) for g in gpt_only_gids)
            else:
                where += " AND (rule_id LIKE 'manual:%' AND model!='qwen')"
        with self._db() as conn:
            row = conn.execute(
                f"SELECT min(next_attempt_at) FROM relay_evaluation_jobs {where}",
                args,
            ).fetchone()
            return float(row[0]) if row and row[0] is not None else None

    def count_runnable_by_tier(self, stage, statuses, *, gid=None, exclude_history=False, allowed_gids=None, gpt_only_gids=None):
        if not self.owner or not statuses:
            return {0: 0, 1: 0, 2: 0, 3: 0, "total": 0}
        if allowed_gids is not None and not allowed_gids:
            return {0: 0, 1: 0, 2: 0, 3: 0, "total": 0}
        now = self.clock()
        where = self._runnable_predicate(stage, statuses)
        where += "AND next_attempt_at<=? AND (lease_until<=? OR lease_owner='')"
        args = [self.owner, stage, *statuses, now, now]
        if exclude_history:
            where += f" AND priority_tier<{PRIORITY_HISTORY}"
        if allowed_gids is not None:
            g_ph = ",".join("?" for _ in allowed_gids)
            where += f" AND gid IN ({g_ph})"
            args.extend(str(g) for g in allowed_gids)
        if gpt_only_gids is not None:
            if gpt_only_gids:
                gg_ph = ",".join("?" for _ in gpt_only_gids)
                where += f" AND ((rule_id NOT LIKE 'manual:%' AND gid IN ({gg_ph})) OR (rule_id LIKE 'manual:%' AND model!='qwen'))"
                args.extend(str(g) for g in gpt_only_gids)
            else:
                where += " AND (rule_id LIKE 'manual:%' AND model!='qwen')"
        if gid is not None:
            where += " AND gid=?"
            args.append(str(gid))
        out = {0: 0, 1: 0, 2: 0, 3: 0, "total": 0}
        with self._db() as conn:
            for tier, cnt in conn.execute(
                f"SELECT priority_tier, count(*) FROM relay_evaluation_jobs {where} GROUP BY priority_tier",
                args,
            ).fetchall():
                t = int(tier if tier is not None else 1)
                if t in out:
                    out[t] = int(cnt)
                out["total"] += int(cnt)
        return out

    def migrate_redundant_history_intake_jobs(self):
        """Idempotently clean ONLY Class-1 redundant auto-migrated intake jobs (Part C 5.1).

        Preserves:
        - Owner-initiated manual rescore jobs (rule_id LIKE 'manual:%', source_kind='manual', priority_tier=0)
        - Real unscored items (no scored V1 review and no completed/legacy assessment)
        - In-flight leased jobs (lease_owner!='' AND lease_until>now)
        Never deletes items, images, reviews, or assessments!
        """
        if not self.owner:
            return 0
        now = self.clock()
        with self._db(write=True) as conn:
            cur = conn.execute(
                """DELETE FROM relay_evaluation_jobs
                   WHERE owner=? AND stage='intake' AND rule_id=''
                     AND source_kind!='manual' AND priority_tier!=0
                     AND status IN ('pending_intake','waiting_intake_quota','waiting_quota','waiting_vision','model_unavailable')
                     AND (lease_owner='' OR lease_until<=?)
                     AND (
                         EXISTS (
                             SELECT 1 FROM relay_assessments a
                             WHERE a.owner=relay_evaluation_jobs.owner
                               AND a.item_id=relay_evaluation_jobs.item_id
                               AND a.stage IN ('intake','legacy')
                               AND a.status IN ('completed','legacy')
                         )
                         OR EXISTS (
                             SELECT 1 FROM reviews r
                             WHERE r.owner=relay_evaluation_jobs.owner
                               AND r.item_id=relay_evaluation_jobs.item_id
                               AND json_extract(r.body,'$.status')='scored'
                         )
                     )""",
                (self.owner, now),
            )
            return int(cur.rowcount or 0)

    def seed_untracked_batch(
        self,
        gids,
        *,
        model="qwen",
        config_version=1,
        limit=200,
        min_at=0.0,
        after_at=0.0,
        after_id="",
    ):
        """Enqueue one paginated batch of truly unscored pre-existing items at P3 priority.

        Returns `(inserted_count, last_at, last_id, has_more)`.
        NEVER re-queues V1-scored items, and always assigns PRIORITY_HISTORY (P3) so
        live incoming messages arriving after startup always take precedence.
        """
        if not self.owner or not gids:
            return 0, float(after_at or 0.0), str(after_id or ""), False
        now = self.clock()
        limit = max(1, int(limit or 200))
        ph = ",".join("?" for _ in gids)
        cutoff = max(now - TTL, float(min_at or 0.0))
        cursor_clause = ""
        cursor_args = []
        if after_at or after_id:
            cursor_clause = "AND (i.at>? OR (i.at=? AND i.id>?))"
            cursor_args = [float(after_at), float(after_at), str(after_id)]
        with self._db(write=True) as conn:
            rows = conn.execute(
                f"""SELECT i.id, i.gid, i.at, i.excluded,
                           coalesce(json_extract(i.payload,'$.historical'),0) AS is_hist,
                           (EXISTS(SELECT 1 FROM relay_assessments prev WHERE prev.owner=?
                                   AND prev.item_id=i.id AND prev.stage IN ('intake','legacy')
                                   AND prev.model='qwen' AND prev.status IN ('failed','unavailable','invalid_output'))
                            OR EXISTS(SELECT 1 FROM reviews prev WHERE prev.owner=? AND prev.item_id=i.id
                                      AND json_extract(prev.body,'$.status')='unavailable')) AS prior_failure
                    FROM items i
                    WHERE i.kind IN ('image','forward') AND i.at>? AND i.archived=0 AND i.gid IN ({ph})
                      {cursor_clause}
                      AND NOT EXISTS (SELECT 1 FROM relay_reaction_corrections rx
                          WHERE rx.owner=? AND rx.item_id=i.id)
                      AND NOT coalesce(json_extract(i.payload,'$.incomplete'),0)
                      AND NOT EXISTS (
                          SELECT 1 FROM relay_evaluation_jobs j
                           WHERE j.owner=? AND j.item_id=i.id AND j.stage='intake' AND j.rule_id=''
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM relay_assessments a
                           WHERE a.owner=? AND a.item_id=i.id
                             AND a.stage IN ('intake','legacy') AND a.status IN ('completed','legacy')
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM reviews r
                           WHERE r.owner=? AND r.item_id=i.id
                             AND json_extract(r.body,'$.status')='scored'
                      )
                    ORDER BY i.at ASC, i.id ASC LIMIT ?""",
                (self.owner, self.owner, cutoff, *[str(g) for g in gids], *cursor_args,
                 self.owner, self.owner, self.owner, self.owner, limit + 1),
            ).fetchall()
            has_more = len(rows) > limit
            page = rows[:limit]
            inserted = 0
            last_at = float(after_at or 0.0)
            last_id = str(after_id or "")
            for r in page:
                last_at = float(r["at"])
                last_id = str(r["id"])
                st = "excluded" if r["excluded"] else "pending_intake"
                tier = PRIORITY_HISTORY
                skind = "history" if r["is_hist"] else "migration"
                cur = conn.execute(
                    """INSERT OR IGNORE INTO relay_evaluation_jobs(
                        id,item_id,owner,gid,rule_id,stage,model,status,attempts,max_attempts,
                        next_attempt_at,lease_owner,lease_until,config_version,context_required,
                        priority_score,manual_boost,skip_reason,error,priority_tier,source_kind,
                        last_error_code,enqueued_at,created_at,updated_at,review_only,qwen_retry
                    ) VALUES (?,?,?,?,'','intake',?,?,0,3,?,'',0,?,0,0,0,'','',?,?,'',?,?,?,?,?)""",
                    (
                        secrets.token_hex(10), r["id"], self.owner, r["gid"], "qwen" if r["prior_failure"] else model, st,
                        now, config_version, tier, skind, now, now, now, r["prior_failure"], r["prior_failure"],
                    ),
                )
                inserted += int(cur.rowcount or 0)
            return inserted, last_at, last_id, has_more

    def seed_untracked_items(self, gids, *, model="qwen", config_version=1, limit=200, min_at=0.0):
        """Enqueue truly unscored items without an intake job (NEVER re-queues V1-scored items!)."""
        inserted, _, _, _ = self.seed_untracked_batch(
            gids, model=model, config_version=config_version, limit=limit, min_at=min_at
        )
        return inserted

    def cancel_source_jobs(self, gid, *, images_only=False):
        """Cancel all active/waiting V2 jobs & candidates on consent revocation (P1-3)."""
        now = self.clock()
        j_ph = ",".join("?" for _ in CANCELLABLE_JOB_STATUSES)
        c_ph = ",".join("?" for _ in CANCELLABLE_CANDIDATE_STATUSES)
        with self._db(write=True) as conn:
            relay_prescreen_queue.cancel(conn, gid)
            if images_only:
                img_clause = (
                    "AND (EXISTS (SELECT 1 FROM images m WHERE m.item_id=relay_evaluation_jobs.item_id) "
                    "OR EXISTS (SELECT 1 FROM items i, json_each(i.payload,'$.nodes') n "
                    "WHERE i.id=relay_evaluation_jobs.item_id AND json_array_length(n.value,'$.images')>0))"
                )
            else:
                img_clause = ""
            n1 = conn.execute(
                f"UPDATE relay_evaluation_jobs SET status='revoked', paused=0, cancel_generation=cancel_generation+1, "
                f"lease_owner='', lease_until=0, skip_reason='来源授权已关闭', updated_at=? "
                f"WHERE owner=? AND gid=? AND status IN ({j_ph}) {img_clause}",
                (now, self.owner, str(gid), *CANCELLABLE_JOB_STATUSES),
            ).rowcount
            cand_img = (
                "AND (EXISTS (SELECT 1 FROM images m WHERE m.item_id=relay_candidates.item_id) "
                "OR EXISTS (SELECT 1 FROM items i, json_each(i.payload,'$.nodes') n "
                "WHERE i.id=relay_candidates.item_id AND json_array_length(n.value,'$.images')>0))"
                if images_only
                else ""
            )
            conn.execute(
                f"UPDATE relay_candidates SET status='revoked', cancel_generation=cancel_generation+1, "
                f"candidate_version=candidate_version+1, skip_reason='来源授权已关闭', updated_at=? "
                f"WHERE owner=? AND gid=? AND status IN ({c_ph}) {cand_img}",
                (now, self.owner, str(gid), *CANCELLABLE_CANDIDATE_STATUSES),
            )
            return n1

    def approve_manual_candidate(self, item_id, rule_id, expected_version):
        """P1-2: Atomically approve an existing waiting_manual candidate exactly once."""
        now = self.clock()
        with self._db(write=True) as conn:
            cur = conn.execute(
                """UPDATE relay_candidates
                   SET status='pending_delivery', manual_boost=1, manual_approved=1,
                       candidate_version=candidate_version+1, skip_reason='人工已批准发送',
                       next_attempt_at=0, updated_at=?
                   WHERE owner=? AND item_id=? AND rule_id=?
                     AND status='waiting_manual' AND candidate_version=?""",
                (now, self.owner, item_id, rule_id, int(expected_version)),
            )
            return cur.rowcount == 1

    def review_candidates(self, gids, *, statuses, offset=0, limit=20):
        """P1-1: Server-side exact `item x rule` candidate list for the Pending Review page."""
        if not self.owner or not gids or not statuses:
            return [], 0
        g_ph = ",".join("?" for _ in gids)
        s_ph = ",".join("?" for _ in statuses)
        where = (
            f"WHERE c.owner=? AND c.gid IN ({g_ph}) AND c.status IN ({s_ph}) "
            "AND i.at>? AND i.excluded=0 AND i.archived=0"
        )
        args = [self.owner, *[str(g) for g in gids], *statuses, self.clock() - TTL]
        with self._db() as conn:
            total = conn.execute(
                f"SELECT count(*) FROM relay_candidates c JOIN items i ON i.id=c.item_id {where}",
                args,
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT c.id, c.item_id, c.gid, c.rule_id, c.status, c.priority_score, "
                "c.manual_boost, c.manual_approved, c.context_status, c.context_reason, "
                "c.skip_reason, c.target_statuses, c.candidate_version, c.delivery_attempt, "
                "c.updated_at, i.payload, i.excluded, a.expires, a.body AS related, "
                "ia.score AS intake_score,ia.art_score AS intake_art_score,ia.category AS intake_category, "
                "ia.model AS intake_model,ia.reason AS intake_reason, "
                "(SELECT j.id FROM relay_evaluation_jobs j WHERE j.owner=c.owner AND j.item_id=c.item_id "
                " AND j.rule_id=c.rule_id AND j.stage='delivery' ORDER BY j.updated_at DESC LIMIT 1) AS delivery_job_id "
                f"FROM relay_candidates c JOIN items i ON i.id=c.item_id "
                "LEFT JOIN relay_assessments ia ON ia.id=("
                " SELECT r.id FROM relay_assessments r WHERE r.item_id=i.id AND r.owner=c.owner "
                " AND r.stage='intake' ORDER BY r.created_at DESC,r.rowid DESC LIMIT 1) "
                f"LEFT JOIN attachments a ON a.item_id=i.id {where} "
                "ORDER BY c.priority_score DESC, c.updated_at DESC LIMIT ? OFFSET ?",
                (*args, max(1, min(limit, 80)), max(0, offset)),
            ).fetchall()
            out = []
            for r in rows:
                item = _item(r, self.clock())
                out.append(
                    {
                        "id": r["id"],
                        "item_id": r["item_id"],
                        "gid": r["gid"],
                        "rule_id": r["rule_id"],
                        "status": r["status"],
                        "priority_score": r["priority_score"],
                        "manual_boost": bool(r["manual_boost"]),
                        "manual_approved": bool(r["manual_approved"]),
                        "context_status": r["context_status"],
                        "context_reason": r["context_reason"],
                        "skip_reason": r["skip_reason"],
                        "target_statuses": json.loads(r["target_statuses"] or "{}"),
                        "candidate_version": int(r["candidate_version"] or 1),
                        "delivery_attempt": int(r["delivery_attempt"] or 0),
                        "intake_score": r["intake_score"],
                        "intake_art_score": r["intake_art_score"],
                        "intake_category": r["intake_category"] or "",
                        "intake_model": r["intake_model"] or "",
                        "intake_reason": r["intake_reason"] or "",
                        "delivery_job_id": r["delivery_job_id"] or "",
                        "updated_at": r["updated_at"],
                        "item": item,
                    }
                )
            relay_labels.annotate_jobs(conn, self.owner, out)
            return out, total

    def cancel_job_cascade(self, job_id, *, reason="人工取消"):
        """Atomically cancel a job, sibling delivery/outbound jobs, and its candidate (P0-2)."""
        now = self.clock()
        with self._db(write=True) as conn:
            row = conn.execute(
                "SELECT id,item_id,gid,rule_id,stage,status,cancel_generation FROM relay_evaluation_jobs WHERE id=? AND owner=?",
                (job_id, self.owner),
            ).fetchone()
            if not row:
                return None
            if row["status"] in ("sent", "delivery_uncertain"):
                return {"blocked": True, "status": row["status"]}
            new_gen = int(row["cancel_generation"] or 0) + 1
            item_id, rule_id = row["item_id"], row["rule_id"]
            conn.execute(
                """UPDATE relay_evaluation_jobs
                   SET status='cancelled', cancel_generation=cancel_generation+1, lease_owner='', lease_until=0,
                       paused=0,
                       skip_reason=?, updated_at=?
                   WHERE owner=? AND item_id=? AND (rule_id=? OR ?='')
                     AND status NOT IN ('sent','delivery_uncertain')""",
                (reason[:120], now, self.owner, item_id, rule_id, rule_id),
            )
            conn.execute(
                """UPDATE relay_candidates
                   SET status='cancelled', cancel_generation=cancel_generation+1, next_attempt_at=0,
                       candidate_version=candidate_version+1,
                       skip_reason=?, updated_at=?
                   WHERE owner=? AND item_id=? AND (rule_id=? OR ?='')
                     AND status NOT IN ('sent','delivery_uncertain')""",
                (reason[:120], now, self.owner, item_id, rule_id, rule_id),
            )
            return {"blocked": False, "item_id": item_id, "rule_id": rule_id, "cancel_generation": new_gen}

    def job_not_cancelled(self, job_id, expected_generation):
        with self._db() as conn:
            row = conn.execute(
                "SELECT status, cancel_generation FROM relay_evaluation_jobs WHERE id=? AND owner=? "
                "AND paused=0 AND (lease_owner='' OR lease_until>?)",
                (job_id, self.owner, self.clock()),
            ).fetchone()
            return bool(
                row
                and row["status"] not in ("cancelled", "excluded", "revoked")
                and int(row["cancel_generation"] or 0) == int(expected_generation or 0)
            )

    def upsert_candidate(self, item_id, gid, rule_id, *, target_key="", status="pending_outbound", priority_score=0, manual_boost=0, manual_approved=None, intake_assessment_id="", outbound_assessment_id="", context_status="", context_reason="", skip_reason="", expires_at=0, next_attempt_at=0.0, target_statuses=None):
        if not self.owner:
            return None
        now = self.clock()
        cid = secrets.token_hex(10)
        ts_json = json.dumps(target_statuses or {}, ensure_ascii=False, separators=(",", ":"))
        ma_val = 0 if manual_approved is None else int(bool(manual_approved))
        with self._db(write=True) as conn:
            if not conn.execute("SELECT 1 FROM items WHERE id=?", (item_id,)).fetchone():
                return None
            conn.execute(
                """INSERT INTO relay_candidates(
                    id,item_id,owner,gid,rule_id,target_key,status,priority_score,manual_boost,
                    manual_approved,intake_assessment_id,outbound_assessment_id,context_status,context_reason,
                    skip_reason,enqueued_at,expires_at,next_attempt_at,target_statuses,updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(owner,item_id,rule_id) DO UPDATE SET
                    target_key=excluded.target_key,
                    status=CASE WHEN relay_candidates.status IN ('cancelled','excluded','revoked') THEN relay_candidates.status ELSE excluded.status END,
                    priority_score=excluded.priority_score,
                    manual_boost=max(relay_candidates.manual_boost, excluded.manual_boost),
                    manual_approved=CASE WHEN ? IS NOT NULL THEN excluded.manual_approved ELSE relay_candidates.manual_approved END,
                    intake_assessment_id=CASE WHEN excluded.intake_assessment_id!='' THEN excluded.intake_assessment_id ELSE relay_candidates.intake_assessment_id END,
                    outbound_assessment_id=CASE WHEN excluded.outbound_assessment_id!='' THEN excluded.outbound_assessment_id ELSE relay_candidates.outbound_assessment_id END,
                    context_status=CASE WHEN excluded.context_status!='' THEN excluded.context_status ELSE relay_candidates.context_status END,
                    context_reason=CASE WHEN excluded.context_reason!='' THEN excluded.context_reason ELSE relay_candidates.context_reason END,
                    skip_reason=excluded.skip_reason,
                    expires_at=CASE WHEN excluded.expires_at>0 THEN excluded.expires_at ELSE relay_candidates.expires_at END,
                    next_attempt_at=excluded.next_attempt_at,
                    target_statuses=CASE WHEN excluded.target_statuses!='{}' THEN excluded.target_statuses ELSE relay_candidates.target_statuses END,
                    candidate_version=relay_candidates.candidate_version+1,
                    updated_at=excluded.updated_at""",
                (
                    cid, item_id, self.owner, str(gid), str(rule_id), str(target_key),
                    status, int(priority_score or 0), int(manual_boost or 0), ma_val,
                    str(intake_assessment_id or ""), str(outbound_assessment_id or ""),
                    str(context_status or ""), str(context_reason or "")[:100],
                    str(skip_reason or "")[:120], now, float(expires_at or 0),
                    float(next_attempt_at or 0.0), ts_json, now,
                    manual_approved,
                ),
            )
            return cid

    def queue_summary(self, *, status="", gid="", tier="", limit=60):
        with self._db() as conn:
            # Project pre-v2.5 reaction jobs without rewriting their original records.
            visible = ("CASE WHEN j.status='category_mismatch' AND i.archived=1 "
                       "AND i.archive_reason='reaction' THEN 'archived' ELSE j.status END")
            counts = dict(
                conn.execute(
                    f"SELECT CASE WHEN j.paused THEN 'paused' ELSE {visible} END AS display_status, count(*) "
                    "FROM relay_evaluation_jobs j LEFT JOIN items i ON i.id=j.item_id "
                    "WHERE j.owner=? GROUP BY display_status",
                    (self.owner,),
                ).fetchall()
            )
            where = "WHERE j.owner=?"
            args = [self.owner]
            if status == "paused":
                where += " AND j.paused=1"
            elif status:
                where += f" AND {visible}=?"
                args.append(status)
            if gid:
                where += " AND j.gid=?"
                args.append(str(gid))
            if str(tier) in ("0", "1", "2", "3"):
                where += " AND j.priority_tier=?"
                args.append(int(tier))
            rows = [
                dict(r)
                for r in conn.execute(
                    f"""SELECT j.id,j.item_id,j.gid,j.rule_id,j.stage,j.model,{visible} AS status,
                               j.priority_tier,j.source_kind,j.last_error_code,j.attempts,
                               j.max_attempts,j.next_attempt_at,j.priority_score,j.manual_boost,
                               j.skip_reason,j.error,j.config_version,j.context_required,j.updated_at,
                               j.qwen_retry,j.review_only,j.paused,j.rule_rev,j.lease_until,
                               j.batch_limit,j.split_depth,
                               i.kind,i.at AS item_at,i.excluded,i.scoring_version,
                               coalesce(json_extract(i.payload,'$.historical'),0) AS historical
                        FROM relay_evaluation_jobs j LEFT JOIN items i ON i.id=j.item_id
                        {where} ORDER BY j.paused DESC,
                               (j.status LIKE 'pending_%' OR j.status LIKE 'waiting_%'
                                OR j.status='model_unavailable') DESC,
                               j.priority_tier ASC, j.updated_at DESC LIMIT ?""",
                    (*args, max(1, min(limit, 200))),
                ).fetchall()
            ]
            relay_labels.annotate_jobs(conn, self.owner, rows)
            return {"counts": counts, "items": rows}

    def queue_by_source(self, gids=None):
        """Per-source-group queue breakdown for live Queue UI (Part F 8.2)."""
        now = self.clock()
        start_day = datetime.fromtimestamp(now, self.zone).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with self._db() as conn:
            group_set = set(str(g) for g in (gids or ()))
            for r in conn.execute(
                "SELECT DISTINCT gid FROM relay_evaluation_jobs WHERE owner=?", (self.owner,)
            ).fetchall():
                group_set.add(r[0])
            out = []
            for g in sorted(group_set):
                new_items = conn.execute(
                    "SELECT count(*) FROM items WHERE gid=? AND collected>=? AND at>?",
                    (g, start_day, now - TTL),
                ).fetchone()[0]
                row = conn.execute(
                    """SELECT
                        count(*) FILTER (WHERE stage='intake' AND status IN ('pending_intake','waiting_intake_quota','waiting_quota','waiting_vision')) AS pending_intake,
                        count(*) FILTER (WHERE stage='outbound' AND status IN ('pending_outbound','waiting_outbound_quota','waiting_quota','waiting_vision','waiting_manual')) AS pending_outbound,
                        count(*) FILTER (WHERE stage='delivery' AND status IN ('pending_delivery','waiting_delivery_quota','in_outbox','sending')) AS pending_delivery,
                        count(*) FILTER (WHERE status IN ('model_unavailable','delivery_failed','delivery_uncertain','missing_context')) AS failed,
                        count(*) FILTER (WHERE stage='intake' AND status IN ('pending_intake','waiting_intake_quota','waiting_vision') AND priority_tier IN (0,1)) AS live_waiting,
                        count(*) FILTER (WHERE stage='intake' AND status IN ('pending_intake','waiting_intake_quota','waiting_vision') AND priority_tier=2) AS retry_waiting,
                        count(*) FILTER (WHERE stage='intake' AND status IN ('pending_intake','waiting_intake_quota','waiting_vision') AND priority_tier=3) AS history_waiting
                       FROM (
                           SELECT stage, priority_tier,
                                  CASE WHEN status='model_unavailable' AND qwen_retry=1
                                       THEN 'pending_'||stage ELSE status END AS status
                           FROM relay_evaluation_jobs WHERE owner=? AND gid=? AND paused=0
                       )""",
                    (self.owner, g),
                ).fetchone()
                out.append(
                    {
                        "gid": g,
                        "new_items": int(new_items or 0),
                        "pending_intake": int(row["pending_intake"] or 0),
                        "pending_outbound": int(row["pending_outbound"] or 0),
                        "pending_delivery": int(row["pending_delivery"] or 0),
                        "failed": int(row["failed"] or 0),
                        "live_waiting": int(row["live_waiting"] or 0),
                        "retry_waiting": int(row["retry_waiting"] or 0),
                        "history_waiting": int(row["history_waiting"] or 0),
                    }
                )
            return out

    def throughput_metrics(self, *, window_seconds=600, current_batch_size=0):
        """Compute real throughput, P50/P95 latency, wait time, error rates & ETA (Part G)."""
        now = self.clock()
        since = now - max(60, window_seconds)
        mins = max(1.0, window_seconds / 60.0)
        start_day = datetime.fromtimestamp(now, self.zone).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with self._db() as conn:
            new_n = conn.execute(
                "SELECT count(*) FROM items WHERE collected>=? AND at>?",
                (since, now - TTL),
            ).fetchone()[0]
            intake_n = conn.execute(
                "SELECT count(DISTINCT item_id) FROM relay_assessments WHERE owner=? AND stage='intake' AND origin='live' AND status='completed' AND created_at>=?",
                (self.owner, since),
            ).fetchone()[0]
            outbound_n = conn.execute(
                "SELECT count(DISTINCT item_id) FROM relay_assessments WHERE owner=? AND stage='outbound' AND origin='live' AND status='completed' AND created_at>=?",
                (self.owner, since),
            ).fetchone()[0]
            lat_rows = [
                float(r[0])
                for r in conn.execute(
                    "SELECT ms FROM relay_assessments WHERE owner=? AND stage='intake' AND status='completed' "
                    "AND ms IS NOT NULL AND ms>0 AND created_at>=? ORDER BY ms ASC",
                    (self.owner, since),
                ).fetchall()
            ]
            avg_ms = round(sum(lat_rows) / len(lat_rows), 1) if lat_rows else 0.0
            p50_ms = round(lat_rows[len(lat_rows) // 2], 1) if lat_rows else 0.0
            p95_ms = round(lat_rows[min(len(lat_rows) - 1, int(len(lat_rows) * 0.95))], 1) if lat_rows else 0.0
            oldest_row = conn.execute(
                "SELECT min(enqueued_at) FROM relay_evaluation_jobs "
                "WHERE owner=? AND stage='intake' AND status IN ('pending_intake','waiting_intake_quota','waiting_vision') "
                "AND priority_tier IN (0,1) AND enqueued_at>0",
                (self.owner,),
            ).fetchone()
            oldest_wait = round(max(0.0, now - float(oldest_row[0])), 1) if oldest_row and oldest_row[0] else 0.0
            live_waiting = conn.execute(
                "SELECT count(*) FROM relay_evaluation_jobs "
                "WHERE owner=? AND stage='intake' AND status IN ('pending_intake','waiting_intake_quota','waiting_vision') "
                "AND priority_tier IN (0,1)",
                (self.owner,),
            ).fetchone()[0]
            recent20 = conn.execute(
                "SELECT status, error FROM relay_assessments WHERE owner=? AND stage IN ('intake','outbound') "
                "AND status!='legacy' ORDER BY created_at DESC, rowid DESC LIMIT 20",
                (self.owner,),
            ).fetchall()
            rec_n = len(recent20)
            rec_fail = sum(1 for r in recent20 if r["status"] in ("failed", "invalid_output", "unavailable"))
            rec_timeout = sum(1 for r in recent20 if "超时" in (r["error"] or "") or "timeout" in (r["error"] or "").casefold())
            rec_json = sum(1 for r in recent20 if r["status"] == "invalid_output" or "格式" in (r["error"] or ""))
            usage_row = conn.execute(
                "SELECT coalesce(sum(requests),0), coalesce(sum(cache_hits),0) "
                "FROM relay_model_usage WHERE owner=? AND updated_at>=?",
                (self.owner, start_day),
            ).fetchone()
            daily_reqs = int(usage_row[0] or 0)
            cache_hits = int(usage_row[1] or 0)
            denom = daily_reqs + cache_hits
            intake_per_min = round(intake_n / mins, 2)
            eta = round(live_waiting / (intake_per_min / 60.0), 1) if (intake_per_min > 0 and live_waiting > 0) else (0.0 if live_waiting == 0 else None)
            return {
                "new_items_per_min": round(new_n / mins, 2),
                "intake_per_min": intake_per_min,
                "outbound_per_min": round(outbound_n / mins, 2),
                "current_batch_size": int(current_batch_size or 0),
                "avg_batch_ms": avg_ms,
                "p50_ms": p50_ms,
                "p95_ms": p95_ms,
                "oldest_live_wait_seconds": oldest_wait,
                "timeout_rate": round(100.0 * rec_timeout / rec_n, 1) if rec_n else 0.0,
                "invalid_json_rate": round(100.0 * rec_json / rec_n, 1) if rec_n else 0.0,
                "recent_failure_rate": round(100.0 * rec_fail / rec_n, 1) if rec_n else 0.0,
                "recent_sample_count": rec_n,
                "cache_hit_rate": round(100.0 * cache_hits / denom, 1) if denom else 0.0,
                "daily_requests": daily_reqs,
                "eta_seconds": eta,
            }

    def pause_job(self, job_id, paused):
        """Fence an in-flight result without changing its retry count or due date."""
        with self._db(write=True) as conn:
            return conn.execute(
                """UPDATE relay_evaluation_jobs SET paused=?, cancel_generation=cancel_generation+1,
                       lease_owner='', lease_until=0, updated_at=?
                   WHERE id=? AND owner=? AND paused!=? AND stage IN ('intake','outbound','context')
                     AND status IN ('pending_intake','pending_outbound','pending_context','waiting_vision',
                                    'waiting_intake_quota','waiting_outbound_quota','waiting_quota','model_unavailable')""",
                (int(paused), self.clock(), job_id, self.owner, int(paused)),
            ).rowcount == 1

    def retry_failed_jobs(self):
        """Reset retryable failed evaluation jobs to their stage pending status as P2."""
        now = self.clock()
        total = 0
        with self._db(write=True) as conn:
            for stage, target_st in (
                ("intake", "pending_intake"),
                ("context", "pending_context"),
                ("outbound", "pending_outbound"),
            ):
                cur = conn.execute(
                    """UPDATE relay_evaluation_jobs
                       SET status=?, attempts=CASE WHEN model='qwen' THEN attempts ELSE 0 END,
                           next_attempt_at=?, lease_owner='', lease_until=0, cancel_generation=cancel_generation+1,
                           priority_tier=?, source_kind='retry', skip_reason='', updated_at=?
                       WHERE owner=? AND stage=? AND paused=0 AND (lease_owner='' OR lease_until<=?)
                         AND (status IN ('model_unavailable','missing_context') OR
                              (status IN ('pending_intake','pending_outbound') AND qwen_retry=1
                               AND (attempts>0 OR last_error_code!='')))
                         AND EXISTS(SELECT 1 FROM items i WHERE i.id=relay_evaluation_jobs.item_id
                                    AND i.excluded=0 AND i.archived=0 AND i.at>?)""",
                    (target_st, now, PRIORITY_RETRY, now, self.owner, stage, now, now - TTL),
                )
                total += int(cur.rowcount or 0)
        return total

    def prioritize_job(self, job_id):
        """Promote a waiting job to P0 (manual priority) without bypassing consent/stop states."""
        now = self.clock()
        with self._db(write=True) as conn:
            cur = conn.execute(
                """UPDATE relay_evaluation_jobs
                   SET priority_tier=?, manual_boost=1, next_attempt_at=?, updated_at=?
                   WHERE id=? AND owner=? AND paused=0
                     AND status IN ('pending_intake','pending_context','pending_outbound','pending_delivery',
                                    'waiting_intake_quota','waiting_outbound_quota','waiting_delivery_quota',
                                    'waiting_quota','waiting_vision','model_unavailable')""",
                (PRIORITY_MANUAL, now, now, job_id, self.owner),
            )
            if cur.rowcount:
                conn.execute(
                    """UPDATE relay_candidates SET manual_boost=1, updated_at=?
                       WHERE owner=? AND status IN ('pending_delivery','waiting_delivery_quota')
                         AND (item_id,rule_id) IN
                             (SELECT item_id,rule_id FROM relay_evaluation_jobs WHERE id=? AND owner=?)""",
                    (now, self.owner, job_id, self.owner),
                )
            return cur.rowcount == 1

    def annotate_corrections(self, items):
        """Show the same lock on rule picks and manual review as in the library."""
        keys = {item["id"] for item in items}
        if not keys:
            return
        marks = ",".join("?" for _ in keys)
        with self._db() as conn:
            rows = {r["id"]: r for r in conn.execute(
                f"""SELECT i.id,rx.decision AS correction,rx.created_at AS corrected_at
                    FROM items i {relay_correction.ITEM_JOIN} WHERE i.id IN ({marks})""",
                (self.owner, *keys),
            )}
        for item in items:
            if item["id"] in rows:
                relay_correction.annotate(item, rows[item["id"]])

    def reaction_correction(self, item):
        """Latest owner decision for this exact source and content, never a score."""
        with self._db() as conn:
            return relay_correction.latest(conn, self.owner, item)

    def correct_reaction(self, operation, item, decision):
        now = self.clock()
        with self._db(write=True) as conn:
            relay_correction.record(conn, self.owner, operation, item, decision, now, now - TTL)

    def archive_reaction_item(self, item_id, *, reason="reaction"):
        """Archive a reaction sticker out of the material library (kept solely for model testing)."""
        if not item_id:
            return False
        now = self.clock()
        msg = "表情包已归档（仅用于模型测试）"
        with self._db(write=True) as conn:
            item = conn.execute("SELECT payload FROM items WHERE id=?", (item_id,)).fetchone()
            if not item or conn.execute(
                "SELECT 1 FROM relay_reaction_corrections WHERE owner=? AND item_id=?",
                (self.owner, item_id),
            ).fetchone() or relay_correction.latest(conn, self.owner, json.loads(item[0])) in ("fun", "art"):
                return False
            cur = conn.execute(
                "UPDATE items SET archived=1, archive_reason=? WHERE id=? AND archived=0",
                (str(reason or "reaction")[:32], item_id),
            )
            if self.owner:
                conn.execute(
                    """UPDATE relay_candidates
                       SET status='excluded', manual_approved=0, next_attempt_at=0,
                           cancel_generation=cancel_generation+1, candidate_version=candidate_version+1,
                           skip_reason=?, updated_at=?
                       WHERE owner=? AND item_id=? AND status NOT IN ('sent','delivery_uncertain')""",
                    (msg, now, self.owner, item_id),
                )
                conn.execute(
                    """UPDATE relay_evaluation_jobs
                       SET status='archived', lease_owner='', lease_until=0,
                           cancel_generation=cancel_generation+1, skip_reason=?, updated_at=?
                       WHERE owner=? AND item_id=? AND rule_id NOT LIKE 'manual:%'
                         AND status NOT IN ('sent','delivery_uncertain','cancelled','excluded','revoked')""",
                    (msg, now, self.owner, item_id),
                )
            return bool(cur.rowcount)

    def archive_existing_reaction_stickers(self):
        """Idempotently archive existing items classified as reaction stickers (for model testing only).

        Respects active owner `wrong_category` overrides to non-reaction categories and
        never modifies already-sent or delivery_uncertain records.
        """
        from .relay_v2 import REACTION_CATEGORIES

        if not self.owner:
            return 0
        now = self.clock()
        cats = tuple(REACTION_CATEGORIES)
        ph = ",".join("?" for _ in cats)
        msg = "表情包已归档（仅用于模型测试）"
        with self._db(write=True) as conn:
            rows = conn.execute(
                f"""SELECT DISTINCT i.id FROM items i
                    WHERE i.archived=0
                      AND NOT EXISTS (SELECT 1 FROM relay_reaction_corrections rx
                          WHERE rx.owner=? AND rx.item_id=i.id)
                      AND coalesce({relay_correction.EXACT_DECISION},'') NOT IN ('fun','art')
                      AND (
                          EXISTS (
                              SELECT 1 FROM relay_assessments a
                              WHERE a.item_id=i.id AND a.owner=? AND a.stage IN ('intake','legacy','outbound')
                                AND a.id=(
                                    SELECT b.id FROM relay_assessments b
                                    WHERE b.item_id=i.id AND b.owner=a.owner
                                      AND b.stage IN ('intake','outbound','legacy')
                                      AND b.origin NOT IN ('manual','repair') AND b.rule_id NOT LIKE 'manual:%'
                                    ORDER BY (b.stage='legacy'),b.created_at DESC,b.rowid DESC LIMIT 1
                                )
                                AND a.status IN ('completed','legacy')
                                AND (json_extract(a.samples,'$.reaction_check')='confirmed'
                                     OR (json_extract(a.samples,'$.reaction_check') IS NULL
                                         AND (a.stage='legacy' OR a.model!='qwen' OR a.prompt_version IN
                                             ('relay-v2.0','relay-v2.1','relay-v2.2','relay-v2.3','relay-v2.4','relay-v2.5'))))
                                AND (a.category IN ({ph}) OR a.is_reaction=1)
                          )
                          OR EXISTS (
                              SELECT 1 FROM reviews r
                              WHERE r.item_id=i.id AND r.owner=?
                                AND json_extract(r.body,'$.status')='scored'
                                AND NOT EXISTS (
                                    SELECT 1 FROM relay_assessments b
                                    WHERE b.item_id=i.id AND b.owner=r.owner AND b.stage IN ('intake','outbound')
                                      AND b.origin NOT IN ('manual','repair') AND b.rule_id NOT LIKE 'manual:%')
                                AND (json_extract(r.body,'$.category') IN ({ph}) OR json_extract(r.body,'$.is_reaction')=1)
                          )
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM relay_feedback f
                          WHERE f.item_id=i.id AND f.owner=? AND f.active=1
                            AND f.signal='wrong_category'
                            AND f.corrected_category!=''
                            AND f.corrected_category NOT IN ({ph})
                      )""",
                (self.owner, self.owner, self.owner, *cats, self.owner, *cats, self.owner, *cats),
            ).fetchall()
            ids_ = [r[0] for r in rows]
            if not ids_:
                return 0
            iph = ",".join("?" for _ in ids_)
            conn.execute(
                f"UPDATE items SET archived=1, archive_reason='reaction' WHERE id IN ({iph})",
                ids_,
            )
            conn.execute(
                f"""UPDATE relay_candidates
                    SET status='excluded', manual_approved=0, next_attempt_at=0,
                        cancel_generation=cancel_generation+1, candidate_version=candidate_version+1,
                        skip_reason=?, updated_at=?
                    WHERE owner=? AND item_id IN ({iph}) AND status NOT IN ('sent','delivery_uncertain')""",
                (msg, now, self.owner, *ids_),
            )
            conn.execute(
                f"""UPDATE relay_evaluation_jobs
                    SET status='archived', lease_owner='', lease_until=0,
                        cancel_generation=cancel_generation+1, skip_reason=?, updated_at=?
                    WHERE owner=? AND item_id IN ({iph}) AND rule_id NOT LIKE 'manual:%'
                      AND status NOT IN ('sent','delivery_uncertain','cancelled','excluded','revoked')""",
                (msg, now, self.owner, *ids_),
            )
            return len(ids_)

    def recover_stale_leases(self):
        """Release expired worker leases on startup so unfinished jobs resume cleanly."""
        now = self.clock()
        with self._db(write=True) as conn:
            # A previous worker may have finished during a rolling schema upgrade.
            # New automatic retries already carry qwen_retry and keep their original scope.
            conn.execute(
                """UPDATE relay_evaluation_jobs SET review_only=1, qwen_retry=1, max_attempts=0
                   WHERE owner=? AND stage IN ('intake','outbound') AND model='qwen'
                     AND status='model_unavailable' AND qwen_retry=0 AND attempts>0""",
                (self.owner,),
            )
            return conn.execute(
                "UPDATE relay_evaluation_jobs SET lease_owner='', lease_until=0, updated_at=?, "
                "cancel_generation=cancel_generation+1 "
                "WHERE owner=? AND lease_owner!='' AND lease_until<=?",
                (now, self.owner, now),
            ).rowcount

    def funnel_stats(self, *, since=0.0):
        with self._db() as conn:
            job_counts = dict(
                conn.execute(
                    "SELECT status, count(*) FROM relay_evaluation_jobs WHERE owner=? AND created_at>=? GROUP BY status",
                    (self.owner, since),
                ).fetchall()
            )
            skip_reasons = [
                {"reason": r[0], "count": r[1]}
                for r in conn.execute(
                    "SELECT skip_reason, count(*) FROM relay_evaluation_jobs "
                    "WHERE owner=? AND created_at>=? AND skip_reason!='' AND status NOT IN ('in_outbox','sending','sent') "
                    "GROUP BY skip_reason ORDER BY count(*) DESC LIMIT 12",
                    (self.owner, since),
                ).fetchall()
            ]
            intake_completed = conn.execute(
                "SELECT count(DISTINCT item_id) FROM relay_assessments WHERE owner=? AND stage='intake' "
                "AND status='completed' AND origin='live' AND created_at>=?",
                (self.owner, since),
            ).fetchone()[0]
            outbound_completed = conn.execute(
                "SELECT count(DISTINCT item_id) FROM relay_assessments WHERE owner=? AND stage='outbound' "
                "AND status='completed' AND origin='live' AND created_at>=?",
                (self.owner, since),
            ).fetchone()[0]
            passed_intake = conn.execute(
                """SELECT count(DISTINCT a.item_id) FROM relay_assessments a
                   WHERE a.owner=? AND a.stage='intake' AND a.origin='live' AND a.status='completed'
                     AND a.created_at>=? AND EXISTS (
                         SELECT 1 FROM relay_evaluation_jobs j
                          WHERE j.owner=a.owner AND j.item_id=a.item_id AND j.stage='outbound'
                            AND j.rule_id NOT LIKE 'manual:%' AND j.created_at>=a.created_at
                     )""",
                (self.owner, since),
            ).fetchone()[0]
            pending_outbound = conn.execute(
                "SELECT count(*) FROM relay_evaluation_jobs WHERE owner=? AND stage='outbound' AND status IN ('pending_outbound','waiting_quota','waiting_outbound_quota','waiting_vision','model_unavailable')",
                (self.owner,),
            ).fetchone()[0]
            pass_rate = round(100.0 * passed_intake / intake_completed, 1) if intake_completed else 0.0
            origins = [dict(row) for row in conn.execute(
                """SELECT origin,stage,count(DISTINCT item_id) AS items,
                          count(DISTINCT CASE WHEN cached_from!='' THEN item_id END) AS cached
                     FROM relay_assessments WHERE owner=? AND status='completed' AND created_at>=?
                    GROUP BY origin,stage ORDER BY origin,stage""", (self.owner, since))]
            return {
                "origins": origins,
                "intake_completed": intake_completed,
                "intake_passed": passed_intake,
                "intake_pass_rate": pass_rate,
                "outbound_completed": outbound_completed,
                "pending_outbound": pending_outbound,
                "job_counts": job_counts,
                "skip_reasons": skip_reasons,
                "pending_manual": job_counts.get("waiting_manual", 0),
                "review_only": job_counts.get("review_only", 0),
            }

    def compare_stats(self):
        """Aggregate Qwen vs GPT agreement, score gap distribution & owner alignment."""
        with self._db() as conn:
            pairs = conn.execute(
                """WITH ranked AS (
                     SELECT a.*,row_number() OVER (
                       PARTITION BY a.item_id,a.model ORDER BY a.created_at DESC,a.rowid DESC
                     ) AS position
                     FROM relay_assessments a
                     WHERE a.owner=? AND a.status='completed' AND a.score IS NOT NULL AND a.origin!='repair'
                       AND ((a.stage IN ('intake','compare') AND a.model='qwen')
                         OR (a.stage IN ('outbound','compare') AND a.model='gpt'))
                   )
                   SELECT ia.item_id, ia.gid, ia.score AS qwen_score, oa.score AS gpt_score,
                          ia.category AS qwen_cat, oa.category AS gpt_cat,
                          ia.review_status AS qwen_status,oa.review_status AS gpt_status,
                          ia.reason AS qwen_reason, oa.reason AS gpt_reason,
                          (SELECT f.manual_score FROM relay_feedback f
                            WHERE f.owner=ia.owner AND f.item_id=ia.item_id AND f.active=1 AND f.manual_score IS NOT NULL
                            ORDER BY f.updated_at DESC LIMIT 1) AS manual_score,
                          (SELECT f.signal FROM relay_feedback f
                            WHERE f.owner=ia.owner AND f.item_id=ia.item_id AND f.active=1 AND f.signal IN ('like','dislike','top_tier','not_funny')
                            ORDER BY f.updated_at DESC LIMIT 1) AS signal
                   FROM ranked ia JOIN ranked oa ON oa.item_id=ia.item_id AND oa.gid=ia.gid
                   WHERE ia.model='qwen' AND oa.model='gpt' AND ia.position=1 AND oa.position=1
                   ORDER BY oa.created_at DESC LIMIT 500""",
                (self.owner,),
            ).fetchall()
            pairs = [
                dict(r, qwen_cat=display_category(r["qwen_cat"]), gpt_cat=display_category(r["gpt_cat"]))
                for r in pairs if relay_labels.combined_status(
                    r["qwen_cat"], r["qwen_status"], r["gpt_cat"], r["gpt_status"]
                ) != "pending"
            ]
            q_scores = [r["qwen_score"] for r in pairs]
            g_scores = [r["gpt_score"] for r in pairs]
            bins = {"<-30": 0, "-30..-15": 0, "-14..-1": 0, "0..14": 0, "15..30": 0, ">30": 0}
            q_high, g_high = [], []
            q_agree = g_agree = manual_n = 0
            cat_errors = {}
            for r in pairs:
                diff = r["gpt_score"] - r["qwen_score"]
                if diff < -30:
                    bins["<-30"] += 1
                elif diff < -14:
                    bins["-30..-15"] += 1
                elif diff < 0:
                    bins["-14..-1"] += 1
                elif diff < 15:
                    bins["0..14"] += 1
                elif diff <= 30:
                    bins["15..30"] += 1
                else:
                    bins[">30"] += 1
                entry = {
                    "item_id": r["item_id"],
                    "gid": r["gid"],
                    "qwen_score": r["qwen_score"],
                    "gpt_score": r["gpt_score"],
                    "diff": diff,
                    "qwen_cat": r["qwen_cat"],
                    "gpt_cat": r["gpt_cat"],
                    "qwen_reason": r["qwen_reason"],
                    "gpt_reason": r["gpt_reason"],
                }
                if r["qwen_score"] >= 65 and r["gpt_score"] <= 55:
                    q_high.append(entry)
                elif r["gpt_score"] >= 70 and r["qwen_score"] <= 55:
                    g_high.append(entry)
                if r["qwen_cat"] and r["gpt_cat"] and r["qwen_cat"] != r["gpt_cat"]:
                    key = f"{r['qwen_cat']} → {r['gpt_cat']}"
                    cat_errors[key] = cat_errors.get(key, 0) + 1
                if r["manual_score"] is not None:
                    manual_n += 1
                    q_agree += int(abs(r["qwen_score"] - r["manual_score"]) <= 15)
                    g_agree += int(abs(r["gpt_score"] - r["manual_score"]) <= 15)
                elif r["signal"] in ("like", "top_tier"):
                    manual_n += 1
                    q_agree += int(r["qwen_score"] >= 65)
                    g_agree += int(r["gpt_score"] >= 70)
                elif r["signal"] in ("dislike", "not_funny"):
                    manual_n += 1
                    q_agree += int(r["qwen_score"] < 65)
                    g_agree += int(r["gpt_score"] < 70)
            return {
                "paired_count": len(pairs),
                "qwen_avg": round(sum(q_scores) / len(q_scores), 1) if q_scores else None,
                "gpt_avg": round(sum(g_scores) / len(g_scores), 1) if g_scores else None,
                "diff_bins": bins,
                "qwen_high_gpt_low": q_high[:20],
                "gpt_high_qwen_low": g_high[:20],
                "manual_total": manual_n,
                "qwen_agreement": round(100.0 * q_agree / manual_n, 1) if manual_n else None,
                "gpt_agreement": round(100.0 * g_agree / manual_n, 1) if manual_n else None,
                "category_mismatches": [
                    {"pair": k, "count": v}
                    for k, v in sorted(cat_errors.items(), key=lambda kv: -kv[1])[:10]
                ],
            }

    def pending_reviews(self, gid, *, images: bool, before: float, retry_before: float, limit: int = 16):
        """Return unreviewed material first, then failures eligible for another attempt."""
        if not self.owner:
            return []
        query = (
            _SELECT
            + """
            LEFT JOIN reviews r ON r.item_id=i.id AND r.owner=?
            WHERE i.gid=? AND i.kind IN ('image','forward') AND i.excluded=0
              AND i.at>? AND i.collected<=?
              AND (r.item_id IS NULL OR json_extract(r.body,'$.status')='excluded'
                   OR (json_extract(r.body,'$.status')='unavailable' AND json_extract(r.body,'$.at')<=?))
              AND NOT coalesce(json_extract(i.payload,'$.incomplete'),0)"""
        )
        if not images:
            query += """
              AND i.kind='forward' AND NOT EXISTS (SELECT 1 FROM images m WHERE m.item_id=i.id)
              AND NOT EXISTS (SELECT 1 FROM json_each(i.payload,'$.nodes') n
                              WHERE json_array_length(n.value,'$.images')>0)"""
        # A previously excluded record may have been restored by the owner.
        query += " ORDER BY coalesce(json_extract(r.body,'$.status')='unavailable',0),i.at,i.collected,i.rowid LIMIT ?"
        with self._db() as conn:
            args = (self.owner, str(gid), self.clock() - TTL, before, retry_before, max(0, limit))
            return [_item(row, self.clock()) for row in conn.execute(query, args)]

    def save_review(self, item, review, allowed, *, review_excluded=False):
        """Save a bounded owner review only while the original snapshot is still authorized."""
        base = {"score", "category", "reason", "at", "views", "status"}
        flags = {"review_status", "is_portrait", "is_reaction", "context_required"}
        if not self.owner or set(review) not in (base, base | flags):
            return False
        if flags <= review.keys() and (
            review["review_status"] not in REVIEW_STATUSES
            or review["category"] not in (*ALL_CATEGORIES, "")
            or any(type(review[k]) is not bool for k in flags - {"review_status"})
            or (review["status"] == "scored" and not (review["category"] or review["review_status"]))
        ):
            return False
        score, status, views, at = review["score"], review["status"], review["views"], review["at"]
        if not (
            type(views) is int
            and 0 <= views <= 5
            and type(at) in (int, float)
            and math.isfinite(at)
            and at >= 0
            and isinstance(review["category"], str) and len(review["category"]) <= 12
            and (status != "scored" or review["category"] or review.get("review_status"))
            and isinstance(review["reason"], str) and 1 <= len(review["reason"]) <= 12
        ):
            return False
        if status == "scored":
            if (
                type(score) is not int
                or not 0 <= score <= 100
                or (item["excluded"] and review_excluded is not True)
            ):
                return False
        elif (
            score is not None
            or status not in ("excluded", "unavailable")
            or (status == "excluded" and not item["excluded"])
        ):
            return False
        body = json.dumps(review, ensure_ascii=False, separators=(",", ":"))
        with self._db(write=True) as conn:
            if not allowed():
                return False
            now = self.clock()
            row = conn.execute(
                _SELECT + " WHERE i.id=? AND i.gid=? AND i.mid=? AND i.kind IN ('image','forward') "
                "AND i.excluded=? AND i.at>?",
                (item["id"], item["gid"], item["mid"], item["excluded"], now - TTL),
            ).fetchone()
            if _item(row, now) != item:
                return False
            conn.execute(
                "INSERT INTO reviews(item_id,owner,body) VALUES (?,?,?) ON CONFLICT(item_id) DO UPDATE SET "
                "owner=excluded.owner,body=excluded.body",
                (item["id"], self.owner, body),
            )
            if status == "scored":
                # First-time V1 reviews stay in the owner's private display. Only
                # reconcile an existing migration row, never create a second label.
                if conn.execute(
                    "SELECT 1 FROM relay_assessments WHERE item_id=? AND owner=? AND stage='legacy'",
                    (item["id"], self.owner),
                ).fetchone():
                    self._migrate_legacy_reviews(conn, item["id"])
                else:
                    category = LEGACY_CATEGORY_MAP.get(review["category"], review["category"])
                    if review.get("context_required") or CATEGORY_TO_PRIMARY.get(category) in CONTEXT_PRIMARIES:
                        relay_ratings.require_context(conn, item["id"])
                    relay_ratings.hydrate_feedback(conn, self.owner, item["id"])
            # Owner review must never evict material used by the bot.
            if (
                conn.execute("SELECT bytes FROM usage WHERE id=1").fetchone()[0] > MAX_BYTES
                or not allowed()
                or item["at"] <= self.clock() - TTL
            ):
                conn.rollback()
                return False
            return True

    def get(self, item_id):
        cutoff = self.clock() - TTL
        with self._db() as conn:
            return _item(
                conn.execute(_SELECT + " WHERE i.id=? AND (i.at>? OR i.archived=1)", (item_id, cutoff)).fetchone(), self.clock()
            )

    def attach_context(self, item, context):
        """Only attach anonymized replies to a selected image. They never become candidates."""
        gid = item["gid"]
        deps = []
        body = None
        if context and (context["before"] or context["after"]):
            content = {"author": context["author"]}
            for side in ("before", "after"):
                content[side] = []
                for node in context[side]:
                    deps.append(_key(gid, node["mid"]))
                    content[side].append({"speaker": node["speaker"], "text": node["text"]})
            body = json.dumps(content, ensure_ascii=False)
        with self._db(write=True) as conn:
            now = self.clock()
            if not conn.execute(
                "SELECT 1 FROM items WHERE id=? AND gid=? AND kind='image' AND excluded=0 AND at>?",
                (item["id"], gid, now - TTL),
            ).fetchone():
                return False
            if any(
                conn.execute("SELECT 1 FROM removed WHERE key=? AND expires>?", (k, now)).fetchone()
                for k in deps
            ):
                body = None
            conn.execute(
                "INSERT INTO attachments VALUES (?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET "
                "body=excluded.body,expires=excluded.expires,deps=excluded.deps",
                (item["id"], body, min(now + 1800, item["at"] + TTL), json.dumps(deps)),
            )
            self._prune(conn)
            return bool(
                body and conn.execute("SELECT 1 FROM attachments WHERE item_id=?", (item["id"],)).fetchone()
            )

    def image(self, gid, image_id):
        with self._db() as conn:
            row = conn.execute(
                "SELECT m.body,m.mime FROM images m JOIN items i ON i.id=m.item_id "
                "WHERE i.kind IN ('image','forward') AND i.gid=? AND m.id=? AND (i.at>? OR i.archived=1)",
                (str(gid), image_id, self.clock() - TTL),
            ).fetchone()
            return tuple(row) if row else None

    def exclude(self, item_id, excluded: bool):
        with self._db(write=True) as conn:
            now = self.clock()
            changed = conn.execute(
                "UPDATE items SET excluded=? WHERE id=? AND at>?",
                (int(excluded), item_id, now - TTL),
            ).rowcount
            if changed and excluded:
                conn.execute(
                    """UPDATE relay_evaluation_jobs SET status='excluded', paused=0,
                       lease_owner='', lease_until=0, cancel_generation=cancel_generation+1,
                       skip_reason='人工排除', updated_at=? WHERE owner=? AND item_id=?
                       AND status NOT IN ('sent','delivery_uncertain','cancelled','revoked')""",
                    (now, self.owner, item_id),
                )
                conn.execute(
                    """UPDATE relay_candidates SET status='excluded', candidate_version=candidate_version+1,
                       cancel_generation=cancel_generation+1, skip_reason='人工排除', updated_at=?
                       WHERE owner=? AND item_id=? AND status NOT IN ('sent','delivery_uncertain','cancelled','revoked')""",
                    (now, self.owner, item_id),
                )
            return bool(changed)

    def _remove(self, conn, gid, mid):
        self._qwen_inputs.drop(gid, mid)
        relay_prescreen_queue.cancel(conn, gid, mid)
        conn.execute(
            """UPDATE relay_feedback SET item_id=NULL, sample_summary='', note='', tags='[]'
               WHERE item_id IN (SELECT id FROM items WHERE gid=? AND mid=?)""",
            (gid, mid),
        )
        conn.execute("INSERT OR REPLACE INTO removed VALUES (?,?)", (_key(gid, mid), self.clock() + TTL))
        conn.execute(
            "UPDATE attachments SET body=NULL,deps='[]',expires=0 WHERE item_id IN "
            "(SELECT item_id FROM attachments,json_each(deps) d WHERE d.value=?)",
            (_key(gid, mid),),
        )
        conn.execute("DELETE FROM items WHERE gid=? AND mid=?", (gid, mid))

    def delete(self, item_id):
        with self._db(write=True) as conn:
            row = conn.execute("SELECT gid,mid FROM items WHERE id=?", (item_id,)).fetchone()
            if row:
                self._remove(conn, *row)
            return bool(row)

    def recall(self, gid, mid, *, active=True):
        with self._db(write=True) as conn:
            if (active or relay_prescreen_queue.pending(conn, gid, mid)
                    or conn.execute("SELECT 1 FROM items WHERE gid=? AND mid=?", (gid, mid)).fetchone()):
                self._remove(conn, gid, mid)

    def clear(self, gid):
        with self._db(write=True) as conn:
            self._qwen_inputs.drop(gid)
            relay_prescreen_queue.cancel(conn, gid)
            return conn.execute("DELETE FROM items WHERE gid=?", (str(gid),)).rowcount

    def discard_prescreen(self, gid, mid, prescreen_token=None):
        """Finish a rejected capture without creating an item or storing its media."""
        with self._db(write=True) as conn:
            if prescreen_token is not None and not relay_prescreen_queue.pending(conn, gid, mid, prescreen_token, owner=self.owner):
                return False
            if self._known(conn, gid, mid):
                return False
            relay_prescreen_queue.cancel(conn, gid, mid)
            relay_prescreen_queue.count_discard(conn, self.clock())
            conn.execute("INSERT OR REPLACE INTO removed VALUES (?,?)", (_key(gid, mid), self.clock() + TTL))
            return True

    def _known(self, conn, gid, mid):
        return bool(
            conn.execute(
                "SELECT 1 FROM items WHERE gid=? AND mid=? UNION ALL "
                "SELECT 1 FROM removed WHERE key=? AND expires>?",
                (gid, mid, _key(gid, mid), self.clock()),
            ).fetchone()
        )

    def known(self, gid, mid):
        with self._db() as conn:
            return self._known(conn, gid, mid)

    def save(
        self,
        item,
        images,
        allowed,
        *,
        collected=None,
        enqueue_intake=False,
        intake_model="qwen",
        config_version=1,
        priority_tier=None,
        source_kind=None,
        prescreen_token=None,
        qwen_inputs=None,
    ):
        """Commit a complete item (and optionally its intake job) atomically after checking consent."""
        gid, mid, at = item["gid"], item["mid"], item["at"]
        # A delayed image download must not reorder same-second QQ packages.
        collected = self.clock() if collected is None else collected
        identifier = secrets.token_hex(8)
        hashes = {key: hashlib.sha256(body).hexdigest() for key, (body, _, _) in images.items()}
        payload = json.dumps(
            dict(
                item,
                id=identifier,
                fingerprint=fingerprint(item["nodes"], hashes),
                sha256s=list(hashes.values()),
                phashes=[v[2] for v in images.values()],
            ),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        size = len(payload.encode()) + sum(len(body) for body, _, _ in images.values())
        with self._db(write=True) as conn:
            if not allowed() or at <= self.clock() - TTL or size > MAX_BYTES:
                return "skipped"
            if prescreen_token is not None and not relay_prescreen_queue.pending(conn, gid, mid, prescreen_token, owner=self.owner):
                return "skipped"
            if self._known(conn, gid, mid):
                return "duplicate"
            conn.execute(
                "INSERT INTO items(id,gid,mid,at,kind,reply,collected,payload,size,scoring_version) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (identifier, gid, mid, at, item["kind"], "", collected, payload, size, LIVE_SCORING_VERSION),
            )
            conn.executemany(
                "INSERT INTO images VALUES (?,?,?,?)",
                ((identifier, key, mime, body) for key, (body, mime, _) in images.items()),
            )
            if (
                enqueue_intake
                and self.owner
                and not item.get("excluded")
                and not item.get("incomplete")
                and item["kind"] in ("image", "forward")
                and intake_model in ("qwen", "gpt")
            ):
                now = self.clock()
                tier = (
                    int(priority_tier)
                    if priority_tier is not None
                    else (PRIORITY_HISTORY if item.get("historical") else PRIORITY_LIVE)
                )
                skind = source_kind or ("history" if item.get("historical") else "live")
                conn.execute(
                    """INSERT OR IGNORE INTO relay_evaluation_jobs(
                        id,item_id,owner,gid,rule_id,stage,model,status,attempts,max_attempts,
                        next_attempt_at,lease_owner,lease_until,config_version,context_required,
                        priority_score,manual_boost,skip_reason,error,priority_tier,source_kind,
                        last_error_code,enqueued_at,created_at,updated_at
                    ) VALUES (?,?,?,?,'','intake',?,'pending_intake',0,3,?,'',0,?,0,0,0,'','',?,?,'',?,?,?)""",
                    (
                        secrets.token_hex(10), identifier, self.owner, str(gid), intake_model,
                        now, int(config_version or 1), tier, skind, now, now, now,
                    ),
                )
            self._prune(conn)
            if not allowed():
                conn.rollback()
                return "skipped"
            relay_prescreen_queue.cancel(conn, gid, mid)
            if not conn.execute("SELECT 1 FROM items WHERE id=?", (identifier,)).fetchone():
                return "skipped"
            if qwen_inputs and enqueue_intake and intake_model == "qwen":
                policy, texts = qwen_inputs
                if texts and policy.allows_plain(item):
                    self._qwen_inputs.put(identifier, item, policy, texts)
            return "saved"
