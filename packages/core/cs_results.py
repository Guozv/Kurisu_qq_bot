"""Persist HLTV watches and reserve each QQ match report exactly once."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import sqlite3
import time
from contextlib import closing, nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from packages.core.cs_hltv import HltvClient, HltvError, _clean, _source_link
from packages.core.cs_presentation import prepare_veto_text
from packages.core.cs_top20 import CsTop20Service

DISCOVERY_SECONDS = 180
DETAIL_SECONDS = 60
STATS_WAIT_SECONDS = 180
DELIVERY_SECONDS = 6 * 3600
LOOKAHEAD_SECONDS = 30 * 60
WATCH_LIFETIME = DELIVERY_SECONDS
DETAILS_PER_TICK = 4
STAGE_SECONDS = 300
STAGE_LIMIT = 8
CHAT_STAGE_TTL = 6 * 3600
CHAT_STAGE_HORIZON = 48 * 3600
STAGE_CONCURRENCY = 3
VETO_WINDOW = 900
CHAT_SCHEDULE_LIMIT = 400
BIG_EVENTS_CACHE_SECONDS = 300
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ScheduleEntry:
    """One row of a group's today view, with the stage line when it is known."""

    match_id: int
    url: str
    state: str
    start_at: float | None
    teams: tuple[str, ...]
    event_name: str
    stage: str = ""
    best_of: int | None = None
SCHEMA = """
CREATE TABLE IF NOT EXISTS cs_subscriptions (
    group_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('event', 'team')),
    source_id INTEGER NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY(group_id, kind, source_id)
);
CREATE TABLE IF NOT EXISTS cs_watches (
    match_id INTEGER PRIMARY KEY,
    url TEXT NOT NULL,
    event_id INTEGER,
    team_ids TEXT NOT NULL,
    next_poll REAL NOT NULL,
    seen_at REAL NOT NULL,
    baseline_pending INTEGER NOT NULL DEFAULT 0,
    terminal_at REAL,
    closed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS cs_watches_due ON cs_watches(closed, next_poll);
CREATE TABLE IF NOT EXISTS cs_maps (
    match_id INTEGER NOT NULL,
    number INTEGER NOT NULL,
    payload TEXT NOT NULL,
    confirmed_at REAL NOT NULL,
    baseline INTEGER NOT NULL,
    PRIMARY KEY(match_id, number)
);
CREATE TABLE IF NOT EXISTS cs_reports (
    id INTEGER PRIMARY KEY,
    match_id INTEGER NOT NULL,
    event_id INTEGER,
    payload TEXT NOT NULL,
    confirmed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cs_deliveries (
    group_id INTEGER NOT NULL,
    match_id INTEGER NOT NULL,
    map_number INTEGER NOT NULL,
    report_id INTEGER NOT NULL,
    PRIMARY KEY(group_id, match_id, map_number)
);
CREATE INDEX IF NOT EXISTS cs_deliveries_report ON cs_deliveries(report_id, group_id);
CREATE TABLE IF NOT EXISTS cs_veto (
    match_id INTEGER NOT NULL,
    group_id INTEGER NOT NULL,
    event_id INTEGER,
    team_ids TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY(match_id, group_id)
);
"""
ERROR_STATES = {"blocked": "blocked", "rate_limited": "rate_limited", "invalid": "invalid_feed",
                "network": "network_error"}
ERROR_DELAYS = {"blocked": 1800, "rate_limited": 60, "invalid": 180, "network": 60}
ADVANCED_STATS = ("opening_kills", "opening_deaths", "multikills", "clutches", "flash_assists", "traded_deaths")
SERIES_COUNT_FIELDS = ("headshots", "assists")


def _series_players(players, maps):
    """Keep reported series stats, only deriving text counts from complete map coverage."""
    rows = [asdict(player) for player in players]
    totals, extras, per_map = {}, {}, []
    for game in maps:
        by_player = {}
        for item in game.get("players", ()):
            key = (item.get("team_id"), item.get("name"))
            by_player[key] = item if key not in by_player else None
            sums = totals.setdefault(key, dict.fromkeys(ADVANCED_STATS))
            for field in ADVANCED_STATS:
                value = item.get(field)
                if value is not None:
                    sums[field] = (sums[field] or 0) + value
            for field in ("flag", "full_name"):
                if item.get(field) and extras.get((key, field)) is None:
                    extras[(key, field)] = item[field]
        per_map.append(by_player)
    for row in rows:
        key = (row["team_id"], row["name"])
        sums = totals.get(key)
        if sums:
            row.update({field: value for field, value in sums.items() if value is not None})
        for field in SERIES_COUNT_FIELDS:
            if row.get(field) is not None:
                continue
            counts = [(game.get(key) or {}).get(field) for game in per_map]
            if counts and all(type(value) is int and value >= 0 for value in counts):
                row[field] = sum(counts)
        for field in ("flag", "full_name"):
            value = extras.get((key, field))
            if value and not row.get(field):
                row[field] = value
        # Swing is a percentage and cannot be added across maps.
        row["series_stats_verified"] = True
    return rows


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _identifier(value):
    return type(value) is int and 0 < value < 2 ** 63


