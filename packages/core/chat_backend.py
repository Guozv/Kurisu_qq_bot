"""Per-scope chat backend selection persisted in SQLite state."""

from __future__ import annotations

from contextlib import closing, nullcontext

from packages.core.personal_delivery import state
from packages.core.model_center import legacy

VALID_BACKENDS = ("deepseek", "gpt")
_NAMESPACE = "chat_backend"
_LABELS = {"qoder_cn": "Qoder CN", "deepseek": "DeepSeek", "gpt": "GPT"}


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
        stored = (
            self.db.get_state(_NAMESPACE, "default") if conn is None else state(conn, _NAMESPACE, "default")
        )
        with nullcontext(conn) if conn is not None else closing(self.db.connect()) as c:
            return (
                legacy.provider(c, self.settings.bot_qq, "global", "chat.direct")
                or _valid(stored)
                or fallback
            )

    def private_override(self, *, conn=None) -> str | None:
        with nullcontext(conn) if conn is not None else closing(self.db.connect()) as c:
            return legacy.provider(c, self.settings.bot_qq, "private", "private.chat") or _valid(
                state(c, _NAMESPACE, "private")
            )

    def group_override(self, group_id: int, *, conn=None) -> str | None:
        key = f"group:{int(group_id)}"
        with nullcontext(conn) if conn is not None else closing(self.db.connect()) as c:
            return legacy.provider(c, self.settings.bot_qq, key, "chat.direct") or _valid(
                state(c, _NAMESPACE, key)
            )

    def resolve(self, scope, *, route=True) -> str:
        # Read the override and its fallback from the same snapshot. Each
        # permission check still observes changes since the previous call.
        with closing(self.db.connect()) as conn:
            conn.execute("BEGIN")
            if scope.kind == "private":
                if (
                    scope.target_id == self.settings.owner_qq
                    and state(
                        conn, "agent_autonomous", f"{self.settings.bot_qq}:private:{scope.target_id}", {}
                    ).get("enabled")
                    is True
                ):
                    return "gpt"
                raw = _valid(state(conn, _NAMESPACE, "private"))
                override = self.private_override(conn=conn) if route else raw
            elif scope.kind == "group":
                raw = _valid(state(conn, _NAMESPACE, f"group:{scope.target_id}"))
                override = self.group_override(scope.target_id, conn=conn) if route else raw
            else:
                override = None
            base = _valid(state(conn, _NAMESPACE, "default")) or self.settings.chat_backend
            if not route or scope.kind == "private":
                return override or base
            return override or self.default(conn=conn)

    def set_default(self, backend: str):
        if backend not in VALID_BACKENDS:
            raise ValueError("Invalid chat backend")
        with self.db.transaction() as conn:
            legacy.set_backend(conn, self.settings.bot_qq, "default", backend)

    def set_private(self, backend: str | None):
        if backend is None:
            self._delete("private")
            return
        if backend not in VALID_BACKENDS:
            raise ValueError("Invalid chat backend")
        with self.db.transaction() as conn:
            legacy.set_backend(conn, self.settings.bot_qq, "private", backend)

    def set_group(self, group_id: int, backend: str | None, *, conn=None):
        key = f"group:{int(group_id)}"
        if backend is not None and backend not in VALID_BACKENDS:
            raise ValueError("Invalid chat backend")
        with nullcontext(conn) if conn is not None else self.db.transaction() as conn:
            legacy.set_backend(conn, self.settings.bot_qq, key, backend)

    def clear_group(self, group_id: int):
        self._delete(f"group:{int(group_id)}")

    def _delete(self, key: str):
        with self.db.transaction() as conn:
            legacy.set_backend(conn, self.settings.bot_qq, key, None, revoke=key.startswith("group:"))

    def group_overrides(self, allowed_groups):
        result = {}
        for group_id in allowed_groups:
            override = self.group_override(group_id)
            if override:
                result[group_id] = override
        return result
