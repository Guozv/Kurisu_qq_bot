"""Immutable model choice for a logical run. Grants are deliberately never pinned."""

from contextlib import contextmanager
from contextvars import ContextVar
import time

_version = ContextVar("model_revision", default=None)


def current() -> int | None:
    return _version.get()


@contextmanager
def pinned(revision: int):
    token = _version.set(revision)
    try:
        yield
    finally:
        _version.reset(token)


def freeze(conn, bot) -> int:
    return conn.execute("SELECT coalesce(max(revision),0) FROM model_changes WHERE bot=?", (bot,)).fetchone()[
        0
    ]


def remember(conn, bot, kind, ident, *, revision=None) -> int:
    if revision is None:
        revision = current()
    if revision is None:
        revision = freeze(conn, bot)
    conn.execute(
        "INSERT OR IGNORE INTO model_pins(bot,kind,ident,revision,at) VALUES(?,?,?,?,?)",
        (bot, kind, str(ident), revision, int(time.time())),
    )
    return recall(conn, bot, kind, ident)


def recall(conn, bot, kind, ident) -> int:
    row = conn.execute(
        "SELECT revision FROM model_pins WHERE bot=? AND kind=? AND ident=?",
        (bot, kind, str(ident)),
    ).fetchone()
    return row[0] if row else 0


def forget(conn, bot, kind, ident):
    conn.execute("DELETE FROM model_pins WHERE bot=? AND kind=? AND ident=?", (bot, kind, str(ident)))
