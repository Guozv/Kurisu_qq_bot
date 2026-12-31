"""Read-only projection of assessments onto the two relay lanes.

Legacy labels and scores remain in SQLite. A presentation label or a category
correction is never an approval to deliver an item.
"""
from __future__ import annotations

from .relay_v2 import display_category, review_status_for


def label(intake: str | None, outbound: str | None, correction: str | None) -> str:
    # A blank intake category explicitly means "neither". Only fall back to
    # outbound for rows with *no* intake record.
    return display_category(correction or (intake if intake is not None else outbound) or "")


def state(category: str | None, status: str | None) -> str:
    return review_status_for({"category": category, "review_status": status})


def combined_status(in_cat, in_status, out_cat, out_status, old_cat=None, old_status=None) -> str:
    legacy = review_status_for({"status": "scored", "category": old_cat, "review_status": old_status})
    first, second = state(in_cat, in_status), state(out_cat, out_status)
    if "pending" in (first, second, legacy):
        return "pending"
    return second or first or legacy


def register_filters(conn):
    # Share this projection with SELECT, count and sorting, before LIMIT/OFFSET.
    conn.create_function("relay_label", 3, label, deterministic=True)
    conn.create_function("relay_status", 6, combined_status, deterministic=True)


def annotations(intake, outbound, private=None) -> dict:
    first, second = intake or private or {}, outbound or {}
    category = label(first.get("category"), second.get("category"), "")
    candidates = [(review_status_for(x), x) for x in (second, first, private or {})]
    status, source = next(((s, x) for s, x in candidates if s == "pending"),
                          next(((s, x) for s, x in candidates if s), ("", {})))
    reason = source.get("reason") or ""
    if status == "pending" and source.get("category") == "艺术创作":
        reason = "旧版写真缺少年龄或公开属性确认"
    return dict(display_category=category, review_status=status, review_reason=reason)


def annotate_jobs(conn, owner, rows) -> None:
    """Attach the applicable assessment to each queue or rule row in one query."""
    ids = {row["item_id"] for row in rows}
    if not ids:
        return
    fields = {}
    for item in conn.execute(
        "SELECT item_id,stage,rule_id,category,review_status,reason,origin FROM relay_assessments "
        f"WHERE owner=? AND item_id IN ({','.join('?' for _ in ids)}) "
        "AND status IN ('completed','legacy') AND stage IN ('intake','legacy','outbound') "
        "ORDER BY created_at DESC,rowid DESC", (owner, *ids),
    ):
        if item["origin"] != "repair":
            fields.setdefault((item["item_id"], item["stage"], item["rule_id"]), dict(item))
    for row in rows:
        key, rule = row["item_id"], row["rule_id"]
        first = fields.get((key, "intake", rule)) or fields.get((key, "intake", "")) or fields.get((key, "legacy", ""))
        second = fields.get((key, "outbound", rule))
        info = annotations(first, second, fields.get((key, "legacy", "")))
        if row["status"] == "missing_context":
            info.update(review_status="pending", review_reason=row.get("skip_reason") or "缺少关联讨论")
        if row["status"] == "category_mismatch" and (row.get("skip_reason") or "").startswith("表情包已归档"):
            row["status"] = "archived"
        row.update(info)
        if "item" in row:
            row["item"].update(info)
        if info["review_reason"] and row["status"] in ("category_mismatch", "review_pending", "skipped"):
            row["skip_reason"] = info["review_reason"]
