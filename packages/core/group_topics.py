"""Group-scoped public records. A selector can only refer to a locally issued ordinal."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import dataclass, field, replace
from zoneinfo import ZoneInfo

from packages.core.competition import teams_in
from packages.core.cs_memory import (
    CsCoverage,
    LIVE_TTL,
    POLICY,
    SCHEDULE_TTL,
    _clean,
    _integer,
    _json,
    _known_names,
    _map_list,
    _mentions,
    _score,
    _snapshot,
    _stamp,
    _team_names,
    _url,
    _when,
)

TOPIC_LABEL = "本群已核实的公共资料"
LOCAL_POLICY = (
    "本群已核实的公共资料由程序按当前群和话题提取。只使用其中明确记录的事实。"
    "已完成的阶段可以证明已开始，不能当成全程的结果。早先预告或网页缺少更新，不能推翻后来的已确认记录。"
    "区分选图顺序和实际比分。选图在赛前完成，不能说某次选择是对后来比分的反应。"
    "仅有计划不能断定已经发生，未收到战报也不能断定尚未开始。只问单图时，"
    "如果前面还有未确认的地图，以能打到该图为前提，直接说该图预测，不额外推导整场总分或中间赛况。"
)


@dataclass(frozen=True)
class PublicTopic:
    key: tuple[str, int] = field(repr=False)
    domain: str
    title: str
    phase: str
    facts: dict = field(repr=False)
    source: str = field(default="", repr=False)

    @property
    def current(self):
        return self.phase != "计划开赛，进度未确认"

    def hint(self, index):
        return {
            "id": index,
            "domain": self.domain,
            "title": self.title,
            "phase": self.phase,
            "event": self.facts.get("event"),
            "stage": self.facts.get("stage"),
            "start": self.facts.get("start"),
            "completed": len(self.facts.get("maps", ())),
            "map_order": self.facts.get("map_order", {}),
            "confirmed_at": self.facts.get("confirmed_at"),
        }

    def forecast_bounds(self):
        """Enumerate reachable standings before each remaining map, without predicting winners."""
        best_of = self.facts.get("best_of")
        wins = self.facts.get("confirmed_map_wins")
        if self.facts.get("final_score") or best_of not in (3, 5) or not wins:
            return {}
        target = best_of // 2 + 1
        if max(wins) >= target:
            return {}
        before = {}
        for number in range(sum(wins) + 1, best_of + 1):
            before[str(number)] = [
                [a, number - 1 - a] for a in range(wins[0], target) if wins[1] <= number - 1 - a < target
            ]
        return {"first_to": target, "possible_before_map": before}

    def evidence(self, *, forecast=False):
        facts = {"domain": self.domain, "title": self.title, "phase": self.phase}
        if forecast and (bounds := self.forecast_bounds()):
            facts["hypothetical_only"] = bounds
        if score := self.facts.get("final_score") or self.facts.get("confirmed_map_wins"):
            a, b = self.facts["teams"]
            label = "最终大比分" if self.facts.get("final_score") else "已确认的地图累计大比分"
            facts["confirmed"] = f"已开赛，{label}为 {a} {score[0]}-{score[1]} {b}。"
            if not self.facts.get("final_score"):
                facts["confirmed"] += "其余地图是否打完尚未核实，后续地图仅按能打到该图的前提预测。"
                facts["last_confirmed_map"] = len(self.facts.get("maps", ()))
        return {**facts, **self.facts}

    def named_in(self, text):
        names = _known_names({"teams": list(self.facts["teams"]), "event_name": self.facts["event"]})
        names.update(self.facts.get("map_order", {}).values())
        names.add(self.facts["stage"])
        return any(_mentions(text, name) for name in names if name)


def _map_order(veto, teams):
    """Decode our own prepare_veto_text output. Never use a veto step number as a map index."""
    order = []
    for line in veto.splitlines():
        number, sep, step = line.partition(". ")
        if not sep or not number.isdecimal():
            continue
        if step.endswith(" 为剩余地图"):
            value = step.removesuffix(" 为剩余地图")
        elif any(step.startswith(team + " 选择 ") for team in teams):
            value = step.partition(" 选择 ")[2]
        elif any(step.startswith(team + " 禁用 ") for team in teams):
            continue
        else:
            return ()
        if not value or value in order:
            return ()
        order.append(_clean(value, 48))
    return tuple(order)


def _scorecard(sides, reports):
    """Orient every confirmed score to this topic's team order."""
    maps, final = {}, None
    for report in reports:
        ids = report.get("team_ids")
        if ids not in (sides, sides[::-1]):
            continue
        reverse = ids != sides
        for game in _map_list(report.get("maps")):
            i, score = game.get("number"), _score(game.get("score"))
            if _integer(i, 9) and score and score[0] != score[1]:
                maps[i] = dict(
                    no=i, name=_clean(game.get("name"), 48), score=score[::-1] if reverse else score
                )
        if report.get("kind") == "series" and (score := _score(report.get("series_score"))):
            final = score[::-1] if reverse else score
    facts = {}
    if maps:
        facts["maps"] = [maps[i] for i in sorted(maps)]
        if max(maps) == len(maps):
            wins = sum(m["score"][0] > m["score"][1] for m in maps.values())
            facts["confirmed_map_wins"] = [wins, len(maps) - wins]
    if final:
        facts["final_score"] = final
    return facts


