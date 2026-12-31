"""One-use login grants. The browser gets no account credentials or SSH parameters."""

import hashlib
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

from packages.platform.read_view import read_view

FILES = {
    "gmail": "gmail/gmail-token.json",
    "chatgpt": "kurisu-search/session.json",
    "pixiv": "pixiv/cookies.txt",
}
PORTS = {"gmail": 18080, "chatgpt": 16456}
ID = re.compile(r"[a-f0-9]{48}")
LIVE = ("waiting", "opening", "browser", "checking")
LIFETIME = 600


class Invalid(ValueError):
    pass


def digest(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


class Grants:
    def __init__(self, root, clock=time.time):
        self.root = Path(root).absolute() / "secrets"
        self.folder = self.root / "kurisu-console"
        self.path = self.folder / "connections.sqlite"
        self.clock = clock

    @contextmanager
    def transaction(self):
        if self.folder.is_symlink() or self.root.is_symlink() or self.path.is_symlink():
            raise Invalid
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=4)) as c, c:
            self.path.chmod(0o600)
            c.row_factory = sqlite3.Row
            c.execute("BEGIN IMMEDIATE")
            c.execute("""CREATE TABLE IF NOT EXISTS requests(
                digest TEXT PRIMARY KEY, owner TEXT, provider TEXT, status TEXT,
                created REAL, expires REAL, stamp REAL, generation TEXT)""")
            c.execute("DELETE FROM requests WHERE stamp<?", (self.clock() - 30 * 86400,))
            c.execute(
                """UPDATE requests SET status=CASE WHEN status='checking' THEN 'uncertain'
                ELSE 'expired' END WHERE status IN ('waiting','opening','browser','checking') AND expires<=?""",
                (self.clock(),),
            )
            yield c

    def file(self, provider):
        if provider not in FILES:
            raise Invalid
        f = self.root / FILES[provider]
        if self.root.is_symlink() or f.parent.is_symlink() or f.is_symlink():
            raise Invalid
        return f

    def generation(self, provider):
        try:
            meta = self.file(provider).stat()
            if provider == "chatgpt" and meta.st_size <= 2 * 1024 * 1024:
                try:
                    record = json.loads(self.file(provider).read_bytes())
                    # Initial registration stores a host ID before the first callback.
                    if set(record) <= {"host"}:
                        return "absent"
                    if revid := record.get("revision"):
                        return digest(str(revid))
                except (ValueError, AttributeError, TypeError):
                    pass
            return digest(f"{meta.st_ino}/{meta.st_size}/{meta.st_mtime_ns}")
        except FileNotFoundError:
            return "absent"

    def configured(self, provider):
        f = self.file(provider)
        if not f.is_file() or not 0 < f.stat().st_size <= 2 * 1024 * 1024:
            return False
        if provider == "chatgpt":
            try:
                return bool(json.loads(f.read_text()).get("access_token"))
            except (ValueError, OSError, AttributeError):
                return False
        return True

    def begin(self, owner, provider, action="login", expected=None, expires_at=None):
        if provider not in FILES or action not in ("login", "check", "disconnect"):
            raise Invalid
        now = self.clock()
        until = min(now + LIFETIME, expires_at or now + LIFETIME)
        if until <= now:
            raise Invalid
        key = secrets.token_hex(24)
        with self.transaction() as c:
            if c.execute(
                "SELECT 1 FROM requests WHERE provider=? AND status IN (?,?,?,?)", (provider, *LIVE)
            ).fetchone():
                raise Invalid
            generation = self.generation(provider)
            if action != "login" and expected != generation:
                raise Invalid
            c.execute(
                "INSERT INTO requests VALUES(?,?,?,?,?,?,?,?)",
                (
                    digest(key),
                    owner,
                    provider,
                    "waiting" if action == "login" else "checking",
                    now,
                    until,
                    now,
                    generation,
                ),
            )
        return key

    def transition(self, key, provider, previous, status, owner=None):
        if not ID.fullmatch(key) or provider not in FILES:
            raise Invalid
        with self.transaction() as c:
            row = c.execute(
                "SELECT * FROM requests WHERE digest=? AND provider=?", (digest(key), provider)
            ).fetchone()
            if not row or row["status"] not in previous or owner is not None and owner != row["owner"]:
                raise Invalid
            if status in ("opening", "checking") and row["generation"] != self.generation(provider):
                raise Invalid
            c.execute(
                "UPDATE requests SET status=?,stamp=? WHERE digest=?", (status, self.clock(), digest(key))
            )

    def close_session(self, owner):
        if not self.path.is_file():
            return
        with self.transaction() as c:
            c.execute(
                "UPDATE requests SET status='cancelled' WHERE owner=? AND status IN ('waiting','opening','browser')",
                (owner,),
            )

    def waiting(self, key):
        with self.transaction() as c:
            return bool(
                c.execute(
                    "SELECT 1 FROM requests WHERE digest=? AND status='browser'", (digest(key),)
                ).fetchone()
            )

    @contextmanager
    def _snapshot(self):
        if self.folder.is_symlink() or self.root.is_symlink() or self.path.is_symlink():
            raise Invalid
        if not self.path.is_file():
            yield None
            return
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=4)) as c:
            c.row_factory = sqlite3.Row
            c.execute("BEGIN")
            yield c

    def overview(self, owner):
        out = []
        with (self._snapshot() if read_view.get() else self.transaction()) as c:
            now = self.clock()
            cutoff = now - 30 * 86400
            for provider in FILES:
                r = c and c.execute(
                    "SELECT * FROM requests WHERE provider=? AND stamp>=? ORDER BY rowid DESC LIMIT 1", (provider, cutoff)
                ).fetchone()
                last = c and c.execute(
                    "SELECT max(stamp) FROM requests WHERE provider=? AND status='success' AND stamp>=?", (provider, cutoff)
                ).fetchone()[0]
                status = r["status"] if r else "idle"
                if status in LIVE and r["expires"] <= now:
                    status = "uncertain" if status == "checking" else "expired"
                active = status in LIVE
                out.append(
                    dict(
                        provider=provider,
                        configured=self.configured(provider),
                        revision=self.generation(provider),
                        last=last,
                        status=status,
                        expires=r["expires"] if active else None,
                        own=bool(r and owner == r["owner"]),
                        stamp=r["stamp"] if r else None,
                    )
                )
        return out

    def cancel(self, provider, owner, stamp):
        with self.transaction() as c:
            if not c.execute(
                """UPDATE requests SET status='cancelled' WHERE provider=? AND owner=? AND stamp=?
                             AND status IN ('waiting','opening','browser')""",
                (provider, owner, stamp),
            ).rowcount:
                raise Invalid
