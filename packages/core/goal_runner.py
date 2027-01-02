"""One leased goal round. Only structured facts can survive a restart before the join."""

from __future__ import annotations

import asyncio
from contextlib import closing
from functools import partial
import json

from packages.core.model_center import pins
from . import goal_delivery, goal_events, goal_followups, goal_graph, goal_tools, goal_planner
from .agent_metrics import BudgetExceeded
from .agent_store import Stale, packed
from .goal_event_facts import extract
from .goal_mail import MailExpired
from .link_reader import LinkReadUnavailable
from .websearch import SearchUnavailable
from .goal_reasoning import SEARCH_SKIPPED, SearchSkipped, ask as _ask, plan as _plan
from .goal_schedule import schedule
from .goal_store import blocked_events, current, ddl_deadlines, stop
from .site_reader import SiteExpired

_LOGIN = "登录失效，请重新登录后手动检查"
_RETRY = "暂时无法读取，将退避重试"
_LIMIT = "本轮预算已用完，待后续补查"


def _require(c, app, g):
    now = app.goals.clock()
    if not current(c, app.settings, g, now):
        raise Stale
    return now


def _remaining(c, g, now):
    row = c.execute(
        "SELECT elapsed,charged_at FROM agent_goal_runs WHERE goal=? AND run=?", (g["id"], g["run"])
    ).fetchone()
    return 1800 - row["elapsed"] - max(0, now - row["charged_at"])


def _live(app, g):
    with closing(app.db.connect()) as c:
        c.execute("BEGIN")
        now = app.goals.clock()
        return current(c, app.settings, g, now) and _remaining(c, g, now) > 0


async def _heartbeat(app, g):
    while True:
        await asyncio.sleep(25)
        with app.db.transaction() as c:
            now = _require(c, app, g)
            if _remaining(c, g, now) <= 0:
                raise TimeoutError
            c.execute("UPDATE agent_goals SET until_at=? WHERE id=?", (now + 90, g["id"]))


def _pending(c, g, now):
    rows = c.execute(
        """SELECT s.idx,s.checkpoint FROM agent_goal_sources s LEFT JOIN agent_goal_stage t
        ON t.goal=s.goal AND t.run=? AND t.idx=s.idx
        WHERE s.goal=? AND s.deadline<=? AND s.reason!=? AND t.idx IS NULL""",
        (g["run"], g["id"], now, _LOGIN),
    )
    return {r["idx"]: json.loads(r["checkpoint"]) for r in rows}


def _stage(c, g, index, facts, mark):
    c.execute(
        "INSERT INTO agent_goal_stage VALUES(?,?,?,?,?)",
        (g["id"], g["run"], index, packed(facts) if facts is not None else None, packed(mark)),
    )


async def source_facts(app, goal, items, ask):
    from packages.agent.goal_screen import select

    selected = await select(app.settings, goal["spec"], items, ask)
    return [f for row in selected for f in extract(app.settings, goal, row, app.goals.clock())]


async def _read(app, g, i, previous, ask):
    sources = g["spec"]["sources"]
    source = sources[i] if i < len(sources) else None
    with app.db.transaction() as c:
        now = _require(c, app, g)
        if source and not goal_tools.allowed(c, app.settings, source):
            _stage(c, g, i, None, _LOGIN)
            return
        # Charge before any I/O. Neither cancellation nor an expired lease refunds a step.
        if (
            _remaining(c, g, now) <= 0
            or not c.execute(
                "UPDATE agent_goal_runs SET tools=tools+1 WHERE goal=? AND run=? AND tools<20 AND replans<=3",
                (g["id"], g["run"]),
            ).rowcount
        ):
            _stage(c, g, i, None, _LIMIT)
            return
    try:
        if source:
            items, mark = await goal_tools.read(app, g, i, source, previous, partial(_live, app, g), ask)
        else:
            with closing(app.db.connect()) as c:
                c.execute("BEGIN")
                now = _require(c, app, g)
                items, mark = goal_graph.linked(c, app.settings, app.db, g, i, previous, now=now)
        facts = await source_facts(app, g, items, partial(ask, source_index=i))
    except SearchSkipped:
        return  # The timed-out read already has a durable checkpoint.
    except (SiteExpired, MailExpired):
        facts, mark = None, _LOGIN
    except BudgetExceeded:
        facts, mark = None, _LIMIT
    except PermissionError:
        raise
    except (ValueError, OSError, Stale, LinkReadUnavailable, SearchUnavailable):
        facts, mark = None, _RETRY
    with app.db.transaction() as c:
        now = _require(c, app, g)
        if _remaining(c, g, now) <= 0:
            facts, mark = None, _LIMIT
        if source and not goal_tools.allowed(c, app.settings, source):
            facts, mark = None, _LOGIN
        _stage(c, g, i, facts, mark)


