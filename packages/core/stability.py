"""Owner diagnostics. Never record a request body, prompt, URL, QQ receipt or response."""
from collections import Counter, defaultdict
from contextlib import closing
import json
import time

from packages.core import personal_delivery as delivery
from packages.core.gpt_recovery import KINDS

SCHEMA = """CREATE TABLE IF NOT EXISTS gpt_transport(
 bot INTEGER, owner INTEGER, at REAL, source TEXT, outcome TEXT, reused INTEGER,
 tcp_ms REAL, tls_ms REAL, first_ms REAL, total_ms REAL);
CREATE INDEX IF NOT EXISTS gpt_transport_time ON gpt_transport(at);
"""
REASONS = {"offline", "revoked", "timeout", "no_receipt", "cancelled", "rejected", "adapter", "empty"}
SOURCES = {"private", "group", "auto", "research", "patrol", "mail", "briefing", "other"}


def _source():
    from packages.core.agent_metrics import TRACE, RUN
    from packages.core.reasoning_turn import _active
    from packages.core.gpt_recovery import CURRENT
    job = RUN.get() or {}
    if job.get("kind") in ("patrol", "watch", "github"):
        return "patrol"
    if job.get("kind"):
        return "research"
    turn = _active.get()
    if turn:
        return "auto" if turn.automatic else turn.scope.kind
    if CURRENT.get():
        return "private"
    trace = TRACE.get()
    kind = trace[1] if trace else ""
    return {"agent": "research", "direct": "group", "monitor": "patrol",
            "auto": "auto", "mail": "mail", "briefing": "briefing"}.get(kind, "other")


def observe_gpt(c, now, kind, reused, *times):
    cfg = delivery.state(c, "personal_delivery", "active", {})
    if not cfg.get("bot") or not cfg.get("owner"):
        return
    source = _source()
    c.execute("DELETE FROM gpt_transport WHERE at<?", (now - 30 * 86400,))
    c.execute(
        "INSERT INTO gpt_transport VALUES(?,?,?,?,?,?,?,?,?,?)",
        (cfg["bot"], cfg["owner"], now, source if source in SOURCES else "other",
         kind if kind in KINDS or kind == "ok" else "unknown", int(bool(reused)),
         *(round(t, 1) if type(t) in (int, float) and 0 <= t <= 1e8 else None for t in times)),
    )


def _quantiles(values):
    data = sorted(x for x in values if x is not None)
    if not data:
        return None
    return {"p50": round(data[(len(data)-1)//2]), "p95": round(data[(len(data)*95-1)//100])}


def _network(c, scope, since):
    groups = defaultdict(list)
    if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='gpt_transport'").fetchone():
        for row in c.execute("SELECT * FROM gpt_transport WHERE bot=? AND owner=? AND at>=?", (*scope, since)):
            groups[row["source"] if row["source"] in SOURCES else "other"].append(row)
    return [
        dict(source=source, total=len(rows), success=sum(r["outcome"] == "ok" for r in rows),
             reused=sum(r["reused"] for r in rows),
             errors=dict(Counter(r["outcome"] if r["outcome"] in KINDS else "unknown"
                                 for r in rows if r["outcome"] != "ok")),
             timing={k: _quantiles(r[k] for r in rows) for k in ("tcp_ms", "tls_ms", "first_ms", "total_ms")})
        for source, rows in sorted(groups.items())
    ]


def _chat(c, s, since):
    groups = delivery.state(c, "access", "groups", s.group_ids) or []
    valid = {f"{s.bot_qq}:group:{g}" for g in groups if type(g) is int} | {f"{s.bot_qq}:private:{s.owner_qq}"}
    counts = Counter()
    reasons = Counter()
    for row in c.execute("SELECT scope,state,receipts,metrics FROM chat_deliveries WHERE created_at>=?", (since,)):
        if row["scope"] not in valid:
            continue
        metrics = json.loads(row["metrics"] or "{}")
        status = row["state"]
        if status != "sent" and json.loads(row["receipts"] or "[]"):
            status = "partial"
        counts[status if status in {"partial","sent","generated","failed","uncertain"} else "uncertain"] += 1
        counts["retry"] += int(bool(metrics.get("qq_retry")))
        counts["duplicates"] += int(metrics.get("qq_duplicates", 0))
        reason = metrics.get("qq_reason")
        if reason:
            reasons[reason if reason in REASONS else "unknown"] += 1
    return dict(counts=counts, errors=reasons)


def _outbox(c, s, scope, since):
    totals, issues = defaultdict(Counter), []
    for row in c.execute(
        """SELECT o.*,p.kind AS category FROM outbox o JOIN personal_packages p ON p.token=o.body
        WHERE p.bot=? AND p.owner=? AND o.target_kind='private' AND o.target_id=?
          AND o.dedupe_key LIKE 'personal:%' AND o.created_at>=? ORDER BY o.created_at DESC""",
        (*scope, s.owner_qq, since),
    ):
        kind = row["category"]
        category = ("file" if row["message_format"] == "file" else
                    "report" if kind in {"agent","workflow","workflow_partial"} else
                    kind if kind in {"patrol", "briefing", "mail", "mail_read"} else "other")
        status = row["status"]
        totals[category][status if status in {"sent","failed","uncertain","pending","sending","expired"} else "other"] += 1
        if status not in ("failed", "uncertain") or len(issues) >= 50:
            continue
        if delivery.lookup(c, s, row) and not c.execute(
            "SELECT 1 FROM outbox WHERE body=? AND dedupe_key LIKE 'personal:%:fallback' "
            "AND status IN ('pending','sending','sent','uncertain') AND id<>?", (row["body"],row["id"])
        ).fetchone():
            issues.append(dict(id=row["id"], kind=category, at=row["created_at"], status=status,
                               part=row["dedupe_key"].split(":")[-1], attempts=row["attempts"]))
    return dict(totals=totals, issues=issues)


def dashboard(settings, db, hours=24):
    with closing(db.connect()) as c:
        c.execute("BEGIN")
        if not delivery.route(c, settings):
            return {}
        since = time.time() - hours * 3600
        scope = settings.bot_qq, settings.owner_qq
        return dict(hours=hours, network=_network(c, scope, since), chat=_chat(c, settings, since),
                    outbox=_outbox(c, settings, scope, since))
