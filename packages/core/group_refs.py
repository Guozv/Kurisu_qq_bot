"""Turn-local labels for the same authorized QQ page, before any prompt trimming."""


def rows(context) -> tuple[dict, ...]:
    page = getattr(context, "image_messages", ()) or getattr(context, "messages", ())
    return tuple(page[-40:])


def target(row, context) -> int | None:
    """Follow only an explicit platform reply edge. Image rows may omit its author."""
    uid = row.get("reply_to_speaker_id")
    if type(uid) is int and uid > 0:
        return uid
    parent = row.get("reply_to_message_id")
    if parent is None or parent == "":
        return None
    for source in rows(context):
        if source.get("message_id") is not None and str(source["message_id"]) == str(parent):
            uid = source.get("speaker_id")
            return uid if type(uid) is int and uid > 0 else None
    return None


def bind(view, context, mentions=()) -> dict[str, str]:
    """Number speakers first, then people present only in reply or mention metadata."""
    page = rows(context)
    labels = {}
    for index, row in enumerate(page, 1):
        view.member(row.get("speaker_id"))
        mid = row.get("message_id")
        if mid is not None and mid != "":
            labels.setdefault(str(mid), f"M{index}")
    for row in page:
        view.member(target(row, context))
        for uid in row.get("mentioned_speaker_ids") or ():
            view.member(uid)
    for uid in mentions:
        view.member(uid)
    labels.update(bind_updates(view, getattr(context, "later_rows", ())))
    return labels


def bind_updates(view, updates):
    """Use separate stable U labels for new events, after the original M labels."""
    labels = {}
    for index, row in enumerate(updates, 1):
        view.member(row.get("speaker_id"))
        if row.get("message_id"):
            labels[str(row["message_id"])] = f"U{index}"
    for row in updates:
        for uid in row.get("mentioned_speaker_ids") or ():
            view.member(uid)
    return labels


def text_limits(lengths, budget):
    """Max-min fair allocation. Preserve short originals before sharing the remainder."""
    limits = [0] * len(lengths)
    for remaining, index in zip(
        range(len(lengths), 0, -1), sorted(range(len(lengths)), key=lengths.__getitem__)
    ):
        limits[index] = min(lengths[index], max(0, budget) // remaining)
        budget -= limits[index]
    return limits


def clip(text, limit):
    if len(text) <= limit:
        return text
    if limit < 2:
        return "…"[:limit]
    start = limit // 2
    return text[:start] + "…" + text[len(text) - (limit - start - 1) :]