async def _collect(app, g):
    with app.db.transaction() as c:
        now = _require(c, app, g)
        # A morning review must not advance or consume a source's next slot.
        pending = {} if g.get("review_only") else _pending(c, g, now)
        has_stage = bool(c.execute(
            "SELECT 1 FROM agent_goal_stage WHERE goal=? AND run=? LIMIT 1", (g["id"], g["run"])
        ).fetchone())
        try:
            order = [i for i in goal_graph.sequence(c, g) if i in pending]
        except ValueError as exc:
            raise PermissionError("依赖关系不符合授权。") from exc
    ask = partial(_ask, app, g)

    async def propose(*args, **kwargs):
        # The planner summarizes the whole ledger. Never forward an aggregate
        # containing evidence from an expired account.
        with closing(app.db.connect()) as c:
            c.execute("BEGIN")
            _require(c, app, g)
            if blocked_events(c, app.settings, g):
                raise BudgetExceeded("来源登录已失效，仅进行本地进度核对。")
        return await ask(*args, **kwargs)

    indexes = await _plan(app, g, order, propose)
    if (
        not isinstance(indexes, list)
        or any(type(i) is not int or i not in order for i in indexes)
        or len(set(indexes)) != len(indexes)
    ):
        raise PermissionError("来源不在本轮授权范围。")
    preferred = []
    if not g.get("review_only"):
        indexes = await goal_planner.arrange(app, g, indexes, propose, resume=has_stage)
        if (
            not isinstance(indexes, list)
            or any(type(i) is not int for i in indexes)
            or sorted(indexes) != sorted(order)
        ):
            raise PermissionError("工具计划超出本轮授权范围。")
        with closing(app.db.connect()) as c:
            c.execute("BEGIN")
            now = _require(c, app, g)
            preferred = goal_followups.priorities(c, g, now, blocked=blocked_events(c, app.settings, g))
        indexes = [i for i in preferred if i in pending] + [i for i in indexes if i not in preferred]
    remaining = list(indexes)
    while remaining:
        # Keep deadline-driven follow-ups first. The rest can be reordered from
        # actual observations, including those staged by a previous lease.
        if (len(remaining) >= 2 and remaining[0] not in preferred
                and (len(remaining) < len(indexes) or has_stage)):
            planned = await goal_planner.arrange(app, g, remaining, propose, midway=True)
            if (not isinstance(planned, list) or any(type(i) is not int for i in planned)
                    or sorted(planned) != sorted(remaining)):
                raise PermissionError("调整计划超出本轮未完成的来源。")
            remaining = list(planned)
        i = remaining.pop(0)
        await _read(app, g, i, pending[i], ask)


