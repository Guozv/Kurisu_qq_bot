"""Bounded message-path diagnostics without message text or third-party identities."""
import time

from nonebot.adapters.onebot.v11 import MessageEvent
from pydantic import ValidationError

from packages.core.qq_commands import split_command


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
    row = {"at": time.time(), "event_class": type(event).__name__, "post_type": post_type}
    counts = db.get_state("diagnostics", "transport_counts", {})
    counts["total"] = counts.get("total", 0) + 1
    counts[post_type] = counts.get(post_type, 0) + 1
    db.set_state("diagnostics", "transport_counts", counts)
    db.set_state("diagnostics", "last_transport_event", row)
    if (post_type == "message" and isinstance(event, MessageEvent)
            and _number(getattr(event, "self_id", 0)) == settings.bot_qq):
        db.set_state("diagnostics", "last_message_event", {**row, "bot_id": settings.bot_qq})
    if not is_owner(settings, event) or post_type not in {"message", "message_sent", "request"}:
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
