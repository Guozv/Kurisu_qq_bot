"""Shared download projection for the legacy lists and the task overview."""

from contextlib import closing
import json

from packages.core.profile_memory import ProfileError, number, state

LABELS = {
    "queued": "排队中",
    "downloading": "下载中",
    "ready": "文件已就绪",
    "failed": "失败",
    "cancelled": "已取消",
    "expired": "已过期",
    "pending": "待发送",
    "sending": "发送中",
    "sent": "已完成",
    "uncertain": "发送结果待确认",
}
PROVIDERS = ("bili", "pixiv")


def tables(c):
    return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def group_scope(c, settings, group):
    gid = number(group, zero=True)
    if gid and gid not in state(c, "access", "groups", settings.group_ids):
        raise ProfileError("该群未获准或不在当前机器人目录中。", 403)
    return gid


def sources(
    settings, gid, available, *, provider="", query="", status="", index_only=False, by_created=False
):
    """Only fixed provider names enter SQL. Target and scope must agree."""
    target = "group" if gid else "private"
    recipient = gid or settings.owner_qq
    scope = f"{settings.bot_qq}:{target}:{recipient}"
    for kind in PROVIDERS:
        if (provider and kind != provider) or kind + "_jobs" not in available:
            continue
        clauses = ["j.bot_id=?", "j.scope=?", "j.target_kind=?", "j.target_id=?"]
        args = [settings.bot_qq, scope, target, recipient]
        if not gid:
            clauses.append("j.user_id=?")
            args.append(settings.owner_qq)
        joins = """ LEFT JOIN outbox o ON o.dedupe_key=j.delivery_key
                   AND o.target_kind=j.target_kind AND o.target_id=j.target_id """
        if kind == "bili":
            identifier = "j.bvid"
            title = "coalesce(nullif(j.bvid,''),'解析中的视频')"
            if "bili_cache" in available and (query or not index_only):
                joins += " LEFT JOIN bili_cache b ON b.cache_key=j.cache_key AND j.cache_key!='' "
                title = f"coalesce(nullif(b.title,''),{title})"
        else:
            identifier = "j.pid"
            title = """coalesce(nullif(CASE WHEN json_valid(j.metadata)
                       THEN json_extract(j.metadata,'$.title') END,''),'Pixiv '||j.pid)"""
        if query:
            clauses.append(f"instr(lower({title} || ' ' || {identifier}), lower(?)) > 0")
            args.append(query)
        display = "CASE WHEN j.state='ready' AND o.status IS NOT NULL THEN o.status ELSE j.state END"
        if status == "active":
            clauses.append(display + " IN ('queued','downloading','ready','pending','sending')")
        elif status:
            clauses.append(display + "=?")
            args.append(status)
        order_field = "j.created_at" if by_created else "j.updated_at"
        fields = f"j.id AS id,'{kind}' AS kind,{display} AS state,{order_field} AS sort_time"
        if not index_only:
            fields += f""",j.updated_at AS updated,substr({title},1,240) AS title,j.created_at AS created_at,j.user_id,j.error_code,
                j.state AS original,j.cancel_requested,o.status AS delivery,
                CASE WHEN j.state='ready' THEN o.next_attempt ELSE j.next_attempt END AS next_at"""
        yield f"SELECT {fields} FROM {kind}_jobs j {joins} WHERE " + " AND ".join(clauses), args


def details(c, settings, group, available, ids):
    """Load cache titles only for the chosen page, grouped by provider."""
    for provider in PROVIDERS:
        if selected := ids.get(provider):
            sql, args = next(sources(settings, group, available, provider=provider))
            yield from c.execute(
                sql + " AND j.id IN (SELECT value FROM json_each(?))", (*args, json.dumps(selected))
            )


def public(row):
    display = row["state"]
    cancelling = row["cancel_requested"] and row["original"] == "downloading"
    return {
        "id": str(row["id"]),
        "provider": row["kind"],
        "title": str(row["title"]),
        "creator": str(row["user_id"]),
        "state": display,
        "label": "正在取消" if cancelling else LABELS.get(display, display),
        "created_at": row["created_at"],
        "error": row["error_code"],
        "can_cancel": row["original"] in {"queued", "downloading", "ready"}
        and row["delivery"] not in {"sent", "sending", "uncertain"}
        and not row["cancel_requested"],
        "can_resend": row["original"] == "ready"
        and row["delivery"] not in {"pending", "sending", "uncertain"},
    }


def page(db, settings, gid=0, query="", provider="", status="", offset=0):
    if (
        len(query) > 100
        or provider not in ("", *PROVIDERS)
        or status not in {"", "active", "failed", "sent", "cancelled", "uncertain"}
        or not 0 <= offset <= 100000
    ):
        raise ProfileError("任务筛选条件无效。")
    with closing(db.connect()) as c:
        c.execute("PRAGMA query_only=ON")
        c.execute("BEGIN")
        group = group_scope(c, settings, gid)
        parts, values = [], []
        available = tables(c)
        for sql, args in sources(
            settings,
            group,
            available,
            provider=provider,
            query=query,
            status=status,
            index_only=True,
            by_created=True,
        ):
            parts.append(sql)
            values.extend(args)
        if not parts:
            return dict(items=[], total=0, offset=offset)
        union = " UNION ALL ".join(parts)
        total = c.execute("SELECT count(*) FROM (" + union + ")", values).fetchone()[0]
        rows = c.execute(
            union + " ORDER BY sort_time DESC,kind DESC,id DESC LIMIT 50 OFFSET ?", [*values, offset]
        ).fetchall()
        ids = {kind: [r["id"] for r in rows if r["kind"] == kind] for kind in PROVIDERS}
        items = {(r["kind"], r["id"]): public(r) for r in details(c, settings, group, available, ids)}
        return dict(items=[items[r["kind"], r["id"]] for r in rows], total=total, offset=offset)
