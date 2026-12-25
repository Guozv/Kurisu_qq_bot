"""Bounded message-path diagnostics without message text or third-party identities."""
import json
import time

from nonebot.adapters.onebot.v11 import MessageEvent
from pydantic import ValidationError

from packages.core.qq_commands import split_command

_META_FLUSH_INTERVAL = 15.0
_META_STATE_MAX = 64
_meta_state: dict[tuple[str, int], dict] = {}


POST_TYPES = {"message", "message_sent", "request", "notice", "meta_event"}
MESSAGE_TYPES = {"private", "group"}
COMMANDS = {"help", "ping", "status", "web"}
STRUCTURAL_FIELDS = {
    "time", "self_id", "post_type", "sub_type", "user_id", "message_type", "message_id",
    "message", "original_message", "raw_message", "font", "sender", "to_me", "reply",
    "group_id", "meta_event_type", "notice_type", "request_type", "status", "interval",
}
ERROR_FIELDS = STRUCTURAL_FIELDS | {"type", "data", "text", "qq", "nickname", "card", "id"}


def _number(value):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def is_owner(settings, event):
    return (settings.owner_qq > 0 and _number(getattr(event, "self_id", 0)) == settings.bot_qq
            and _number(getattr(event, "user_id", 0)) == settings.owner_qq)


def _classification(value, allowed):
    return value if isinstance(value, str) and value in allowed else "other"


def _command(event):
    # Only a small fixed command enum is persisted; arbitrary text is discarded.
    try:
        text = event.get_plaintext()
    except Exception:
        text = getattr(event, "raw_message", "")
    if not isinstance(text, str):
        return "other"
    command, _ = split_command(text)
    if text.casefold().split(maxsplit=1)[:1] == ["-help"]:
        command = "help"
    return command if command in COMMANDS else "other"


def owner_phase(db, settings, event, stage, *, error_type=None, parts_sent=None, parts_total=None):
    if not is_owner(settings, event):
        return
    row = {
        "at": time.time(), "bot_id": settings.bot_qq, "owner_id": settings.owner_qq,
        "event_class": type(event).__name__, "post_type": _classification(getattr(event, "post_type", None), POST_TYPES),
        "message_type": _classification(getattr(event, "message_type", None), MESSAGE_TYPES),
        "command": _command(event), "stage": stage,
    }
    if error_type:
        row["error_type"] = error_type
    if parts_sent is not None:
        row["parts_sent"] = parts_sent
    if parts_total is not None:
        row["parts_total"] = parts_total
    db.set_state("diagnostics", "last_owner_message", row)


def observe_event(db, settings, event):
    post_type = _classification(getattr(event, "post_type", None), POST_TYPES)
    now = time.time()
    mono = time.monotonic()
    key = (str(db.path), id(db))
    owner_event = is_owner(settings, event)
    row = {"at": now, "event_class": type(event).__name__, "post_type": post_type}
    if post_type == "meta_event" and not owner_event:
        entry = _meta_state.get(key)
        if entry is not None and mono - entry["last_flush"] < _META_FLUSH_INTERVAL:
            entry["pending"] += 1
            entry["last_row"] = row
            return
    pending_meta = _meta_state.get(key, {}).get("pending", 0)
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT value FROM state WHERE namespace='diagnostics' AND key='transport_counts'"
        ).fetchone()
        counts = json.loads(existing[0]) if existing else {}
        counts["total"] = counts.get("total", 0) + pending_meta + 1
        if pending_meta > 0:
            counts["meta_event"] = counts.get("meta_event", 0) + pending_meta
        counts[post_type] = counts.get(post_type, 0) + 1
        conn.execute(
            "INSERT INTO state VALUES ('diagnostics','transport_counts',?) "
            "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
            (json.dumps(counts, ensure_ascii=False),),
        )
        conn.execute(
            "INSERT INTO state VALUES ('diagnostics','last_transport_event',?) "
            "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
            (json.dumps(row, ensure_ascii=False),),
        )
        if (post_type == "message" and isinstance(event, MessageEvent)
                and _number(getattr(event, "self_id", 0)) == settings.bot_qq):
            conn.execute(
                "INSERT INTO state VALUES ('diagnostics','last_message_event',?) "
                "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
                (json.dumps({**row, "bot_id": settings.bot_qq}, ensure_ascii=False),),
            )
    if len(_meta_state) >= _META_STATE_MAX and key not in _meta_state:
        _meta_state.pop(next(iter(_meta_state)))
    _meta_state[key] = {"last_flush": mono, "pending": 0, "last_row": None}
    if not owner_event or post_type not in {"message", "message_sent", "request"}:
        return
    owner_phase(db, settings, event, "received")
    if post_type == "message" and not isinstance(event, MessageEvent):
        raw = event.model_dump()
        meta = db.get_state("diagnostics", "last_owner_message")
        meta["present_fields"] = sorted(STRUCTURAL_FIELDS.intersection(raw))
        try:
            MessageEvent.model_validate(raw)
        except ValidationError as exc:
            meta["validation_errors"] = [
                {"loc": [part if isinstance(part, int) or part in ERROR_FIELDS else "other" for part in error["loc"]],
                 "type": error["type"]}
                for error in exc.errors(include_input=False, include_url=False)[:10]
            ]
        db.set_state("diagnostics", "last_owner_message", meta)


def flush_diagnostics(db) -> None:
    """Persist any buffered meta_event counts and timestamp before graceful shutdown."""
    key = (str(db.path), id(db))
    entry = _meta_state.get(key)
    if not entry or entry.get("pending", 0) <= 0:
        return
    pending = int(entry["pending"])
    last_row = entry.get("last_row")
    with db.transaction() as conn:
        existing = conn.execute(
            "SELECT value FROM state WHERE namespace='diagnostics' AND key='transport_counts'"
        ).fetchone()
        counts = json.loads(existing[0]) if existing else {}
        counts["total"] = counts.get("total", 0) + pending
        counts["meta_event"] = counts.get("meta_event", 0) + pending
        conn.execute(
            "INSERT INTO state VALUES ('diagnostics','transport_counts',?) "
            "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
            (json.dumps(counts, ensure_ascii=False),),
        )
        if last_row is not None:
            conn.execute(
                "INSERT INTO state VALUES ('diagnostics','last_transport_event',?) "
                "ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
                (json.dumps(last_row, ensure_ascii=False),),
            )
    entry["pending"] = 0
    entry["last_row"] = None
    entry["last_flush"] = time.monotonic()