def _matches_rule(rule, event_id, team_ids):
    return (rule["source_id"] == event_id if rule["kind"] == "event"
            else rule["source_id"] in team_ids)


def _today_schedule(candidates, rules, now, timezone):
    """Only the followed matches of one group that are live or start today."""
    start = datetime.fromtimestamp(now, ZoneInfo(timezone)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    begin, end = start.timestamp(), (start + timedelta(days=1)).timestamp()
    rows = [
        candidate for candidate in candidates
        if any(_matches_rule(rule, candidate.event_id, candidate.team_ids) for rule in rules)
        and (candidate.state == "live"
             or candidate.start_at is not None and begin <= candidate.start_at < end)
    ]
    return tuple(sorted(rows, key=lambda item: (item.start_at is None, item.start_at or 0.0, item.match_id)))


def _read_state(conn, namespace, key, default):
    row = conn.execute("SELECT value FROM state WHERE namespace=? AND key=?", (namespace, key)).fetchone()
    return json.loads(row[0]) if row else default


def _chat_schedule(conn):
    # This optional cache must never interrupt primary match discovery.
    try:
        snapshot = _read_state(conn, "cs", "chat_schedule", {})
    except (ValueError, TypeError):
        return {}
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("matches"), list):
        return {}
    return snapshot


def _score(value):
    return (isinstance(value, (tuple, list)) and len(value) == 2
            and all(type(number) is int and 0 <= number <= 255 for number in value))


def _count_wins(maps):
    return [sum(game["score"][0] > game["score"][1] for game in maps),
            sum(game["score"][0] < game["score"][1] for game in maps)]


def _may_be_decider(match, maps):
    if match.best_of is None:
        return True
    return len(maps) >= match.best_of or max(_count_wins(maps)) >= match.best_of // 2 + 1


def _map_payload(game):
    return {"number": game.number, "name": game.name, "score": list(game.score),
            "players": [asdict(player) for player in game.players]}