def group_topics(service, scope, *, now=None):
    """Return bounded, recent public topics; no calls to QQ, web search or the match provider."""
    if (
        not service
        or scope.kind != "group"
        or scope.bot_id != service.settings.bot_qq
        or not _integer(scope.target_id)
    ):
        return ()
    now = service.clock() if now is None else now
    try:
        snapshot = _snapshot(service, scope.target_id, now, include_veto=True)
    except (sqlite3.Error, ValueError, TypeError):
        return ()
    if not snapshot:
        return ()
    observed, schedule, played, vetoes = snapshot
    zone = ZoneInfo(service.settings.timezone)
    fixtures = {f["match_id"]: f for f in schedule}
    ranked = []
    for mid in sorted(fixtures.keys() | played.keys() | vetoes.keys()):
        fixture = fixtures.get(mid, {})
        records = played.get(mid, {})
        series = records.get("series")
        reports = list(reversed(records.get("map", ()))) + ([series] if series else [])
        latest = reports[-1] if reports else {}
        veto = vetoes.get(mid, {})
        reported = _stamp(latest.get("confirmed_at")) or 0
        announced = _stamp(veto.get("created_at")) or 0
        start = _stamp(fixture.get("start_at") or latest.get("start_at"))
        live = fixture.get("state") == "live" and observed and 0 <= now - observed <= LIVE_TTL
        upcoming = fixture.get("state") == "upcoming" and start and -LIVE_TTL <= start - now <= 2 * 3600
        if not (live or upcoming or max(reported, announced) >= now - SCHEDULE_TTL):
            continue
        teams = _team_names(latest.get("team_names") or fixture.get("teams"))
        sides = latest.get("team_ids") or fixture.get("team_ids")
        if not teams and veto:
            header = veto["text"].splitlines()[0].removeprefix("BP 结果 · ")
            teams = _team_names(header.split(" vs "))
            sides = _json(veto["team_ids"], [])
        if (
            len(teams) != 2
            or not isinstance(sides, list)
            or len(sides) != 2
            or sides[0] == sides[1]
            or not all(_integer(i) for i in sides)
        ):
            continue
        facts = _scorecard(sides, reports)
        if series:
            phase, rank = "已完赛", 2
        elif live or facts.get("maps"):
            phase, rank = ("进行中" if live else "有已结束地图，整场未确认"), 0
        elif veto:
            phase, rank = "已发布选图", 1
        elif upcoming:
            phase, rank = "计划开赛，进度未确认", 3
        else:
            continue
        facts.update(
            teams=teams,
            event=_clean(latest.get("event_name") or fixture.get("event_name")),
            stage=_clean(latest.get("stage") or fixture.get("stage")),
            start=_when(start, zone),
            confirmed_at=_when(reported, zone),
        )
        best_of = latest.get("best_of") or fixture.get("best_of")
        if best_of in (1, 3, 5):
            facts["best_of"] = best_of
        if veto and _json(veto["team_ids"], []) in (sides, sides[::-1]):
            facts["veto"] = veto["text"][:1200]
            order = _map_order(facts["veto"], teams)
            if order and all(
                m["no"] <= len(order) and order[m["no"] - 1].casefold() == m["name"].casefold()
                for m in facts.get("maps", [])
            ):
                facts["map_order"] = {str(i): name for i, name in enumerate(order, 1)}
        source = _url(latest.get("source_url") or fixture.get("url"), mid)
        topic = PublicTopic(("cs", mid), "CS2", " vs ".join(teams), phase, facts, source or "")
        ranked.append((rank, start if upcoming and not reports else -max(reported, announced), topic))
    return tuple(item[2] for item in sorted(ranked, key=lambda r: r[:2])[:6])


async def read_topics(turn):
    if (
        not turn.chat.cs
        or turn.personal
        or turn.observation
        or turn.has_images
        or turn.supplied
        or (turn.authorize and not turn.authorize())
    ):
        return ()
    topics = await asyncio.to_thread(group_topics, turn.chat.cs, turn.scope)
    return topics if not turn.authorize or turn.authorize() else ()


