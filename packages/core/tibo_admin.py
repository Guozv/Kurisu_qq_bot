"""Read the local announcement history without starting the poller or calling a model."""

import json
import re
from contextlib import closing
from urllib.parse import urlsplit

from packages.core.link_intent import normalize_link_url
from packages.core.profile_memory import ProfileError
from packages.core.tibo_sections import event_section
from packages.core.tibo_render import format_notice, timing_text

POST_ID = re.compile(r"[1-9][0-9]{16,19}")
STATUSES = ("pending", "waiting", "skipped", "ready", "invalid", "expired", "archived")
PREVIEWS = {
    "ok": "已生成预览",
    "skipped": "本次判断为跳过",
    "waiting": "本次分析未完成",
    "unavailable": "暂时无法分析",
    "disabled": "公告服务已关闭",
    "not_found": "找不到原帖",
}


def check_id(value):
    if not isinstance(value, str) or not POST_ID.fullmatch(value):
        raise ProfileError("原帖编号无效。")
    return value


def _object(raw):
    try:
        result = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return {}
    return result if isinstance(result, dict) else {}


def _text(value, limit=1000):
    return value[:limit].encode("utf-8", "replace").decode() if isinstance(value, str) else ""


def _timestamp(value):
    return value if type(value) in (int, float) and 0 < value < 253402214400 else None


def _items(value, limit=20):
    return [item for item in value[:limit] if isinstance(item, dict)] if isinstance(value, list) else []


def _count(value):
    return value if type(value) is int and 0 <= value < 2**53 else None


def poll_summary(conn, *, enabled, allowed):
    """Expose only public feed identifiers and counters, never fetch errors or URLs."""
    from packages.core.tibo_feed import SOURCES

    row = conn.execute("SELECT value FROM state WHERE namespace='tibo' AND key='poll'").fetchone()
    meta = _object(row[0]) if row else {}
    names = {s[0] for s in SOURCES} | {"nitter.cf", "nitter.gq", "codexreset.live"}
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'tibo_%'")
    }
    groups = 0
    if "tibo_subscriptions" in tables:
        permitted = set(allowed)
        groups = sum(r[0] in permitted for r in conn.execute("SELECT group_id FROM tibo_subscriptions"))
    stored = None
    if "tibo_posts" in tables:
        stored = _timestamp(conn.execute("SELECT max(published_at) FROM tibo_posts").fetchone()[0])
    status = meta.get("state", "awaiting_baseline")
    if status not in ("ready", "polling", "awaiting_baseline", "source_stale", "source_error", "model_error"):
        status = "unknown"
    reported = _timestamp(meta.get("latest_post_at"))
    newest = _timestamp(meta.get("source_latest_at"))
    # Older pollers stored only the last feed's maximum, even for a lagging fallback.
    if "source_latest_at" not in meta and status in ("ready", "model_error"):
        newest = reported
    latest = max(stored or 0, reported or 0) or None
    if status == "ready" and newest and latest and newest < latest:
        status = "source_stale"
    sources = []
    for item in _items(meta.get("sources")):
        name = item.get("name")
        if not isinstance(name, str) or name not in names:
            continue
        result = item.get("status")
        if result not in ("ok", "stale", "empty", "blocked", "error", "invalid"):
            result = "unknown"
        sources.append(
            dict(
                name=name,
                status=result,
                latest=_timestamp(item.get("latest")),
                count=_count(item.get("count")),
            )
        )
    source = meta.get("source")
    return {
        "enabled": enabled,
        "subscriptions": groups,
        "state": status,
        "source": source if isinstance(source, str) and source in names else "",
        "sources": sources,
        "latest_post_at": latest,
        "source_latest_at": newest,
        "pending": _count(meta.get("pending")),
        **{key: _timestamp(meta.get(key)) for key in ("last_attempt_at", "last_success_at", "next_fetch_at")},
    }


