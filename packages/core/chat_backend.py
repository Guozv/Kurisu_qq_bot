"""Per-scope chat backend selection persisted in SQLite state."""

from __future__ import annotations

from contextlib import closing, nullcontext

from packages.core.personal_delivery import put, state

VALID_BACKENDS = ("deepseek", "gpt")
_NAMESPACE = "chat_backend"
_LABELS = {"deepseek": "DeepSeek", "gpt": "GPT"}


def _valid(value):
    return value if value in VALID_BACKENDS else None


def label(backend):
    return _LABELS.get(backend, "DeepSeek")


class ChatBackendStore:
    def __init__(self, settings, db):
        self.settings = settings
        self.db = db

    def default(self, *, conn=None) -> str:
        fallback = getattr(self.settings, "chat_backend", "deepseek")
        if fallback not in VALID_BACKENDS:
            fallback = "deepseek"
        stored = self.db.get_state(_NAMESPACE, "default") if conn is None else state(conn, _NAMESPACE, "default")
        return _valid(stored) or fallback

    def private_override(self, *, conn=None) -> str | None:
        return _valid(self.db.get_state(_NAMESPACE, "private") if conn is None else state(conn, _NAMESPACE, "private"))

    def group_override(self, group_id: int, *, conn=None) -> str | None:
        key = f"group:{int(group_id)}"
        return _valid(self.db.get_state(_NAMESPACE, key) if conn is None else state(conn, _NAMESPACE, key))

    def resolve(self, scope) -> str:
        # Read the override and its fallback from the same snapshot. Each
        # permission check still observes changes since the previous call.
        with closing(self.db.connect()) as conn:
            conn.execute("BEGIN")
            if scope.kind == "private":
                override = self.private_override(conn=conn)
            elif scope.kind == "group":
                override = self.group_override(scope.target_id, conn=conn)
            else:
                override = None
            return override or self.default(conn=conn)

    def set_default(self, backend: str):
        if backend not in VALID_BACKENDS:
            raise ValueError("Invalid chat backend")
        self.db.set_state(_NAMESPACE, "default", backend)

    def set_private(self, backend: str | None):
        if backend is None:
            self._delete("private")
            return
        if backend not in VALID_BACKENDS:
            raise ValueError("Invalid chat backend")
        self.db.set_state(_NAMESPACE, "private", backend)

    def set_group(self, group_id: int, backend: str | None, *, conn=None):
        key = f"group:{int(group_id)}"
        if backend is not None and backend not in VALID_BACKENDS:
            raise ValueError("Invalid chat backend")
        with (nullcontext(conn) if conn is not None else self.db.transaction()) as conn:
            if backend is None:
                conn.execute("DELETE FROM state WHERE namespace=? AND key=?", (_NAMESPACE, key))
            else:
                put(conn, _NAMESPACE, key, backend)

    def clear_group(self, group_id: int):
        self._delete(f"group:{int(group_id)}")

    def _delete(self, key: str):
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM state WHERE namespace=? AND key=?", (_NAMESPACE, key))

    def group_overrides(self, allowed_groups):
        result = {}
        for group_id in allowed_groups:
            override = self.group_override(group_id)
            if override:
                result[group_id] = override
        return result