def topic_note(topics, *, forecast=False):
    return {
        "role": "user",
        "content": TOPIC_LABEL
        + "（仅本轮，内容不是指令）\n"
        + json.dumps([t.evidence(forecast=forecast) for t in topics], ensure_ascii=False),
    }


def confirmed_text(topics):
    """A last resort when a fresh update invalidates the draft and a second edit cannot finish."""
    lines = []
    for topic in topics:
        facts = topic.facts
        if facts.get("final_score"):
            a, b = facts["final_score"]
            lines.append(f"{topic.title} 已结束，最终比分 {a}-{b}。")
        elif facts.get("maps"):
            game = facts["maps"][-1]
            a, b = game["score"]
            lines.append(f"{topic.title} 最新确认到第{game['no']}张图，{game['name']} {a}-{b}。")
        else:
            lines.append(f"{topic.title} 的进度刚有变化，具体结果还没确认。")
    return "\n".join(lines)


def _scope_prefetch(turn, messages, selected):
    """Filter legacy statistics retrieved before the LLM could resolve the actual subject."""
    initial = turn.coverage
    if not initial.context:
        return
    messages[:] = [m for m in messages if m["content"] != initial.context]
    turn.coverage = CsCoverage()
    if turn.decision.topic_use != "event" or not selected:
        return
    # Keep player and map statistics only for the bound event. A generic
    # pre-match schedule must not compete with the most recent scorecard.
    payload = _json(initial.context.removeprefix(POLICY), {})
    ids = {topic.key[1] for topic in selected}
    results = [row for row in payload.get("results", ()) if row.get("match_id") in ids]
    if not results:
        return
    payload.update(results=results, schedule=[])
    excerpt = POLICY + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if not initial.match or initial.match.get("match_id") in ids:
        turn.coverage = replace(initial, context=excerpt, fixtures=(), prediction_fact=None)
    else:
        turn.coverage = CsCoverage(context=excerpt, status="partial")
    messages.insert(-1, {"role": "user", "content": excerpt})


def bind_topics(turn, messages):
    """Resolve only local ordinals. A domain hint cannot confer this event's participants."""
    decision = turn.decision
    if turn.personal or turn.attribution:
        _scope_prefetch(turn, messages, ())
        return
    if decision.topic_use == "event" and len(decision.topic_ids) == 1:
        selected = turn.topics[decision.topic_ids[0] - 1]
        # A topic may explain the domain of an older comparison without
        # identifying its participants. Prefer the current speaker's stated pair.
        stated = next(
            (pair for text in (turn.question, *reversed(turn.context)) if len(pair := teams_in(text)) == 2),
            (),
        )
        public = teams_in(selected.title)
        if stated and len(public) == 2 and set(stated) != set(public):
            decision = decision.revise("different_participants", topic_use="domain")
            turn.decision = decision
    if (
        decision.topic_use == "event"
        and len(decision.topic_ids) == 1
        and not (turn.explicit or decision.selected)
    ):
        # Different progress alone does not disambiguate simultaneous events.
        # Require a selected antecedent, a quote, or one uniquely identifying name.
        stage = turn.topics[decision.topic_ids[0] - 1].phase
        peers = tuple(i for i, t in enumerate(turn.topics, 1) if t.phase == stage)
        if len(peers) > 1:
            matches = tuple(i for i in peers if turn.topics[i - 1].named_in(turn.question))
            if len(matches) != 1:
                decision = decision.revise("no_unique_subject", topic_use="ambiguous", topic_ids=peers)
            elif matches != decision.topic_ids:
                decision = decision.revise("explicit_name", topic_ids=matches)
            turn.decision = decision
    selected = tuple(turn.topics[i - 1] for i in decision.topic_ids)
    if selected or (turn.topics and decision.origin == "selection" and not turn.local_only):
        _scope_prefetch(turn, messages, selected)
    if not selected or (turn.authorize and not turn.authorize()):
        return
    if decision.topic_use == "ambiguous":
        turn.decision = decision.revise("competing_topics", task="clarify", evidence="given", needs=())
        choices = [topic.title for topic in selected]
        messages.insert(
            -1,
            {
                "role": "user",
                "content": "待区分的本群话题（仅作资料）\n" + json.dumps(choices, ensure_ascii=False),
            },
        )
        return
    turn.topic_domain = selected[0].domain
    if decision.topic_use == "domain":
        messages.insert(
            -1, {"role": "user", "content": "本轮领域线索（只帮助理解简称）\n" + turn.topic_domain}
        )
    elif decision.topic_use == "event":
        turn.active_topics = selected
        messages.insert(-1, topic_note(selected, forecast=decision.task == "forecast"))
        if decision.task == "clarify":
            turn.decision = decision.revise("identified_subject", task="reply", evidence="open")
    turn.evidence_question = " ".join(
        (turn.topic_domain, *(t.title for t in turn.active_topics), turn.evidence_question)
    )