def _commit(app, g, *, timed_out=False):
    gid, run = g["id"], g["run"]
    with app.db.transaction() as c:
        now = _require(c, app, g)
        if c.execute(
            "SELECT 1 FROM agent_goal_runs WHERE goal=? AND run=? AND inflight", (gid, run)
        ).fetchone():
            stop(c, g, "paused", "模型请求状态不明，请人工核对", now)
            return
        # agent_run_usage is overwritten when the next round reserves its first request.
        c.execute(
            """INSERT OR REPLACE INTO agent_steps(job,version,run,step,at,result)
            VALUES(?,?,?,'usage',?,coalesce((SELECT cast(requests AS TEXT) FROM agent_run_usage
            WHERE job=? AND run=? AND bot=? AND owner=?),'0'))""",
            (gid, g["version"], run, now, gid, run, g["bot"], g["owner"]),
        )
        if g.get("review_only"):
            from .goal_schedule import morning

            goal_followups.sync(c, g, now, blocked=blocked_events(c, app.settings, g))
            app.goals.next_revision(c, g)
            c.execute(
                """UPDATE agent_goal_runs SET elapsed=elapsed+max(0,?-charged_at),
                   charged_at=0,finished=?,reason='早间进度核对' WHERE goal=? AND run=?""",
                (now, now, gid, run),
            )
            c.execute(
                """UPDATE agent_goals SET state='queued',lease='',until_at=0,run=run+1,
                 review_at=max(review_at,?),updated=? WHERE id=?""",
                (morning(now), now, gid),
            )
            return
        if timed_out:
            for i in _pending(c, g, now):
                _stage(c, g, i, None, _LIMIT)
        results = c.execute(
            """SELECT s.idx,s.failures,s.checked,t.facts,t.checkpoint FROM agent_goal_stage t
            JOIN agent_goal_sources s ON s.goal=t.goal AND s.idx=t.idx
            WHERE t.goal=? AND t.run=? ORDER BY t.rowid""",
            (gid, run),
        ).fetchall()
        facts, successes, errors = [], {}, {}
        sources = g["spec"]["sources"]
        for row in results:
            i = row["idx"]
            if i < len(sources) and not goal_tools.allowed(c, app.settings, sources[i]):
                errors[i] = (_LOGIN, row["failures"])
            elif row["facts"] is None:
                reason = json.loads(row["checkpoint"])
                errors[i] = (reason, row["failures"] + int(reason in {_RETRY, SEARCH_SKIPPED}))
            else:
                facts.extend(json.loads(row["facts"]))
                successes[i] = row["checkpoint"]
        notices = goal_events.consolidate(c, app.settings, g, facts, now)
        blocked = blocked_events(c, app.settings, g)
        notices = [n for n in notices if n["event"] not in blocked]
        # Establish each search's baseline only after a verified read. A failed
        # source may establish its own baseline later without silencing its peers.
        initial = set()
        new_contests = "仅推送有原文证据的新赛事" in g["spec"]["condition"]
        if new_contests and "首轮仅建立基线" in g["spec"]["condition"]:
            initial = {r["idx"] for r in results if r["idx"] in successes and not r["checked"]}
            if initial:
                existing = {
                    r[0]
                    for r in c.execute(
                        """SELECT e.id FROM agent_events e
                    JOIN agent_event_evidence p ON p.event=e.id
                    WHERE e.goal=? AND e.goal_version=? AND e.kind='赛事'
                    GROUP BY e.id HAVING min(p.source IN (SELECT value FROM json_each(?)))=1""",
                        (gid, g["version"], packed(sorted(initial))),
                    )
                }
                notices = [n for n in notices if n["event"] not in existing]
        followups = goal_followups.sync(c, g, now, blocked=blocked)
        deadlines = ddl_deadlines(c, g, now)
        if blocked:
            deadlines.extend(
                r[0]
                for r in c.execute(
                    """SELECT due FROM agent_events WHERE goal=? AND goal_version=? AND status='verified'
                AND due>? AND id NOT IN (SELECT value FROM json_each(?))""",
                    (gid, g["version"], now, packed(list(blocked))),
                )
            )
        else:
            deadlines += goal_events.deadlines(c, g, now)
        normal = schedule(g["spec"], now, deadlines)[0]
        # A newly discovered deadline also brings forward sources that were not due this round.
        c.execute("UPDATE agent_goal_sources SET deadline=min(deadline,?) WHERE goal=?", (normal, gid))
        for i, mark in successes.items():
            c.execute(
                """UPDATE agent_goal_sources SET checked=?,checkpoint=?,failures=0,reason='',deadline=?
                WHERE goal=? AND idx=?""",
                (now, mark, normal, gid, i),
            )
        for i, (reason, count) in errors.items():
            at = schedule(g["spec"], now, deadlines, failures=max(count, 1))[0]
            c.execute(
                "UPDATE agent_goal_sources SET failures=?,reason=?,deadline=? WHERE goal=? AND idx=?",
                (count, reason, at, gid, i),
            )
        for row in results:
            i = row["idx"]
            message = errors[i][0] if i in errors else "已检查"
            c.execute(
                "INSERT INTO agent_steps VALUES(?,?,?,?,?,?)",
                (gid, g["version"], run, f"source:{i}", now, packed(message)),
            )
        progress = f"已核查 {len(successes)} 个来源，发现 {len(notices)} 项变化"
        if initial:
            progress += f"，已为 {len(initial)} 个来源建立基线"
        if followups:
            progress += "，" + followups
        c.execute(
            "UPDATE agent_goals SET changes=changes+?,dirty=max(dirty,?) WHERE id=?",
            (len(notices), int(bool(notices or errors)), gid),
        )
        missing = c.execute(
            "SELECT count(*) FROM agent_goal_sources WHERE goal=? AND reason!=''", (gid,)
        ).fetchone()[0]
        if missing:
            progress += f"，{missing} 个来源待补查"
        login = any(reason == _LOGIN for reason, _ in errors.values())
        if new_contests:
            for event in goal_delivery.unsent_contests(c, g):
                if event not in blocked:
                    notices.append(goal_events.notification(c, app.settings, g, event, 0, now))
        elif login or any(reason == _RETRY and count == 3 for reason, count in errors.values()):
            notices.append(dict(event="fault", version=run, text=_LOGIN if login else _RETRY, draft=""))
        goal_delivery.enqueue(c, app, g, notices, now)
        c.execute("DELETE FROM agent_goal_stage WHERE goal=? AND run=?", (gid, run))
        next_at = c.execute(
            "SELECT min(deadline) FROM agent_goal_sources WHERE goal=? AND reason!=? AND deadline>?",
            (gid, _LOGIN, now),
        ).fetchone()[0]
        failures = min((max(1, count) for reason, count in errors.values() if reason != _LOGIN), default=0)
        app.goals.finish(
            c,
            g,
            now,
            deadlines,
            progress,
            failures=failures,
            next_override=next_at or 0,
            partial=bool(missing),
        )


async def tick(app):
    g = app.goals.claim()
    if not g:
        return
    try:
        with closing(app.db.connect()) as c:
            remaining = _remaining(c, g, _require(c, app, g))
        g["review_only"] = g["next_at"] > app.goals.clock()
        if remaining <= 0:
            _commit(app, g, timed_out=True)
            return
        with pins.pinned(g["_model_revision"]):
            work = asyncio.create_task(_collect(app, g))
        watch = asyncio.create_task(_heartbeat(app, g))
        try:
            async with asyncio.timeout(remaining):
                done, _ = await asyncio.wait((work, watch), return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    await task
        except TimeoutError:
            _commit(app, g, timed_out=True)
        else:
            _commit(app, g)
        finally:
            work.cancel()
            watch.cancel()
            await asyncio.gather(work, watch, return_exceptions=True)
    except PermissionError:
        with app.db.transaction() as c:
            now = app.goals.clock()
            if current(c, app.settings, g, now):
                stop(c, g, "paused", "执行计划超出已授权范围，请核对后恢复", now)
    except Stale:
        # A concurrent edit, pause or grant change owns the next decision.
        return
