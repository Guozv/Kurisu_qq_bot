"""Owner goal event ledger. Mutations use the caller's single SQLite transaction."""

from __future__ import annotations

import json
import secrets

from . import goal_drafts
from .goal_event_facts import extract, fingerprint, stamp

SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS agent_events(
 id TEXT PRIMARY KEY, goal TEXT NOT NULL REFERENCES agent_goals(id) ON DELETE CASCADE,
 goal_version INTEGER NOT NULL, version INTEGER NOT NULL, identity TEXT NOT NULL, digest TEXT NOT NULL,
 kind TEXT NOT NULL, title TEXT NOT NULL, notice TEXT NOT NULL, course TEXT NOT NULL,
 term TEXT NOT NULL, batch TEXT NOT NULL, scope TEXT NOT NULL,
 start REAL NOT NULL, due REAL NOT NULL, status TEXT NOT NULL, published REAL NOT NULL,
 url TEXT NOT NULL, updated REAL NOT NULL, reminder_id INTEGER NOT NULL DEFAULT 0,
 history TEXT NOT NULL DEFAULT '[]', conflict_since INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS goal_event_keys ON agent_events(goal,goal_version,kind,identity);
CREATE INDEX IF NOT EXISTS goal_event_deadlines ON agent_events(goal,goal_version,status,due);
CREATE TABLE IF NOT EXISTS agent_event_evidence(
 id TEXT PRIMARY KEY, goal TEXT NOT NULL REFERENCES agent_goals(id) ON DELETE CASCADE,
 event TEXT NOT NULL REFERENCES agent_events(id) ON DELETE CASCADE, version INTEGER NOT NULL,
 ref TEXT NOT NULL, origin TEXT NOT NULL, source INTEGER NOT NULL, kind TEXT NOT NULL,
 title TEXT NOT NULL, url TEXT NOT NULL, date TEXT NOT NULL, at REAL NOT NULL, observed REAL NOT NULL,
 start REAL NOT NULL, due REAL NOT NULL, status TEXT NOT NULL, notice TEXT NOT NULL,
 UNIQUE(event,ref));
CREATE INDEX IF NOT EXISTS goal_event_proofs ON agent_event_evidence(event,version,observed);
"""
    + goal_drafts.SCHEMA
)

_FIELDS = ("notice", "course", "term", "batch", "scope")
_CONTENT = ("kind", "title", "start", "due", "status", "identity", "digest")


def _require(s, goal, now):
    if (goal["owner"], goal["bot"]) != (s.owner_qq, s.bot_qq):
        raise PermissionError("长期目标账号已变化。")
    if goal["state"] not in {"queued", "running"} or goal["ends"] <= now:
        raise ValueError("长期目标当前不可执行。")


def _candidate(c, goal, fact):
    args = goal["id"], goal["version"], fact["kind"]
    sql = "SELECT * FROM agent_events WHERE goal=? AND goal_version=? AND kind=?"
    same = c.execute(sql + " AND identity=?", (*args, fact["identity"])).fetchone()
    if same:
        return dict(same)
    if fact["kind"] in {"进展", "附件", "赛事"}:
        return None
    # Incomplete forwards must identify one specific event. Distinct batches,
    # semesters or course codes always remain separate, even at the same time.
    matches = []
    for event in c.execute(sql, args):
        if any(event[k] and fact.get(k) and event[k] != fact[k] for k in _FIELDS):
            continue
        common = any(event[k] and event[k] == fact.get(k) for k in _FIELDS)
        if common or (event["due"] and event["due"] == fact["due"]) or fact["change"]:
            matches.append(event)
    if len(matches) == 1:
        return dict(matches[0])
    return None


def _snapshot(event):
    return {k: event[k] for k in ("version", "status", "start", "due", "updated", "title", "url")}


def _insert(c, goal, fact, now):
    event = dict(
        id=secrets.token_hex(8),
        goal=goal["id"],
        goal_version=goal["version"],
        version=1,
        updated=now,
        published=fact["evidence"]["at"],
        url=fact["evidence"]["url"],
        **{k: fact.get(k, "") for k in _CONTENT + _FIELDS},
    )
    c.execute(
        """INSERT INTO agent_events(id,goal,goal_version,version,updated,published,url,kind,title,
        start,due,status,identity,digest,notice,course,term,batch,scope)
        VALUES(:id,:goal,:goal_version,:version,:updated,:published,:url,:kind,:title,
        :start,:due,:status,:identity,:digest,:notice,:course,:term,:batch,:scope)""",
        event,
    )
    return event


def _revise(c, event, changes, now):
    history = json.loads(event["history"])
    history.append(_snapshot(event))
    event["history"] = json.dumps(history, ensure_ascii=False, separators=(",", ":"))
    if changes["status"] == "conflict":
        event["conflict_since"] = event["conflict_since"] or event["version"]
    else:
        event["conflict_since"] = 0
    event.update(changes)
    event["version"] += 1
    event["updated"] = now
    c.execute(
        """UPDATE agent_events SET version=:version,updated=:updated,published=:published,
        title=:title,notice=:notice,url=:url,start=:start,due=:due,status=:status,digest=:digest,
        history=:history,conflict_since=:conflict_since WHERE id=:id""",
        event,
    )
    c.execute(
        "UPDATE agent_goal_drafts SET status='stale',decided=? WHERE event=? AND status='pending'",
        (now, event["id"]),
    )


def _changes(event, fact, same_source):
    source = fact["evidence"]
    if event["digest"] == fact["digest"] and event["status"] == fact["status"]:
        return {}
    changes = dict(
        published=max(event["published"], source["at"]),
        url=source["url"],
        start=fact["start"],
        due=fact["due"],
        status=fact["status"],
        digest=fact["digest"],
    )
    if event["kind"] in {"进展", "附件"}:
        return dict(changes, title=fact["title"])
    if event["kind"] == "赛事" and event["status"] != "conflict":
        if same_source or (not event["due"] and fact["due"]):
            return dict(changes, notice=fact["notice"])
    official = source["kind"] == "site" and (
        fact["change"] or (same_source and source["at"] > event["published"])
    )
    if event["status"] == "cancelled" and not official:
        return {}
    if fact["status"] == "cancelled":
        return changes
    if event["status"] == "conflict" and not official:
        return {}
    if not fact["due"] and not official and not same_source and event["due"]:
        return {}
    if event["due"] == fact["due"] and event["status"] == fact["status"]:
        if not fact["start"] or event["start"] == fact["start"]:
            return {}
    if event["due"] and fact["due"] and event["due"] != fact["due"] and not official:
        return dict(changes, status="conflict", due=0, start=0)
    return changes


def _record(c, goal, fact, now, changes):
    event = _candidate(c, goal, fact)
    evidence = fact["evidence"]
    ref = fingerprint(evidence, fact["digest"], fact["change"])
    historical = False
    if event:
        if c.execute(
            "SELECT 1 FROM agent_event_evidence WHERE event=? AND ref=?",
            (event["id"], ref),
        ).fetchone():
            return
        same_source = c.execute(
            "SELECT 1 FROM agent_event_evidence WHERE event=? AND origin=? AND version=?",
            (event["id"], evidence["origin"], event["version"]),
        ).fetchone()
        # A delayed copy of an earlier announcement is supporting history,
        # never a conflicting replacement for a newer published revision.
        historical = 0 < evidence["at"] < event["published"] and (
            same_source is not None or event["version"] > 1 or fact["change"] or fact["status"] == "cancelled"
        )
        if fact["due"] and fact["due"] != event["due"] and not fact["change"]:
            historical |= any(
                previous["due"] == fact["due"] and previous["status"] == "verified"
                for previous in json.loads(event["history"])
            )
        update = {} if historical else _changes(event, fact, same_source)
        if update:
            # Keep the latest facts even for new-contest-only subscriptions.
            # A disagreement in this round also invalidates a first announcement.
            if event["kind"] == "赛事" and "仅推送有原文证据的新赛事" in goal["spec"].get("condition", ""):
                if update["status"] != "verified":
                    changes.pop(event["id"], None)
            else:
                changes.setdefault(event["id"], event["due"])
            _revise(c, event, update, now)
    else:
        event = _insert(c, goal, fact, now)
        changes[event["id"]] = 0
    proof = dict(
        **evidence,
        id=secrets.token_hex(8),
        goal=goal["id"],
        event=event["id"],
        version=event["version"],
        observed=now,
        start=fact["start"],
        due=fact["due"],
        status="historical" if historical else fact["status"],
        ref=ref,
        notice=fact.get("notice", ""),
    )
    c.execute(
        """INSERT INTO agent_event_evidence(id,goal,event,version,ref,origin,source,kind,title,url,date,
        at,observed,start,due,status,notice)
        VALUES(:id,:goal,:event,:version,:ref,:origin,:source,:kind,:title,:url,:date,
        :at,:observed,:start,:due,:status,:notice)""",
        proof,
    )


def notification(c, s, goal, identifier, old_due, now):
    event = dict(c.execute("SELECT * FROM agent_events WHERE id=?", (identifier,)).fetchone())
    draft, hint = goal_drafts.propose(c, s, goal, event, now)
    lines = [event["title"]]
    status = event["status"]
    if event["kind"] == "赛事" and status != "conflict":
        lines.append(event["notice"])
    if status == "cancelled":
        lines.append("公告已取消，已有私人 DDL 保持不变。")
    elif status == "conflict":
        lines.append("来源的截止时间有分歧，请查看证据并核对。")
        proofs = c.execute(
            """SELECT kind,due,url FROM agent_event_evidence WHERE event=? AND version>=?
            AND status='verified' AND due>0 ORDER BY version DESC,observed DESC""",
            (identifier, event["conflict_since"]),
        )
        times = set()
        for proof in proofs:
            if proof["due"] in times:
                continue
            times.add(proof["due"])
            name = {"gmail": "Gmail", "site": "教务"}.get(proof["kind"], proof["kind"])
            lines.append(f"{name} · {stamp(proof['due'])} {proof['url']}".strip())
            if len(times) == 2:
                break
    elif event["kind"] == "附件":
        lines.append("邮件仅包含附件，请单独确认读取。")
    elif status == "unclear":
        lines.append("未找到明确截止时间，待核对。")
    elif old_due and event["due"] and old_due != event["due"]:
        direction = "提前" if event["due"] < old_due else "延期"
        lines.append(f"截止{direction} · {stamp(old_due)} → {stamp(event['due'])}")
    elif event["due"]:
        lines.append("截止 " + stamp(event["due"]))
    elif event["kind"] != "赛事":
        lines.append("发现新进展。")
    if hint:
        lines.append(hint)
    if event["url"] and status != "conflict":
        lines.append(event["url"])
    return dict(
        event=identifier, version=event["version"], text="\n".join(lines), due=event["due"], draft=draft
    )


def process(c, s, goal, items, now):
    _require(s, goal, now)
    facts = [fact for item in items for fact in extract(s, goal, item, now)]
    return consolidate(c, s, goal, facts, now)


def consolidate(c, s, goal, facts, now):
    _require(s, goal, now)
    changes = {}
    # Aggregate first. Never offer a draft or send a stale first notification
    # while this very round contains a superseding or contradictory source.
    for fact in sorted(facts, key=lambda f: f["evidence"]["at"]):
        _record(c, goal, fact, now, changes)
    return [notification(c, s, goal, key, old, now) for key, old in changes.items()]


def deadlines(c, goal, now):
    return [
        row[0]
        for row in c.execute(
            """SELECT due FROM agent_events WHERE goal=? AND goal_version=?
            AND status='verified' AND due>? ORDER BY due""",
            (goal["id"], goal["version"], now),
        )
    ]


def counts(c, goal, now, blocked):
    """Use the same evidence and draft versions in the owner console and daily digests."""
    return c.execute(
        """SELECT count(*) AS total, count(*) FILTER(WHERE e.status='verified') AS verified,
        count(*) FILTER(WHERE e.status IN ('unclear','conflict')) AS open_issues,
        count(*) FILTER(WHERE e.status='conflict') AS conflicts,
        count(*) FILTER(WHERE e.status='verified' AND d.status='pending' AND d.due>?) AS pending
        FROM agent_events e LEFT JOIN agent_goal_drafts d
        ON d.event=e.id AND d.version=e.version AND d.goal_version=e.goal_version
        WHERE e.goal=? AND e.goal_version=? AND e.id NOT IN (SELECT value FROM json_each(?))""",
        (now, goal["id"], goal["version"], json.dumps(list(blocked))),
    ).fetchone()


def detail(c, s, goal, now, *, blocked=()):
    if (goal["owner"], goal["bot"]) != (s.owner_qq, s.bot_qq):
        raise PermissionError("长期目标账号已变化。")
    events = []
    for row in c.execute(
        """SELECT * FROM agent_events WHERE goal=? AND goal_version=?
        AND id NOT IN (SELECT value FROM json_each(?)) ORDER BY updated DESC,rowid DESC LIMIT 100""",
        (goal["id"], goal["version"], json.dumps(list(blocked))),
    ):
        event = dict(row)
        event.pop("identity")
        event.pop("digest")
        event["history"] = json.loads(event["history"])
        event["evidence"] = [
            dict(proof)
            for proof in c.execute(
                """SELECT id,source,kind,title,url,date,at,observed,version,due,start,notice,
                CASE WHEN version<? THEN 'historical' ELSE status END AS status
                FROM agent_event_evidence WHERE event=? ORDER BY version DESC,observed DESC LIMIT 40""",
                (event["conflict_since"], event["id"]),
            )
        ]
        events.append(event)
    drafts = [d for d in goal_drafts.pending(c, s, goal, now) if d["event"] not in blocked]
    return dict(events=events, drafts=drafts)


def decide(c, s, goal, draft_id, action, now):
    _require(s, goal, now)
    return goal_drafts.decide(c, s, goal, draft_id, action, now)


def resolve(c, s, goal, event_id, version, evidence_id, now):
    _require(s, goal, now)
    row = c.execute(
        """SELECT * FROM agent_events WHERE id=? AND version=? AND goal=? AND goal_version=?
        AND status='conflict'""",
        (event_id, version, goal["id"], goal["version"]),
    ).fetchone()
    if not row:
        raise ValueError("事件已变化，请查看最新证据。")
    evidence = c.execute(
        """SELECT * FROM agent_event_evidence WHERE event=? AND id=? AND version>=?
        AND status='verified' AND due>0""",
        (event_id, evidence_id, row["conflict_since"]),
    ).fetchone()
    if not evidence:
        raise ValueError("所选证据与当前分歧不符。")
    event = dict(row)
    _revise(
        c,
        event,
        dict(
            start=evidence["start"],
            due=evidence["due"],
            url=evidence["url"],
            status="verified",
            digest=fingerprint(evidence["start"], evidence["due"], "verified", event["title"]),
            notice=evidence["notice"] if event["kind"] == "赛事" else event["notice"],
        ),
        now,
    )
    _, hint = goal_drafts.propose(c, s, goal, event, now)
    return f"已核对截止时间 {stamp(event['due'])}。{hint}"
