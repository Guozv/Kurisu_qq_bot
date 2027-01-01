"""Persist QQ withdrawals by bot, group and original message. No captions or media handles."""

import json
from contextlib import closing

from .message_images import _message_id

_NAMESPACE = "group_image_recall"


def withdrawn(conn, scope_key, mids):
    """Look up only the bounded set of IDs in the current page or request."""
    ids = {mid for value in mids if (mid := _message_id(value))}
    if not ids:
        return set()
    return {
        row[0]
        for row in conn.execute(
            "SELECT m.value FROM json_each(?) m WHERE EXISTS ("
            "SELECT 1 FROM state WHERE namespace=? AND key=? || m.value)",
            (json.dumps(list(ids)), _NAMESPACE, scope_key + ":"),
        )
    }


def blocked(db, scope, *mids):
    if scope.kind != "group" or not any(mids):
        return False
    with closing(db.connect()) as conn:
        return bool(withdrawn(conn, scope.key, mids))


def strip(history, removed):
    """Detach only withdrawn sources, preserving order, ownership and shared bytes."""
    detached = set()
    changed = False
    for row in history:
        ids, sources = row.get("image_ids", []), row.get("image_sources", [])
        if not (ids or sources):
            continue
        mids = [_message_id(p.get("message_id")) for p in sources] or [_message_id(row.get("message_id"))]
        if not removed.intersection(mids):
            continue
        changed = True
        detached.update(ids)
        keep = [i for i, mid in enumerate(mids) if mid not in removed]
        for field, values in (("image_ids", ids), ("image_sources", sources)):
            filtered = [values[i] for i in keep if i < len(values)]
            if filtered:
                row[field] = filtered
            else:
                row.pop(field, None)
    if not changed:
        return None
    return detached - {key for row in history for key in row.get("image_ids", ())}


def filter_cached(conn, scope, history):
    """Use the same transaction that commits the image references, including late receipts."""
    if scope.kind == "group":
        ids = {source.get("message_id") for row in history for source in row.get("image_sources", ())}
        ids.update(row.get("message_id") for row in history if row.get("image_ids"))
        if removed := withdrawn(conn, scope.key, ids):
            strip(history, removed)


def record(db, settings, event):
    """Mark immediately, without waiting for an in-flight chat or image download."""
    bot, gid = getattr(event, "self_id", None), getattr(event, "group_id", None)
    mid = _message_id(getattr(event, "message_id", None))
    if (
        getattr(event, "notice_type", None) != "group_recall"
        or bot != settings.bot_qq
        or type(gid) is not int
        or gid <= 0
        or not mid
    ):
        return
    scope = f"{bot}:group:{gid}"
    with db.transaction() as conn:
        groups = conn.execute("SELECT value FROM state WHERE namespace='access' AND key='groups'").fetchone()
        if gid not in (json.loads(groups[0]) if groups else settings.group_ids):
            return
        conn.execute("INSERT OR IGNORE INTO state VALUES(?,?,?)", (_NAMESPACE, f"{scope}:{mid}", "true"))
        row = conn.execute("SELECT messages FROM conversations WHERE scope=?", (scope,)).fetchone()
        if not row:
            return
        history = json.loads(row[0])
        orphaned = strip(history, {mid})
        if orphaned is not None:
            conn.execute(
                "UPDATE conversations SET messages=? WHERE scope=?",
                (json.dumps(history, ensure_ascii=False), scope),
            )
            # Revoke access inside this transaction. Physical cleanup then takes the file lock.
            conn.executemany(
                "DELETE FROM chat_images WHERE scope=? AND image_id=?", [(scope, k) for k in orphaned]
            )
            return orphaned
