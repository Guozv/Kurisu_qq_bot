"""Short lived, per-bot QQ material. Nothing in this DB belongs in bot.sqlite3."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import stat
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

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
"""

_SELECT = """SELECT i.payload,i.excluded,a.expires,a.body AS related FROM items i
 LEFT JOIN attachments a ON a.item_id=i.id"""


def _key(gid, mid):
    return hashlib.sha256(f"{gid}:{mid}".encode()).hexdigest()


def _item(row, now):
    if row is not None:
        item = dict(json.loads(row["payload"]), excluded=bool(row["excluded"]), reply="")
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
        self.zone = ZoneInfo(getattr(settings, "timezone", "Asia/Hong_Kong"))
        self.path = settings.data_dir / "relay" / f"{int(settings.bot_qq)}.sqlite3"
        self._ready = False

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
    def _db(self, *, write=False):
        if not self._ready:
            self._prepare()
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA secure_delete=ON")
            conn.execute("PRAGMA temp_store=MEMORY")
            if not self._ready:
                conn.executescript(_SCHEMA)
                self._ready = True
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _prune(self, conn):
        now = self.clock()
        conn.execute("DELETE FROM items WHERE at<=?", (now - TTL,))
        conn.execute("DELETE FROM removed WHERE expires<=?", (now,))
        conn.execute(
            "UPDATE attachments SET body=NULL,deps='[]' WHERE expires<=? AND body IS NOT NULL", (now,)
        )
        excess = conn.execute("SELECT bytes FROM usage WHERE id=1").fetchone()[0] - MAX_BYTES
        while excess > 0:
            rows = conn.execute("SELECT id,size FROM items ORDER BY at,collected,rowid LIMIT 256").fetchall()
            for row in rows:
                conn.execute("DELETE FROM items WHERE id=?", (row["id"],))
                excess -= row["size"]
                if excess <= 0:
                    break

    def prune(self):
        with self._db(write=True) as conn:
            self._prune(conn)

    def stats(self):
        now = self.clock()
        start = datetime.fromtimestamp(now, self.zone).replace(hour=0, minute=0, second=0, microsecond=0)
        with self._db() as conn:
            return dict(
                conn.execute(
                    "SELECT count(*) AS count,coalesce(sum(size),0) AS bytes, "
                    "count(*) FILTER (WHERE collected>=?) AS today_collected "
                    "FROM items WHERE kind IN ('image','forward') AND at>?",
                    (start.timestamp(), now - TTL),
                ).fetchone()
            )

    def list(self, gid=None, *, query="", kind="", offset=0, limit=40, since=0):
        cutoff = self.clock() - TTL
        where, args = " WHERE i.kind IN ('image','forward') AND i.at>? AND i.at>=?", [cutoff, since]
        if gid is not None:
            where += " AND i.gid=?"
            args.append(str(gid))
        if kind:
            where += " AND i.kind=?"
            args.append(kind)
        if query:
            where += """ AND (instr(lower(json_extract(i.payload,'$.name')),lower(?))
              OR json_extract(i.payload,'$.uid')=? OR i.mid=?
              OR EXISTS (SELECT 1 FROM json_each(i.payload,'$.nodes') n
                         WHERE instr(lower(json_extract(n.value,'$.text')),lower(?))))"""
            args += [query] * 4
        with self._db() as conn:
            total = conn.execute("SELECT count(*) FROM items i" + where, args).fetchone()[0]
            rows = conn.execute(
                _SELECT + where + " ORDER BY i.at DESC,i.collected DESC,i.rowid DESC LIMIT ? OFFSET ?",
                [*args, max(0, limit), max(0, offset)],
            )
            return [_item(row, self.clock()) for row in rows], total

    def get(self, item_id):
        cutoff = self.clock() - TTL
        with self._db() as conn:
            return _item(
                conn.execute(_SELECT + " WHERE i.id=? AND i.at>?", (item_id, cutoff)).fetchone(), self.clock()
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
                "WHERE i.kind IN ('image','forward') AND i.gid=? AND m.id=? AND i.at>?",
                (str(gid), image_id, self.clock() - TTL),
            ).fetchone()
            return tuple(row) if row else None

    def exclude(self, item_id, excluded: bool):
        with self._db(write=True) as conn:
            return bool(
                conn.execute(
                    "UPDATE items SET excluded=? WHERE id=? AND at>?",
                    (int(excluded), item_id, self.clock() - TTL),
                ).rowcount
            )

    def _remove(self, conn, gid, mid):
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
            if active or conn.execute("SELECT 1 FROM items WHERE gid=? AND mid=?", (gid, mid)).fetchone():
                self._remove(conn, gid, mid)

    def clear(self, gid):
        with self._db(write=True) as conn:
            return conn.execute("DELETE FROM items WHERE gid=?", (str(gid),)).rowcount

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

    def save(self, item, images, allowed, *, collected=None):
        """Commit a complete item atomically with all its media, after checking consent again."""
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
            if self._known(conn, gid, mid):
                return "duplicate"
            conn.execute(
                "INSERT INTO items(id,gid,mid,at,kind,reply,collected,payload,size) VALUES (?,?,?,?,?,?,?,?,?)",
                (identifier, gid, mid, at, item["kind"], "", collected, payload, size),
            )
            conn.executemany(
                "INSERT INTO images VALUES (?,?,?,?)",
                ((identifier, key, mime, body) for key, (body, mime, _) in images.items()),
            )
            self._prune(conn)
            if not allowed():
                conn.rollback()
                return "skipped"
            return (
                "saved"
                if conn.execute("SELECT 1 FROM items WHERE id=?", (identifier,)).fetchone()
                else "skipped"
            )