def _url(value):
    # Do not expose private query parameters, fragments, credentials or arbitrary hosts.
    if not isinstance(value, str) or len(value) > 2048:
        return ""
    try:
        url = urlsplit(normalize_link_url(re.split(r"[?#]", value, maxsplit=1)[0]))
    except ValueError:
        return ""
    if url.scheme != "https" or url.netloc != url.hostname:
        return ""
    if url.hostname in {"x.com", "twitter.com", "www.twitter.com", "www.x.com"}:
        if not re.fullmatch(r"/[A-Za-z0-9_]{1,15}/status/[1-9][0-9]{16,19}/?", url.path):
            return ""
    elif not re.fullmatch(r"(?:[a-z0-9-]+\.)*(?:openai|chatgpt)\.com", url.hostname or ""):
        return ""
    return url.geturl()


def _event(event):
    data = {
        key: _text(event.get(key)) for key in ("event_type", "phase", "headline", "previous", "time_hint")
    }
    data["section"] = event_section(event)
    previous = _text(event.get("continues"), 40).split(":")[0]
    data["previous_id"] = previous if POST_ID.fullmatch(previous) else ""
    for key in ("products", "audience", "changes", "actions", "background"):
        values = event.get(key)
        data[key] = [_text(v) for v in values[:16] if isinstance(v, str)] if isinstance(values, list) else []
    data["evidence"] = [
        {key: _text(item.get(key)) for key in ("source", "quote", "field")}
        for item in _items(event.get("evidence"))
    ]
    data["timing"] = []
    for item in _items(event.get("timing"), 5):
        timing = {key: _text(item.get(key)) for key in ("source", "quote", "label")}
        timing["display"] = timing_text(
            timing["quote"], _timestamp(item.get("published_at")), future=item.get("future") is True
        )
        data["timing"].append(timing)
    return data


def _decision(value):
    """Allow-list display fields for both persisted decisions and owner-only preview receipts."""
    d = value if isinstance(value, dict) else {}
    return {
        **{
            key: _text(d.get(key))
            for key in ("model", "kind", "phase", "summary", "timing_quote", "evidence")
        },
        "events": [_event(event) for event in _items(d.get("events"), 8)],
        "sources": [
            {
                **{key: _text(source.get(key), 100) for key in ("id", "kind", "author")},
                "url": _url(source.get("url")),
                "trusted": source.get("trusted") if type(source.get("trusted")) is bool else None,
                "published_at": _timestamp(source.get("published_at")),
            }
            for source in _items(d.get("sources"))
        ],
    }


def preview_receipt(post_id, result):
    state = result.get("state") if isinstance(result, dict) else None
    if not isinstance(state, str) or state not in PREVIEWS:
        raise ProfileError("分析结果无效。")
    decision = result.get("decision") if isinstance(result.get("decision"), dict) else {}
    return {
        "message": PREVIEWS[state] + "，未发送或更改历史记录。",
        "data": {
            "post_id": post_id,
            "state": state,
            "body": _text(result.get("body"), 16000),
            "reason": _text(result.get("reason") or decision.get("reason")),
            "decision": _decision(decision),
        },
    }


def _history(conn):
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'tibo_%'")
    }
    if "tibo_posts" not in tables:
        return None
    review = "tibo_reviews" in tables
    fields = (
        "r.status, r.reason, r.model, r.metadata, r.attempts, r.next_attempt, r.updated_at"
        if review
        else "NULL status, '' reason, '' model, '' metadata, 0 attempts, NULL next_attempt, NULL updated_at"
    )
    join = "LEFT JOIN tibo_reviews r ON p.post_id=r.post_id" if review else ""
    # Legacy decisions predate reviews. Unclassified baseline posts are not a pending backlog.
    return f"""
        WITH posts AS (SELECT p.*, {fields} FROM tibo_posts p {join}),
        history AS (
            SELECT *, CASE
                WHEN status IN ('pending','waiting','skipped','ready','invalid','expired','archived') THEN status
                WHEN status='baseline' THEN NULL
                WHEN json_valid(decision) THEN CASE json_type(decision,'$.notify')
                    WHEN 'true' THEN 'ready' WHEN 'false' THEN 'skipped' END
            END AS review_status FROM posts
        )
    """