class CsResults:
    def __init__(self, settings, db, *, source=None, clock=time.time):
        self.settings, self.db, self.clock = settings, db, clock
        self.source = HltvClient(settings) if source is None else source
        self.detailed = bool(getattr(self.source, "solver", ""))
        self.lock = asyncio.Lock()
        self._stage_cache = {}
        self._big_events_cache = None
        self.db.execute_script(SCHEMA)
        self.top20 = CsTop20Service(settings, db, source=self.source, clock=clock)

    def _enabled(self, conn):
        return _read_state(conn, "features", "cs", getattr(self.settings, "cs_enabled", False)) is True

    def _allowed_groups(self, conn):
        groups = _read_state(conn, "access", "groups", self.settings.group_ids)
        return {item for item in groups if _identifier(item)} if isinstance(groups, (list, tuple)) else set()

    def _rules(self, conn):
        allowed = self._allowed_groups(conn)
        return [dict(row) for row in conn.execute("SELECT * FROM cs_subscriptions") if row["group_id"] in allowed]

    def _subscriber_groups(self, conn) -> list[int]:
        allowed = self._allowed_groups(conn)
        row = conn.execute(
            "SELECT value FROM state WHERE namespace='cs' AND key='subscriber_groups'"
        ).fetchone()
        if row is not None:
            try:
                values = json.loads(row[0])
            except (TypeError, ValueError):
                values = []
            if not isinstance(values, list):
                values = []
            return sorted({g for g in values if _identifier(g) and g in allowed})
        groups = {row["group_id"] for row in conn.execute("SELECT DISTINCT group_id FROM cs_subscriptions")}
        try:
            groups.update(row["group_id"] for row in conn.execute("SELECT DISTINCT group_id FROM cs_top20_subscriptions"))
        except sqlite3.OperationalError:
            pass
        return sorted(groups & allowed)

    def subscriber_groups(self) -> list[int]:
        with closing(self.db.connect()) as conn:
            return self._subscriber_groups(conn)

    def add_subscriber_group(self, group_id: int, *, conn=None) -> bool:
        if not _identifier(group_id):
            raise ValueError("请填写有效的 QQ 群号。")
        with (nullcontext(conn) if conn is not None else self.db.transaction()) as conn:
            if group_id not in self._allowed_groups(conn):
                raise ValueError("群号不在允许名单中。")
            groups = set(self._subscriber_groups(conn))
            added = group_id not in groups
            groups.add(group_id)
            conn.execute("INSERT OR REPLACE INTO state VALUES ('cs','subscriber_groups',?)",
                         (_json(sorted(groups)),))
            return added

    def remove_subscriber_group(self, group_id: int, *, conn=None) -> bool:
        if not _identifier(group_id):
            raise ValueError("请填写有效的 QQ 群号。")
        with (nullcontext(conn) if conn is not None else self.db.transaction()) as conn:
            groups = set(self._subscriber_groups(conn))
            if group_id not in groups:
                return False
            groups.discard(group_id)
            conn.execute("INSERT OR REPLACE INTO state VALUES ('cs','subscriber_groups',?)",
                         (_json(sorted(groups)),))
            return True

    def subscribe(self, group_id, kind, source_id, *, conn=None):
        if not _identifier(group_id) or not _identifier(source_id) or kind not in {"team", "event"}:
            raise ValueError("无效的赛事订阅。")
        with (nullcontext(conn) if conn is not None else self.db.transaction()) as conn:
            if group_id not in self._allowed_groups(conn):
                raise ValueError("群号不在允许名单中。")
            return bool(conn.execute("INSERT OR IGNORE INTO cs_subscriptions VALUES(?,?,?,?)",
                                     (group_id, kind, source_id, self.clock())).rowcount)

    def unsubscribe(self, group_id, kind, source_id, *, conn=None):
        if not _identifier(group_id) or not _identifier(source_id) or kind not in {"team", "event"}:
            raise ValueError("无效的赛事订阅。")
        with (nullcontext(conn) if conn is not None else self.db.transaction()) as conn:
            return bool(conn.execute("DELETE FROM cs_subscriptions WHERE group_id=? AND kind=? AND source_id=?",
                                     (group_id, kind, source_id)).rowcount)

    def subscribe_groups(self, group_ids, kind, source_ids) -> dict:
        unique_groups = list(dict.fromkeys(group_ids))
        unique_sources = list(dict.fromkeys(source_ids))
        if (kind not in {"team", "event"} or not unique_groups or not unique_sources
                or not all(_identifier(gid) for gid in unique_groups)
                or not all(_identifier(sid) for sid in unique_sources)):
            raise ValueError("无效的赛事订阅。")
        now = self.clock()
        with self.db.transaction() as conn:
            allowed = self._allowed_groups(conn)
            if any(gid not in allowed for gid in unique_groups):
                raise ValueError("群号不在允许名单中。")
            added = 0
            existing = 0
            for gid in unique_groups:
                for sid in unique_sources:
                    if conn.execute("INSERT OR IGNORE INTO cs_subscriptions VALUES(?,?,?,?)",
                                    (gid, kind, sid, now)).rowcount:
                        added += 1
                    else:
                        existing += 1
            return {"added": added, "existing": existing,
                    "groups": unique_groups, "sources": unique_sources}

    def unsubscribe_groups(self, group_ids, kind, source_ids) -> dict:
        unique_groups = list(dict.fromkeys(group_ids))
        unique_sources = list(dict.fromkeys(source_ids))
        if (kind not in {"team", "event"} or not unique_groups or not unique_sources
                or not all(_identifier(gid) for gid in unique_groups)
                or not all(_identifier(sid) for sid in unique_sources)):
            raise ValueError("无效的赛事订阅。")
        with self.db.transaction() as conn:
            removed = 0
            missing = 0
            for gid in unique_groups:
                for sid in unique_sources:
                    if conn.execute("DELETE FROM cs_subscriptions WHERE group_id=? AND kind=? AND source_id=?",
                                    (gid, kind, sid)).rowcount:
                        removed += 1
                    else:
                        missing += 1
            return {"removed": removed, "missing": missing,
                    "groups": unique_groups, "sources": unique_sources}

    def unsubscribe_group(self, group_id, conn=None):
        if conn is None:
            with self.db.transaction() as tx:
                return self.unsubscribe_group(group_id, tx)
        conn.execute("DELETE FROM cs_subscriptions WHERE group_id=?", (group_id,))
        conn.execute("UPDATE outbox SET status='cancelled' WHERE target_kind='group' AND target_id=? "
                     "AND dedupe_key LIKE 'cs:%' AND status='pending'", (group_id,))
        row = conn.execute(
            "SELECT value FROM state WHERE namespace='cs' AND key='subscriber_groups'"
        ).fetchone()
        if row is not None:
            try:
                values = json.loads(row[0])
            except (TypeError, ValueError):
                values = []
            if isinstance(values, list):
                updated = sorted({g for g in values if _identifier(g) and g != group_id})
                conn.execute("INSERT OR REPLACE INTO state VALUES ('cs','subscriber_groups',?)",
                             (_json(updated),))
        self.top20.unsubscribe_group(group_id, conn)

    def subscriptions(self, group_id=None):
        with closing(self.db.connect()) as conn:
            rules = self._rules(conn)
        return sorted((r for r in rules if group_id is None or r["group_id"] == group_id),
                      key=lambda r: (r["group_id"], r["kind"], r["source_id"]))

    async def big_events(self, *, refresh: bool = False):
        now = self.clock()
        cached = self._big_events_cache
        if not refresh and cached is not None and cached[0] > now:
            return cached[1]
        events = await self.source.list_big_events()
        self._big_events_cache = (now + BIG_EVENTS_CACHE_SECONDS, events)
        return events

    def status(self):
        with closing(self.db.connect()) as conn:
            rules = self._rules(conn)
            meta = _read_state(conn, "cs", "polling", {})
            enabled = self._enabled(conn)
            sub_groups = len(self._subscriber_groups(conn))
            tracked = sum(1 for row in conn.execute("SELECT event_id,team_ids FROM cs_watches WHERE closed=0 "
                                                   "AND seen_at>=?", (self.clock() - WATCH_LIFETIME,))
                          if any(_matches_rule(rule, row["event_id"], json.loads(row["team_ids"])) for rule in rules))
        state = ("disabled" if not enabled else "idle" if not rules else
                 meta.get("state", "awaiting_first_poll"))
        return {"state": state, "tracked_matches": tracked, "subscriptions": len(rules),
                "subscriber_groups": sub_groups,
                "last_success_at": meta.get("last_success_at"), "retry_at": meta.get("retry_at")}

    async def _stage(self, url, now):
        cached = self._stage_cache.get(url)
        if cached is not None and cached[0] > now:
            return cached[1], cached[2]
        try:
            match = await self.source.match(url)
        except HltvError:
            # A missing detail page must not hide the match itself.
            return "", None
        self._stage_cache[url] = (now + STAGE_SECONDS, match.stage, match.best_of)
        if len(self._stage_cache) > 200:
            self._stage_cache = {key: value for key, value in self._stage_cache.items()
                                 if value[0] > now}
        return match.stage, match.best_of

    async def schedule(self, group_id, now=None):
        """Today's followed matches for one group; only that group's rules apply."""
        now = self.clock() if now is None else now
        with closing(self.db.connect()) as conn:
            if group_id not in self._allowed_groups(conn):
                raise ValueError("群号不在允许名单中。")
            rules = [rule for rule in self._rules(conn) if rule["group_id"] == group_id]
        if not rules:
            return ()
        candidates = await self.source.list_matches()
        rows = _today_schedule(candidates, rules, now,
                               getattr(self.settings, "timezone", "Asia/Hong_Kong"))
        semaphore = asyncio.Semaphore(STAGE_CONCURRENCY)

        async def entry(index, candidate):
            stage, best_of = "", None
            if index < STAGE_LIMIT:
                async with semaphore:
                    stage, best_of = await self._stage(candidate.url, now)
            return ScheduleEntry(candidate.match_id, candidate.url, candidate.state, candidate.start_at,
                                 candidate.teams, candidate.event_name, stage, best_of)

        return tuple(await asyncio.gather(*(entry(index, row) for index, row in enumerate(rows))))

    def _delivery(self, row):
        if (row["target_kind"] != "group" or row["message_format"] != "image_forward"
                or not row["dedupe_key"].startswith("cs:")):
            raise ValueError("Invalid CS delivery")
        reference = json.loads(row["body"])
        if not isinstance(reference, dict) or set(reference) != {"report_id"} or not _identifier(reference["report_id"]):
            raise ValueError("Invalid CS report reference")
        group = row["target_id"]
        with closing(self.db.connect()) as conn:
            if not self._enabled(conn) or group not in self._allowed_groups(conn):
                raise ValueError("Not an allowed CS group")
            saved = conn.execute(
                "SELECT DISTINCT r.match_id,r.event_id,r.payload,r.confirmed_at FROM cs_reports r "
                "JOIN cs_deliveries d ON d.report_id=r.id AND d.match_id=r.match_id WHERE r.id=? AND d.group_id=?",
                (reference["report_id"], group)).fetchone()
            if not saved:
                raise ValueError("CS report does not belong to this group")
            report = json.loads(saved["payload"])
            suffix = "series" if report["kind"] == "series" else f"map:{report['maps'][0]['number']}"
            if row["dedupe_key"] != f"cs:{saved['match_id']}:{suffix}:group:{group}":
                raise ValueError("Invalid CS delivery key")
            subscribed = conn.execute("SELECT kind,source_id FROM cs_subscriptions WHERE group_id=? AND created_at<=?",
                                       (group, saved["confirmed_at"]))
            if not any(_matches_rule(rule, saved["event_id"], report["team_ids"]) for rule in subscribed):
                raise ValueError("CS subscription no longer active")
        return report

    def delivery_allowed(self, row):
        if row["dedupe_key"].startswith("cs:top20:"):
            return self.top20.delivery_allowed(row)
        try:
            if row["message_format"] == "image_forward":
                self._delivery(row)
            else:
                self._veto_delivery(row)
        except (ValueError, TypeError, KeyError, IndexError):
            return False
        return True

    def _veto_delivery(self, row):
        if row["target_kind"] != "group" or row["message_format"] != "text":
            raise ValueError("Invalid CS veto delivery")
        match = re.fullmatch(r"cs:([1-9][0-9]{0,9}):veto:group:([1-9][0-9]{0,18})", row["dedupe_key"])
        if match is None:
            raise ValueError("Invalid CS veto delivery")
        match_id, group = int(match[1]), int(match[2])
        if group != row["target_id"]:
            raise ValueError("CS veto target mismatch")
        with closing(self.db.connect()) as conn:
            if not self._enabled(conn) or group not in self._allowed_groups(conn):
                raise ValueError("Not an allowed CS veto group")
            saved = conn.execute("SELECT event_id,team_ids,text,created_at FROM cs_veto "
                                 "WHERE match_id=? AND group_id=?", (match_id, group)).fetchone()
            if saved is None:
                raise ValueError("CS veto does not belong to this group")
            if row["body"] != saved["text"]:
                raise ValueError("Invalid CS veto body")
            subscribed = conn.execute("SELECT kind,source_id FROM cs_subscriptions "
                                      "WHERE group_id=? AND created_at<=?", (group, saved["created_at"]))
            if not any(_matches_rule(rule, saved["event_id"], json.loads(saved["team_ids"]))
                       for rule in subscribed):
                raise ValueError("CS subscription no longer active")

    def report_for_delivery(self, row):
        return self._delivery(row)

    def _save_chat_schedule(self, candidates, now):
        """Copy the verified schedule without fetching or altering discovery state."""
        with self.db.transaction() as conn:
            if not self._enabled(conn):
                return
            rules = self._rules(conn)
            if not rules:
                return
            previous = _chat_schedule(conn)
            cached = {item["match_id"]: item for item in previous.get("matches", ())
                      if isinstance(item, dict) and _identifier(item.get("match_id"))
                      and type(item.get("stage_until")) in (int, float) and item["stage_until"] > now}
            matches = {}
            for candidate in candidates[:CHAT_SCHEDULE_LIMIT]:
                if candidate.state not in {"upcoming", "live"} or not _identifier(candidate.match_id):
                    continue
                link = _source_link(candidate.url, "match", relative=False)
                if not link or link[0] != candidate.match_id:
                    continue
                team_ids = tuple(item for item in candidate.team_ids[:2] if _identifier(item))
                event_id = candidate.event_id if _identifier(candidate.event_id) else None
                if not any(_matches_rule(rule, event_id, team_ids) for rule in rules):
                    continue
                stamp = candidate.start_at
                if stamp is not None and (type(stamp) not in (int, float) or not 0 < stamp < 10**11):
                    continue
                matches[candidate.match_id] = {
                    "match_id": candidate.match_id, "event_id": event_id, "team_ids": team_ids,
                    "teams": tuple(_clean(name, 48) for name in candidate.teams[:2]),
                    "event_name": _clean(candidate.event_name, 120), "start_at": stamp,
                    "state": candidate.state, "url": link[1],
                }
                old = cached.get(candidate.match_id)
                if (old and old.get("url") == link[1] and old.get("event_id") == event_id
                        and old.get("team_ids") == list(team_ids)):
                    matches[candidate.match_id].update({k: old[k] for k in ("stage", "best_of", "stage_until")
                                                        if k in old})
            conn.execute("INSERT OR REPLACE INTO state VALUES ('cs','chat_schedule',?)",
                         (_json({"observed_at": now, "matches": list(matches.values())}),))

    def _chat_fixture(self, conn, now):
        if not self._enabled(conn):
            return None, []
        snapshot = _chat_schedule(conn)
        observed = snapshot.get("observed_at")
        if type(observed) not in (int, float) or not 0 <= now - observed <= 2 * DISCOVERY_SECONDS:
            return None, []
        rules = self._rules(conn)
        fixtures = [m for m in snapshot["matches"] if isinstance(m, dict) and m.get("state") == "upcoming"
                    and _identifier(m.get("match_id")) and _identifier(m.get("event_id"))
                    and isinstance(m.get("team_ids"), list) and len(m["team_ids"]) == 2
                    and all(_identifier(i) for i in m["team_ids"]) and isinstance(m.get("url"), str)
                    and type(m.get("start_at")) in (int, float) and now < m["start_at"] <= now + CHAT_STAGE_HORIZON
                    and type(m.get("stage_until", 0)) in (int, float) and m.get("stage_until", 0) <= now
                    and any(_matches_rule(r, m["event_id"], m["team_ids"]) for r in rules)]
        return snapshot, sorted(fixtures, key=lambda m: m["start_at"])

    async def refresh_chat_stage(self):
        """Warm one subscribed fixture off the score polling and chat paths."""
        now = self.clock()
        with closing(self.db.connect()) as conn:
            polling = _read_state(conn, "cs", "polling", {})
            if now < max(polling.get("retry_at") or 0, _read_state(conn, "cs", "stage_retry", 0)):
                return
            _, candidates = self._chat_fixture(conn, now)
        if not candidates:
            return
        item = candidates[0]
        url = item["url"]
        link = _source_link(url, "match", relative=False)
        if not link or link[0] != item["match_id"]:
            return
        stage, best_of = "", None
        try:
            match = await self.source.match(url)
            if (match.match_id == item["match_id"] and match.state == "upcoming"
                    and match.event_id == item["event_id"]
                    and list(match.team_ids) == item["team_ids"]):
                stage, best_of = _clean(match.stage, 180), match.best_of
        except HltvError as error:
            if error.code in {"blocked", "rate_limited"}:
                delay = ERROR_DELAYS[error.code]
                if type(error.retry_after) in (int, float) and math.isfinite(error.retry_after):
                    delay = max(delay, error.retry_after)
                self.db.set_state("cs", "stage_retry", self.clock() + delay)
                return
        # Discovery can replace the list or subscriptions while the request is in flight.
        with self.db.transaction() as conn:
            now = self.clock()
            snapshot, current = self._chat_fixture(conn, now)
            for row in current:
                if row == item:
                    row.update(stage=stage, best_of=best_of,
                               stage_until=now + (CHAT_STAGE_TTL if stage else STAGE_SECONDS))
                    conn.execute("UPDATE state SET value=? WHERE namespace='cs' AND key='chat_schedule'",
                                 (_json(snapshot),))
                    break

    def _discover(self, schedule, results, now, previous):
        baseline = previous is None
        with self.db.transaction() as conn:
            rules = self._rules(conn)
            if not rules or not self._enabled(conn):
                return
            decided = {candidate.match_id for candidate in results if candidate.state == "finished"}
            for candidate in (*schedule, *results):
                known = conn.execute("SELECT * FROM cs_watches WHERE match_id=?", (candidate.match_id,)).fetchone()
                if known and known["closed"]:
                    continue
                if known and candidate.state == "finished" and known["seen_at"] < now - WATCH_LIFETIME:
                    conn.execute("UPDATE cs_watches SET closed=1 WHERE match_id=?", (candidate.match_id,))
                    continue
                teams = candidate.team_ids or (json.loads(known["team_ids"]) if known else ())
                event = candidate.event_id or (known["event_id"] if known else None)
                if not any(_matches_rule(rule, event, teams) for rule in rules):
                    continue
                if not known:
                    if candidate.state not in {"upcoming", "live"}:
                        if (baseline or candidate.start_at is None
                                or not max(previous, now - DELIVERY_SECONDS) <= candidate.start_at <= now
                                or not any(_matches_rule(rule, event, teams) and rule["created_at"] <= candidate.start_at
                                           for rule in rules)):
                            continue
                    if candidate.match_id in decided and candidate.state != "finished":
                        continue
                if candidate.state not in {"upcoming", "live", "finished"}:
                    continue
                next_poll = now
                if candidate.state == "upcoming" and candidate.start_at is not None:
                    next_poll = max(now, candidate.start_at - LOOKAHEAD_SECONDS)
                conn.execute(
                    "INSERT INTO cs_watches(match_id,url,event_id,team_ids,next_poll,seen_at,baseline_pending) "
                    "VALUES(?,?,?,?,?,?,?) ON CONFLICT(match_id) DO UPDATE SET url=excluded.url,event_id=excluded.event_id,"
                    "team_ids=excluded.team_ids,seen_at=excluded.seen_at,"
                    "next_poll=CASE WHEN ? THEN MIN(cs_watches.next_poll,excluded.next_poll) ELSE cs_watches.next_poll END",
                    (candidate.match_id, candidate.url, event, _json(teams), next_poll, now,
                     int(baseline and candidate.state == "live"), int(candidate.state == "upcoming")),
                )

    def _due(self, now):
        with closing(self.db.connect()) as conn:
            rules = self._rules(conn)
            candidates = conn.execute("SELECT * FROM cs_watches WHERE closed=0 AND next_poll<=? AND seen_at>=? "
                                      "ORDER BY next_poll,match_id", (now, now - WATCH_LIFETIME))
            return [dict(row) for row in candidates if any(
                _matches_rule(rule, row["event_id"], json.loads(row["team_ids"])) for rule in rules)][:DETAILS_PER_TICK]

    async def _map_stats(self, match, now):
        if match.state not in {"live", "finished"}:
            return match
        with closing(self.db.connect()) as conn:
            existing = {row["number"]: row for row in conn.execute(
                "SELECT number,payload,confirmed_at,baseline FROM cs_maps WHERE match_id=?", (match.match_id,))}
            delivered = {row["map_number"] for row in conn.execute(
                "SELECT DISTINCT map_number FROM cs_deliveries WHERE match_id=?", (match.match_id,))}
        last_number = max((game.number for game in match.maps if game.finished), default=0)
        for index, game in enumerate(match.maps):
            if not (game.finished and _score(game.score) and game.stats_url):
                continue
            if game.number in delivered:
                continue
            if game.players and all(player.headshots is not None for player in game.players):
                continue
            record = existing.get(game.number)
            if record:
                previous = json.loads(record["payload"])
                if previous["players"] and all(item.get("headshots") is not None
                                               for item in previous["players"]):
                    continue
                if (record["baseline"] and game.number != last_number
                        or now >= record["confirmed_at"] + STATS_WAIT_SECONDS):
                    continue
            try:
                players = await self.source.map_stats(game.stats_url, match_id=match.match_id,
                                                      team_ids=match.team_ids, score=game.score)
            except HltvError:
                # Match pages carry the per-map tables. The separate mapstats
                # endpoint answers bots with a harder challenge, so a missing
                # table is reported as unavailable instead of stalling the poll.
                return match
            inline = {player.name: player for player in game.players}
            players = tuple(
                replace(player, flag=player.flag or inline[player.name].flag,
                        full_name=player.full_name or inline[player.name].full_name)
                if player.name in inline else player
                for player in players
            )
            maps = list(match.maps)
            maps[index] = replace(game, players=players)
            return replace(match, maps=tuple(maps))
        return match

    @staticmethod
    def _veto_due(match, now):
        if not match.veto or match.state not in {"upcoming", "live"}:
            return False
        if match.state == "upcoming":
            return True
        # A veto published just after kickoff is still news; one from a match we
        # joined late is not.
        return match.start_at is not None and now <= match.start_at + VETO_WINDOW

    def _queue_veto(self, conn, match, event_id, rules, now):
        if not self._veto_due(match, now):
            return
        destinations = {rule["group_id"] for rule in rules if rule["created_at"] <= now
                        and _matches_rule(rule, event_id, match.team_ids)}
        if not destinations:
            return
        text = prepare_veto_text(match)
        if not text:
            return
        for group in sorted(destinations):
            if conn.execute("SELECT 1 FROM cs_veto WHERE match_id=? AND group_id=?",
                            (match.match_id, group)).fetchone():
                continue
            conn.execute("INSERT OR IGNORE INTO cs_veto(match_id,group_id,event_id,team_ids,text,created_at) "
                         "VALUES(?,?,?,?,?,?)",
                         (match.match_id, group, event_id, _json(match.team_ids), text, now))
            self.db.enqueue(f"cs:{match.match_id}:veto:group:{group}", "group", group, text,
                            now + DELIVERY_SECONDS, conn)

    def _apply(self, watched, match, now):
        if match.match_id != watched["match_id"]:
            raise HltvError("invalid")
        with self.db.transaction() as conn:
            if not self._enabled(conn):
                return
            conn.execute("UPDATE cs_watches SET next_poll=? WHERE match_id=?", (now + DETAIL_SECONDS, match.match_id))
            if match.state == "cancelled":
                conn.execute("UPDATE cs_watches SET closed=1 WHERE match_id=?", (match.match_id,))
                return
            event_id = match.event_id or watched["event_id"]
            rules = self._rules(conn)
            self._queue_veto(conn, match, event_id, rules, now)
            if match.state not in {"live", "finished"}:
                return
            conn.execute("UPDATE cs_watches SET event_id=?, team_ids=?, baseline_pending=0 WHERE match_id=?",
                         (event_id, _json(match.team_ids), match.match_id))
            current = sorted((game for game in match.maps if game.finished and _score(game.score)
                              and game.score[0] != game.score[1]), key=lambda game: game.number)
            for game in current:
                payload = _map_payload(game)
                old = conn.execute("SELECT payload FROM cs_maps WHERE match_id=? AND number=?",
                                   (match.match_id, game.number)).fetchone()
                if old and not payload["players"]:
                    previous = json.loads(old["payload"])
                    if previous["score"] == payload["score"]:
                        payload["players"] = previous["players"]
                baseline = bool(watched["baseline_pending"] and (match.state == "live" or game is not current[-1]))
                conn.execute("INSERT INTO cs_maps VALUES(?,?,?,?,?) ON CONFLICT(match_id,number) DO UPDATE SET "
                             "payload=excluded.payload", (match.match_id, game.number, _json(payload), now, int(baseline)))
            stored = list(conn.execute("SELECT number,payload,confirmed_at,baseline FROM cs_maps "
                                       "WHERE match_id=? ORDER BY number", (match.match_id,)))
            if [r["number"] for r in stored] != list(range(1, len(stored) + 1)):
                return
            maps = [json.loads(r["payload"]) for r in stored]
            terminal = (match.state == "finished" and _score(match.series_score) and any(match.series_score)
                        and (not maps or _count_wins(maps) == list(match.series_score)))
            terminal_at = watched["terminal_at"]
            if terminal and terminal_at is None:
                terminal_at = now
                conn.execute("UPDATE cs_watches SET terminal_at=? WHERE match_id=?", (terminal_at, match.match_id))
            for index, (record, game) in enumerate(zip(stored, maps, strict=True)):
                if record["baseline"]:
                    continue
                if index == len(maps) - 1 and (match.state == "finished" or _may_be_decider(match, maps)):
                    break
                if self._wait_for_stats(game["players"], record["confirmed_at"], now, self.detailed):
                    return
                self._queue(conn, match, event_id, "map", [game], _count_wins(maps[:index + 1]), (game["number"],),
                            record["confirmed_at"], rules, now)
            if terminal:
                last_stats_pending = maps and self._wait_for_stats(
                    maps[-1]["players"], stored[-1]["confirmed_at"], now, self.detailed)
                if last_stats_pending or self._wait_for_stats(match.players, terminal_at, now):
                    return
                reserve = (0, maps[-1]["number"]) if maps else (0,)
                self._queue(conn, match, event_id, "series", maps, list(match.series_score), reserve, terminal_at,
                            rules, now)
                conn.execute("UPDATE cs_watches SET closed=1 WHERE match_id=?", (match.match_id,))

    @staticmethod
    def _wait_for_stats(players, first_seen, now, detailed=False):
        if now >= first_seen + STATS_WAIT_SECONDS:
            return False
        if not players:
            return True
        # With the browser solver available, give the Rating 3.0 detail a short
        # window before publishing a scorecard that only has the basics.
        return detailed and any(item.get("kills") is not None and item.get("headshots") is None
                                for item in players)

    def _queue(self, conn, match, event_id, kind, maps, score, markers, confirmed_at, rules, now):
        if now >= confirmed_at + DELIVERY_SECONDS:
            return
        destinations = {rule["group_id"] for rule in rules if rule["created_at"] <= confirmed_at
                        and _matches_rule(rule, event_id, match.team_ids)}
        pending = [group for group in sorted(destinations) if not conn.execute(
            "SELECT 1 FROM cs_deliveries WHERE group_id=? AND match_id=? AND map_number=?",
            (group, match.match_id, markers[0])).fetchone()]
        if not pending:
            return
        report = {"kind": kind, "match_id": match.match_id, "source_url": match.url, "team_ids": list(match.team_ids),
                  "team_names": list(match.teams), "team_logos": list(match.team_logos),
                  "series_score": score, "start_at": match.start_at,
                  "event_name": match.event, "stage": match.stage, "maps": maps,
                  "series_players": _series_players(match.players, maps) if kind == "series" else []}
        report_id = conn.execute("INSERT INTO cs_reports(match_id,event_id,payload,confirmed_at) VALUES(?,?,?,?)",
                                 (match.match_id, event_id, _json(report), confirmed_at)).lastrowid
        suffix = "series" if kind == "series" else f"map:{markers[0]}"
        for group in pending:
            if conn.execute(
                "INSERT OR IGNORE INTO cs_deliveries VALUES(?,?,?,?)",
                (group, match.match_id, markers[0], report_id),
            ).rowcount:
                for marker in markers[1:]:
                    conn.execute("INSERT OR IGNORE INTO cs_deliveries VALUES(?,?,?,?)",
                                 (group, match.match_id, marker, report_id))
                self.db.enqueue(f"cs:{match.match_id}:{suffix}:group:{group}", "group", group,
                                _json({"report_id": report_id}), confirmed_at + DELIVERY_SECONDS, conn,
                                message_format="image_forward")

    async def _poll_watch(self, row, now):
        match = await self.source.match(row["url"])
        if match.match_id != row["match_id"]:
            raise HltvError("invalid")
        try:
            match = await self._map_stats(match, now)
        except HltvError:
            self._apply(row, match, self.clock())
            raise
        self._apply(row, match, self.clock())

    async def tick(self):
        async with self.lock:
            with closing(self.db.connect()) as conn:
                if not self._enabled(conn):
                    return "disabled"
                if not self._rules(conn):
                    return "idle"
                meta = _read_state(conn, "cs", "polling", {})
                previous = dict(meta)
            now = self.clock()
            if now < (meta.get("retry_at") or 0):
                return meta["state"]
            try:
                if now >= meta.get("next_discovery_at", 0):
                    schedule = await self.source.list_matches()
                    try:
                        self._save_chat_schedule(schedule, self.clock())
                    except sqlite3.Error:
                        _LOG.warning("Could not update CS group chat schedule snapshot")
                    results = await self.source.list_results()
                    self._discover(schedule, results, now, meta.get("first_discovery_at"))
                    meta.update(first_discovery_at=meta.get("first_discovery_at", now),
                                next_discovery_at=now + DISCOVERY_SECONDS, last_success_at=now)
                detail_error = None
                for row in self._due(now):
                    try:
                        await self._poll_watch(row, now)
                    except HltvError as exc:
                        if exc.code in {"blocked", "rate_limited"}:
                            raise
                        detail_error = exc
                        with self.db.transaction() as conn:
                            conn.execute("UPDATE cs_watches SET next_poll=? WHERE match_id=?",
                                         (self.clock() + DETAIL_SECONDS, row["match_id"]))
                    else:
                        meta["last_success_at"] = self.clock()
            except HltvError as exc:
                delay = ERROR_DELAYS.get(exc.code, ERROR_DELAYS["network"])
                retry = exc.retry_after
                if exc.code == "rate_limited" and type(retry) in (int, float) and math.isfinite(retry) and retry > 0:
                    delay = retry
                meta.update(state=ERROR_STATES.get(exc.code, "network_error"), retry_at=self.clock() + delay)
            else:
                state = ERROR_STATES.get(detail_error.code, "network_error") if detail_error else "ready"
                meta.update(state=state, retry_at=None)
            if meta != previous:
                self.db.set_state("cs", "polling", meta)
            return meta["state"]