def _summary(row, decision):
    events = _items(decision.get("events"), 8)
    first = events[0] if events else {}
    title = _text(first.get("headline")) or _text(decision.get("summary")) or _text(row["text"])
    return {
        "post_id": row["post_id"],
        "published_at": _timestamp(row["published_at"]),
        "title": " ".join(title.split())[:120],
        "kind": _text(first.get("event_type") or decision.get("kind"), 40),
        "phase": _text(first.get("phase") or decision.get("phase"), 40),
        "event_count": len(events),
        "sections": list(dict.fromkeys(event_section(e) for e in events or [decision]))
        if decision.get("notify") is True
        else [],
        "status": row["review_status"],
        **({"reason": _text(row["reason"])} if row["review_status"] == "archived" else {}),
    }


def history(db, status="", offset=0, limit=12):
    if (status and status not in STATUSES) or not 0 <= offset <= 1000000 or not 1 <= limit <= 50:
        raise ProfileError("请检查公告筛选条件和页码。")
    with closing(db.connect()) as conn:
        query = _history(conn)
        if not query:
            return {"items": [], "has_more": False}
        rows = conn.execute(
            query
            + """
            SELECT post_id,published_at,text,decision,review_status,reason FROM history
            WHERE review_status IS NOT NULL AND (?='' OR review_status=?)
            ORDER BY published_at DESC,post_id DESC LIMIT ? OFFSET ?
        """,
            (status, status, limit + 1, offset),
        ).fetchall()
    return {
        "items": [_summary(r, _object(r["decision"])) for r in rows[:limit]],
        "has_more": len(rows) > limit,
    }


def detail(db, post_id):
    from packages.core.tibo_feed import restore_post

    check_id(post_id)
    with closing(db.connect()) as conn:
        query = _history(conn)
        row = (
            conn.execute(
                query + "SELECT * FROM history WHERE post_id=? AND review_status IS NOT NULL", (post_id,)
            ).fetchone()
            if query
            else None
        )
        if not row:
            raise ProfileError("找不到这条公告记录。", 404)
        queued = None
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tibo_deliveries'"
        ).fetchone():
            queued = conn.execute(
                "SELECT body,queued_at FROM tibo_deliveries WHERE post_id=? ORDER BY queued_at DESC LIMIT 1",
                (post_id,),
            ).fetchone()
    decision = _object(row["decision"])
    post = restore_post(row, _object(row["metadata"]))
    item = _summary(row, decision)
    body = _text(queued["body"], 16000) if queued else ""
    if not queued and decision.get("notify") is True and item["published_at"]:
        try:
            body = _text(format_notice(post, decision), 16000)
        except (KeyError, ValueError, TypeError, IndexError, AttributeError, OverflowError):
            # Historical records may predate the current renderer.
            pass
    return {
        **item,
        "text": _text(row["text"], 6000),
        "quoted_text": _text(row["quoted_text"], 6000),
        "truncated": bool(row["truncated"]),
        "quoted_author": _text(post.quoted_author, 80),
        "quote_url": _url(post.quote_url),
        "reply_url": _url(post.reply_url),
        "links": [url for link in post.links if (url := _url(link))],
        "quote_links": [url for link in post.quote_links if (url := _url(link))],
        "attempts": row["attempts"] if type(row["attempts"]) is int else 0,
        "next_attempt": _timestamp(row["next_attempt"]),
        "updated_at": _timestamp(row["updated_at"] or row["classified_at"]),
        "model": _text(row["model"] or decision.get("model"), 250),
        "reason": _text(row["reason"] or decision.get("reason")),
        "decision": _decision(decision),
        "queued_at": _timestamp(queued["queued_at"]) if queued else None,
        "body": body,
    }
