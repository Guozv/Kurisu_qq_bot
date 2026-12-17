"""Read and validate CS2 scores from HLTV's public HTML."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from bs4 import BeautifulSoup, Tag

from packages.core import solver_budget

try:
    from curl_cffi.requests import AsyncSession as _BrowserSession
except ImportError:  # The httpx transport below still works for injected test transports.
    _BrowserSession = None

HLTV_ORIGIN = "https://www.hltv.org"
HLTV_HOSTS = {"www.hltv.org", "hltv.org"}
MAX_HTML_BYTES = 4 * 1024 * 1024
MAX_LISTED_MATCHES = 350
MAX_RETRY_AFTER = 86400
# HLTV answers scripted HTTP clients with a Cloudflare challenge. A browser TLS
# fingerprint is what gets the real page; Chromium fingerprints stay challenged.
BROWSER_IMPERSONATE = "safari17_0"
BROWSER_HEADERS = {"Accept": "text/html, application/xhtml+xml", "Accept-Language": "en-US,en;q=0.9"}
# /stats/ pages sit behind an interactive Turnstile challenge that no plain HTTP
# client passes. FlareSolverr drives a real browser and hands back the HTML.
SOLVER_TIMEOUT = 120
_PATHS = {
    "match": re.compile(r"/matches/([1-9][0-9]{0,9})(?:/[a-zA-Z0-9-]{1,180})?/?\Z"),
    "series_stats": re.compile(r"/stats/matches/([1-9][0-9]{0,9})(?:/[a-zA-Z0-9-]{1,180})?/?\Z"),
    "map": re.compile(r"/stats/matches/mapstatsid/([1-9][0-9]{0,9})(?:/[a-zA-Z0-9-]{1,180})?/?\Z"),
    "team": re.compile(r"/team/([1-9][0-9]{0,9})(?:/[a-zA-Z0-9-]{1,180})?/?\Z"),
    "event": re.compile(r"/events/([1-9][0-9]{0,9})(?:/[a-zA-Z0-9-]{1,180})?/?\Z"),
    "stats_team": re.compile(r"/stats/teams/([1-9][0-9]{0,9})(?:/[a-zA-Z0-9-]{1,180})?/?\Z"),
}
_INVALID_TEXT = {"", "-", "–", "—", "?", "tba", "tbd", "unknown", "default"}
_FINISHED = {"finished", "complete", "completed", "ended", "over", "match over", "map over"}
_LIVE = {"live", "in progress", "playing", "running"}
_REMOVED = {"cancelled", "canceled", "deleted", "postponed", "match deleted", "match postponed", "match cancelled"}
_CHALLENGE_TITLE = re.compile(
    r"<title\b[^>]*>\s*(?:just a moment|attention required|checking your browser)", re.I,
)


class HltvError(RuntimeError):
    """A bounded source failure category, without URLs, HTML or response headers."""

    def __init__(self, code: str, retry_after: float | None = None):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class HltvCandidate:
    match_id: int
    url: str
    state: str
    start_at: float | None
    event_id: int | None
    team_ids: tuple[int, ...]
    teams: tuple[str, ...] = ()
    event_name: str = ""


@dataclass(frozen=True, slots=True)
class HltvPlayer:
    team_id: int
    name: str
    kills: int | None
    deaths: int | None
    adr: float | None
    kast: float | None
    rating: float | None
    # Rating 3.0 detail, published only on the per-map stats page.
    opening_kills: int | None = None
    opening_deaths: int | None = None
    multikills: int | None = None
    clutches: int | None = None
    headshots: int | None = None
    assists: int | None = None
    flash_assists: int | None = None
    traded_deaths: int | None = None
    swing: float | None = None
    flag: str | None = None
    full_name: str | None = None


@dataclass(frozen=True, slots=True)
class HltvMap:
    number: int
    name: str
    score: tuple[int, int] | None
    finished: bool
    stats_url: str | None
    players: tuple[HltvPlayer, ...]


@dataclass(frozen=True, slots=True)
class HltvMatch:
    match_id: int
    url: str
    state: str
    start_at: float | None
    event_id: int | None
    event: str
    stage: str
    best_of: int | None
    team_ids: tuple[int, int]
    teams: tuple[str, str]
    series_score: tuple[int, int] | None
    maps: tuple[HltvMap, ...]
    players: tuple[HltvPlayer, ...]
    team_logos: tuple[str, ...] = ()
    veto: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class HltvEvent:
    """One HLTV Big Event or featured ongoing tournament."""

    event_id: int
    name: str
    url: str
    start_at: float | None = None
    end_at: float | None = None
    location: str = ""
    prize: str = ""
    ongoing: bool = False


def _parts(value: str, *, relative: bool):
    if not isinstance(value, str) or not 1 <= len(value) <= 1024 or re.search(r"[\x00-\x20\x7f\\]", value):
        return None
    try:
        parts = urlsplit(value)
        if not parts.scheme and not parts.netloc:
            return parts if relative and value.startswith("/") and not value.startswith("//") else None
        if (parts.scheme == "https" and parts.hostname in HLTV_HOSTS and parts.port in {None, 443}
                and parts.username is None and parts.password is None):
            return parts
    except ValueError:
        pass
    return None


def _source_link(value: str, kind: str, *, relative=True) -> tuple[int, str] | None:
    parts = _parts(value, relative=relative)
    match = _PATHS[kind].fullmatch(parts.path) if parts else None
    return (int(match[1]), HLTV_ORIGIN + parts.path.rstrip("/")) if match else None


def parse_hltv_subscription_url(value: str, kind: str) -> int:
    candidate = _source_link(value, kind, relative=False) if kind in {"event", "team"} else None
    if candidate is None:
        raise ValueError("请提供 HLTV 的赛事或队伍完整链接。")
    return candidate[0]


def _clean(value, limit=160) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(re.sub(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2060-\u206f]", " ", value).split())[:limit]


def _text(node: Tag | None, limit=160) -> str:
    return _clean(node.get_text(" ", strip=True), limit) if node is not None else ""


_FLAG_SRC = re.compile(r"/img/static/flags/[^/]+/([a-zA-Z]{2})\.(?:gif|png)\Z")
_ASSET_HOSTS = {"img-cdn.hltv.org", "www.hltv.org"}


def _asset_url(value) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= 500 or not value.isascii():
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if (parts.scheme != "https" or parts.hostname not in _ASSET_HOSTS
            or parts.username is not None or parts.password is not None):
        return None
    return value


def _team_logo(node: Tag | None) -> str | None:
    image = node.select_one("img.logo[src]") if node is not None else None
    return _asset_url(image.get("src")) if image is not None else None


def _flag_code(node: Tag) -> str | None:
    image = node.select_one("img.flag[src]")
    match = _FLAG_SRC.search(image.get("src")) if image is not None else None
    return match[1].upper() if match else None


def _full_name(node: Tag) -> str | None:
    label = node.select_one(".gtSmartphone-only.statsPlayerName")
    if label is None:
        return None
    value = re.sub(r"\s*'\s*([^']*?)\s*'\s*", r" '\1' ", _text(label, 80))
    value = " ".join(value.split())
    return value if "'" in value else None


def _number(value, limit=999) -> int | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value):
        value = int(value)
        return value if value <= limit else None
    return None


def _id(value) -> int | None:
    value = _number(value, 9_999_999_999)
    return value if value else None


def _maybe_pair(left: int | None, right: int | None) -> tuple[int, int] | None:
    return (left, right) if left is not None and right is not None else None


def _timestamp(value) -> float | None:
    # HLTV stores Unix milliseconds; some cards expose Unix seconds.
    if not isinstance(value, str) or not re.fullmatch(r"(?:[0-9]{10}|[0-9]{13})", value):
        return None
    timestamp = int(value) / 1000 if len(value) == 13 else float(value)
    # A date from an unrelated control must not become current CS2 match data.
    return timestamp if 1_682_899_200 <= timestamp < 4_102_444_800 else None


def _linked(node: Tag | None, kind: str) -> tuple[int, str] | None:
    if node is None:
        return None
    if node.name == "a":
        found = _source_link(node.get("href"), kind)
        if found:
            return found
    for item in node.select("a[href]"):
        found = _source_link(item.get("href"), kind)
        if found:
            return found
    return None


def _uid_list(parent: Tag, keys: tuple[str, ...]) -> tuple[int, ...]:
    return tuple(key for attr in keys if (key := _id(parent.get(attr))) is not None)


def _card_teams(card: Tag) -> tuple[int, ...]:
    possible = [
        card,
        *card.select("[team1][team2], [data-team1][data-team2], [data-team1-id][data-team2-id]"),
    ]
    for node in possible:
        for keys in (("team1", "team2"), ("data-team1", "data-team2"), ("data-team1-id", "data-team2-id")):
            team_ids = _uid_list(node, keys)
            if len(team_ids) == 2 and team_ids[0] != team_ids[1]:
                return team_ids
    team_ids = tuple(dict.fromkeys(link[0] for node in card.select("a[href]") if (link := _linked(node, "team"))))
    return team_ids if len(team_ids) == 2 else ()


def _event_filter_mapping(soup: BeautifulSoup) -> dict[str, int]:
    ids: dict[str, set[int]] = {}
    for anchor in soup.select(".event-filter-popup a[href], .events-container a[href]"):
        name_node = anchor.select_one(".event-name, .featured-event-tooltip-content")
        if name_node is None:
            continue
        name = _text(name_node).casefold()
        parts = _parts(anchor.get("href"), relative=True)
        event = _source_link(anchor.get("href"), "event")
        if event is not None:
            candidate = event[0]
        elif parts and parts.path.rstrip("/") in {"/matches", "/results"}:
            options = parse_qs(parts.query).get("event", [])
            candidate = _id(options[0]) if len(options) == 1 else None
        else:
            candidate = None
        if name and candidate:
            ids.setdefault(name, set()).add(candidate)
    return {name: next(iter(options)) for name, options in ids.items() if len(options) == 1}


def _card_event(card: Tag, event_names: dict[str, int]) -> int | None:
    linked = _linked(card, "event")
    if linked:
        return linked[0]
    candidates = _uid_list(card, ("data-event-id", "data-eventid", "eventid"))
    if candidates:
        return candidates[0]
    event = card.select_one(".matchEventLogo, .event-logo, .event-name, .matchEvent")
    if event:
        name = _clean(event.get("title")) or _text(event)
        return event_names.get(name.casefold())
    return None


def _card_live(card: Tag) -> bool:
    # Current cards mark live state on the wrapper attribute; older ones use a class.
    if card.get("live") in {"true", "1"} or card.get("data-livescore-match"):
        return True
    marker = card.select_one(".matchTime.matchLive, .match-time.match-live, .live-status, .match-meta-live")
    return (bool({"liveMatch-container", "liveMatch", "live-match", "live-match-container"}
                 & set(card.get("class", [])))
            or _text(marker).casefold() in _LIVE or card.get("data-status") in _LIVE)


def _card_names(card: Tag) -> tuple[str, ...]:
    """Read the two team names a schedule card shows, when it knows them."""
    def collect(selector: str) -> list[str]:
        found = []
        for node in card.select(selector):
            name = _text(node, 40)
            if name and name.casefold() not in _INVALID_TEXT and name not in found:
                found.append(name)
        return found

    names = collect(".match-teamname, .match-team-name, .teamName, .team-name")
    if len(names) < 2:
        names = collect(".match-team") or names
    return tuple(names[:2]) if len(names) >= 2 else ()


def _card_event_name(card: Tag) -> str:
    node = card.select_one(".match-event")
    if node is None:
        return ""
    headline = _clean(node.get("data-event-headline"), 80)
    return headline or _text(node.select_one(".text-ellipsis") or node, 80)


def _has_no_listed_matches(soup: BeautifulSoup, *, results: bool) -> bool:
    expected = "no results" if results else "no matches"
    areas = soup.select(".results-all, .results-list, .liveMatches, .upcomingMatches, .match-list, .no-matches, .empty-state")
    return any(_text(area, 200).casefold().startswith(expected) for area in areas)


def parse_hltv_list(html: bytes | str, *, results=False) -> tuple[HltvCandidate, ...]:
    soup = BeautifulSoup(html, "html.parser")
    mapping = _event_filter_mapping(soup)
    if results:
        cards = soup.select(".result-con, .result-card")
    else:
        cards = soup.select(".liveMatch-container, .liveMatch, .upcomingMatch, .match-wrapper, .live-match, .upcoming-match")
    matches: dict[int, HltvCandidate] = {}
    for card in cards[:MAX_LISTED_MATCHES * 2]:
        link = _linked(card, "match")
        if link is None:
            continue
        match_id, url = link
        stamp_node = card.select_one(".matchTime[data-unix], .match-time[data-unix], [data-start-time]")
        stamp = _timestamp(card.get("data-zonedgrouping-entry-unix" if results else "data-unix"))
        if stamp_node is not None:
            stamp = _timestamp(stamp_node.get("data-unix") or stamp_node.get("data-start-time")) or stamp
        state = "finished" if results else "live" if _card_live(card) else "upcoming"
        candidate = HltvCandidate(match_id, url, state, stamp, _card_event(card, mapping), _card_teams(card),
                                  _card_names(card), _card_event_name(card))
        previous = matches.get(match_id)
        if previous is not None:
            # Featured rows and wrappers may repeat; preserve separately verified metadata.
            candidate = replace(candidate, state="live" if previous.state == "live" else candidate.state,
                                start_at=candidate.start_at or previous.start_at, event_id=candidate.event_id or previous.event_id,
                                team_ids=candidate.team_ids or previous.team_ids,
                                teams=candidate.teams or previous.teams,
                                event_name=candidate.event_name or previous.event_name)
        matches[match_id] = candidate
        if len(matches) >= MAX_LISTED_MATCHES:
            break
    if not matches and not _has_no_listed_matches(soup, results=results):
        raise HltvError("invalid")
    return tuple(matches.values())


def _team(node: Tag | None, *, stats=False) -> tuple[int, str] | None:
    link = _linked(node, "team") or (_linked(node, "stats_team") if stats else None)
    if node is None or link is None:
        return None
    name = _text(node.select_one(".teamName, .team-name, .team-name-column"))
    if not name:
        name = next((_text(anchor) for anchor in node.select("a[href]") if _linked(anchor, "team") == link
                     or stats and _linked(anchor, "stats_team") == link), "")
    if not name:
        logo = node.select_one("img.team-logo[title], img.team-logo[alt]")
        if logo is not None:
            name = _clean(logo.get("title") or logo.get("alt"))
    if name.casefold() in _INVALID_TEXT:
        return None
    return link[0], name


def _format(soup: BeautifulSoup) -> tuple[int | None, str]:
    details = soup.select_one(".veto-box .preformatted-text, .preformatted-text")
    if details is None:
        return None, ""
    text = details.get_text("\n", strip=True)
    lines = [_clean(line, 240) for line in text.splitlines()]
    best_of = next((int(match[1]) for line in lines if (match := re.search(r"\bbest of\s*([1235])\b", line, re.I))), None)
    stage = " · ".join(line.lstrip("* ") for line in lines
                       if line.lstrip("* ").strip() and not re.match(r"best of\b", line, re.I))[:240]
    return best_of, stage


_VETO_STEP = re.compile(r"[0-9]{1,2}\.\s+\S")


def _veto_lines(soup: BeautifulSoup) -> tuple[str, ...]:
    """The published veto steps; the page also renders a simulated veto we must skip."""
    box = (soup.select_one(".veto-box.real-veto-only")
           or soup.select_one(".veto-box:not(.simulated-veto)"))
    if box is None:
        return ()
    lines = []
    for node in box.select(".padding > div"):
        text = _text(node, 120)
        if _VETO_STEP.match(text):
            lines.append(text)
    return tuple(lines[:12])


def _match_state(info: Tag, soup: BeautifulSoup, start_at: float | None) -> str:
    action = info.select_one(".countdown, .match-status")
    if action is None:
        countdowns = soup.select(".countdown", limit=2)
        if len(countdowns) == 1:
            action = countdowns[0]
    value = _text(action).casefold() or str(info.get("data-status", "")).casefold()
    if value in _FINISHED:
        return "finished"
    if value in _LIVE:
        return "live"
    if value in _REMOVED or "forfeit" in value:
        return "cancelled"
    if value == "scheduled" or value.startswith("starts in") or start_at is not None and not value:
        return "upcoming"
    # Upcoming snapshots use numerical countdown labels.
    if start_at is not None and re.fullmatch(r"(?:(?:[0-9]+[dhms]|[0-9]+:[0-9]+)\s*){1,4}", value):
        return "upcoming"
    # "1h : 26m : 58s" is the same countdown with separators.
    if start_at is not None and re.fullmatch(r"(?:\s*[0-9]{1,2}\s*[dhms]\s*:?\s*)+", value):
        return "upcoming"
    return "unknown"


def _final_round_score(score: tuple[int, int] | None) -> bool:
    return score is not None and max(score) >= 13 and abs(score[0] - score[1]) >= 2


def _map_key(name: str) -> str:
    key = re.sub(r"[^a-z0-9]", "", name.casefold())
    return key.removeprefix("de") if key in {"deancient", "deanubis", "dedust2", "deinferno", "demirage",
                                            "denuke", "deoverpass", "detrain", "devertigo", "decache"} else key


_MAP_SLUGS = {
    "anc": "ancient", "anb": "anubis", "cch": "cache", "d2": "dust2", "inf": "inferno",
    "mrg": "mirage", "nuke": "nuke", "ovp": "overpass", "trn": "train", "vtg": "vertigo",
}


def _score_from_labels(parent: Tag, selector: str) -> int | None:
    return _number(_text(parent.select_one(selector)))


def _metric_float(value, maximum) -> float | None:
    value = value.removesuffix("%").strip()
    if not re.fullmatch(r"(?:[0-9]{1,4})(?:\.[0-9]{1,5})?", value):
        return None
    parsed = float(value)
    return parsed if parsed <= maximum else None


def _first_int(value: str) -> int | None:
    match = re.fullmatch(r"([0-9]{1,3})(?:\s*\([0-9]{1,3}\))?", value)
    return _number(match[1]) if match else None


def _parenthetical(value: str) -> int | None:
    """Read the detail count of cells like "16 (12)" (headshots, traded, flash)."""
    match = re.fullmatch(r"[0-9]{1,4}\s*\(([0-9]{1,4})\)", value)
    return int(match[1]) if match else None


def _opening(value: str) -> tuple[int | None, int | None]:
    match = re.fullmatch(r"([0-9]{1,3})\s*:\s*([0-9]{1,3})", value)
    return (int(match[1]), int(match[2])) if match else (None, None)


def _percent(value: str) -> float | None:
    match = re.fullmatch(r"([+-]?[0-9]{1,4}(?:\.[0-9]{1,3})?)%", value)
    return float(match[1]) if match else None


def _fields(table: Tag) -> tuple[dict[str, int], bool]:
    row = table.select_one("thead tr") or table.find("tr")
    labels: dict[str, int] = {}
    rating3 = False
    if row is None:
        return labels, rating3
    for index, cell in enumerate(row.find_all(["th","td"], recursive=False)):
        label = _text(cell).casefold()
        aliases = {
            "player": "name", "players": "name", "kills": "kills", "k": "kills", "k (hs)": "kills",
            "deaths": "deaths", "d": "deaths", "d (t)": "deaths",
            "adr": "adr", "kast": "kast", "k-d": "kd", "k–d": "kd", "k/d": "kd", "k - d": "kd",
            "swing": "swing", "round swing": "swing",
            "rating 3.0": "rating", "3.0 rating": "rating",
        }
        if label in aliases:
            labels[aliases[label]] = index
        if ("rating" in label and "3.0" in label) or (label == "3.0" and "st-rating" in cell.get("class", [])):
            rating3 = True
            labels["rating"] = index
    return labels, rating3


def _column(row: Tag, css: str, indices: dict[str, int], key: str) -> Tag | None:
    found = row.select_one(css)
    if found is not None:
        return found
    cells = row.find_all("td", recursive=False)
    index = indices.get(key)
    return cells[index] if index is not None and index < len(cells) else None


def _player_rows(table: Tag, team_id: int) -> list[HltvPlayer]:
    indices, table_rating3 = _fields(table)
    output = []
    names = set()
    for row in table.select("tr")[:30]:
        player = row.select_one('.st-player a, .player-name a, a[href^="/stats/players/"], a[href^="/player/"]')
        if player is None:
            player = _column(row, ".st-player, .player-name", indices, "name")
        if player is None:
            continue
        nick = (_text(player.select_one(".player-nick, .smartphone-only.statsPlayerName"), 50)
                or _text(player, 50))
        if not nick or nick.casefold() in _INVALID_TEXT or nick.casefold() in names:
            continue
        kills = _first_int(_text(_column(row, ".st-kills", indices, "kills")))
        deaths = _first_int(_text(_column(row, ".st-deaths", indices, "deaths")))
        kd = re.fullmatch(r"([0-9]{1,3})\s*[-–:/]\s*([0-9]{1,3})",
                          _text(_column(row, ".st-kd, .st-killsdeaths, .st-kills-deaths, td.kd", indices, "kd")))
        if kd:
            kills = kills if kills is not None else int(kd[1])
            deaths = deaths if deaths is not None else int(kd[2])
        adr = _metric_float(_text(_column(row, ".st-adr, td.adr", indices, "adr")), 500)
        kast = _metric_float(_text(_column(row, ".st-kast, td.kast", indices, "kast")), 100)
        rating_node = _column(row, ".st-rating, td.rating", indices, "rating")
        rating = None
        if rating_node is not None:
            version = rating_node.select_one(".ratingDesc, .rating-description")
            identified = (_text(version).casefold() in {"3.0", "rating 3.0"}
                          if version is not None else table_rating3)
            if identified:
                value = _text(rating_node)
                if version is not None:
                    value = " ".join(piece.strip() for piece in rating_node.strings if version not in piece.parents).strip()
                rating = _metric_float(value, 10)
        if any(value is not None for value in (kills, deaths, adr, kast, rating)):
            opening_kills, opening_deaths = _opening(_text(_column(row, ".st-opkd", indices, "opening")))
            output.append(HltvPlayer(
                team_id=team_id, name=nick, kills=kills, deaths=deaths, adr=adr, kast=kast, rating=rating,
                opening_kills=opening_kills, opening_deaths=opening_deaths,
                multikills=_number(_text(_column(row, ".st-mks", indices, "mks")), 99),
                clutches=_number(_text(_column(row, ".st-clutches", indices, "clutches")), 99),
                headshots=_parenthetical(_text(_column(row, ".st-kills", indices, "kills"))),
                assists=_first_int(_text(_column(row, ".st-assists", indices, "assists"))),
                flash_assists=_parenthetical(_text(_column(row, ".st-assists", indices, "assists"))),
                traded_deaths=_parenthetical(_text(_column(row, ".st-deaths", indices, "deaths"))),
                swing=_percent(_text(_column(row, ".st-roundSwing, td.swing", indices, "swing"))),
                flag=_flag_code(row),
                full_name=_full_name(row),
            ))
            names.add(nick.casefold())
    return output[:12]


def _table_team(table: Tag, teams: dict[str, int]) -> int | None:
    attr = _id(table.get("data-team-id"))
    if attr:
        return attr
    heading = (table.select_one(".st-teamname") or table.select_one("tr.header-row")
               or table.find("thead") or table.find("caption"))
    linked = _linked(heading, "team") or _linked(heading, "stats_team")
    if linked:
        return linked[0]
    return teams.get(_text(heading).casefold()) if heading and "st-teamname" in heading.get("class", []) else None


def _players(section: Tag | None, team_ids: tuple[int, int], names: tuple[str, str]) -> tuple[HltvPlayer, ...]:
    if section is None:
        return ()
    tables = section.select("table.stats-table.totalstats, table.totalstats")
    if not tables:
        tables = section.select("table.stats-table")
    if len(tables) != 2:
        return ()
    team_names = {name.casefold(): team_id for name, team_id in zip(names, team_ids, strict=True)}
    ids = tuple(_table_team(table, team_names) for table in tables)
    if all(ids) and set(ids) == set(team_ids):
        assigned = ids
    elif all(found is None or found == expected for found, expected in zip(ids, team_ids, strict=True)):
        assigned = team_ids
    else:
        return ()
    return tuple(player for table, team_id in zip(tables, assigned, strict=True)
                 for player in _player_rows(table, team_id))


def _stat_sections(soup: BeautifulSoup) -> dict[str, Tag]:
    sections = {}
    for section in soup.select(".stats-content[id], .stats-content[data-map], #all-content"):
        raw = section.get("data-map") or section.get("id") or ""
        short = _map_key(str(raw).removesuffix("-content"))
        short = _MAP_SLUGS.get(short, short)
        if short:
            sections.setdefault(short, section)
    return sections


def parse_hltv_match(html: bytes | str, url: str) -> HltvMatch:
    link = _source_link(url, "match", relative=False)
    if link is None:
        raise HltvError("invalid")
    match_id, clean_url = link
    soup = BeautifulSoup(html, "html.parser")
    info = soup.select_one(".timeAndEvent")
    team_nodes = (soup.select_one(".team1-gradient"), soup.select_one(".team2-gradient"))
    first, second = (_team(node) for node in team_nodes)
    if info is None or first is None or second is None or first[0] == second[0]:
        raise HltvError("invalid")
    canonical = soup.select_one('link[rel="canonical"][href]')
    observed_match = _source_link(canonical.get("href"), "match") if canonical else None
    if observed_match is not None and observed_match[0] != match_id:
        raise HltvError("invalid")
    team_ids, teams = (first[0], second[0]), (first[1], second[1])
    start_node = info.select_one(".date[data-unix], [data-unix]")
    start_at = _timestamp(start_node.get("data-unix")) if start_node else None
    event_node = info.select_one(".event")
    event_ref = _linked(event_node, "event")
    event = _text(event_node, 220)
    state = _match_state(info, soup, start_at)
    best_of, stage = _format(soup)
    sections = _stat_sections(soup)
    # Live pages also render the simulated veto as .mapholder nodes; only the
    # real map list below them is authoritative.
    real_maps = [holder for holder in soup.select(".mapholder")
                 if "simulated-map" not in holder.get("class", [])]
    maps = []
    for index, holder in enumerate(real_maps, start=1):
        if index > 7:
            break
        name = _text(holder.select_one(".mapname"), 80)
        if name.casefold() in _INVALID_TEXT:
            continue
        score = _maybe_pair(_score_from_labels(holder, ".results-left .results-team-score"),
                            _score_from_labels(holder, ".results-right .results-team-score"))
        stats = holder.select_one("a.results-stats[href]")
        stat_link = _source_link(stats.get("href"), "map") if stats else None
        flags = set(holder.get("class", []))
        explicit_end = (str(holder.get("data-status", "")).casefold() in _FINISHED
                        or bool({"finished", "map-finished", "results-played"} & flags))
        signed_result = stat_link is not None and holder.select_one(
            ".results-left .won, .results-right .won, .results-left.won, .results-right.won",
        ) is not None
        names = tuple(_text(holder.select_one(f".results-{side} .results-teamname")) for side in ("left", "right"))
        if all(names) and tuple(name.casefold() for name in names) == tuple(team.casefold() for team in reversed(teams)):
            score = tuple(reversed(score)) if score is not None else None
        elif all(names) and tuple(name.casefold() for name in names) != tuple(team.casefold() for team in teams):
            continue
        finished = (state in {"live", "finished"} and _final_round_score(score)
                    and (state == "finished" or explicit_end or signed_result))
        section = sections.get(str(stat_link[0])) if stat_link else None
        players = (_players(section or sections.get(_map_key(name)), team_ids, teams)
                   if finished else ())
        maps.append(HltvMap(index, name, score, finished, stat_link[1] if stat_link else None, players))
    total = tuple(sum(1 for item in maps if item.finished and item.score[i] > item.score[1-i]) for i in range(2))
    score_limit = best_of or 5
    explicit_series = _maybe_pair(*(_score_from_labels(node, ".won, .lost, .tie, .team-score, .matchScore") for node in team_nodes))
    # BO1 headers can report rounds instead of map wins. Map totals are then the series count.
    if explicit_series is not None and (sum(explicit_series) > score_limit or any(x < total[i] for i, x in enumerate(explicit_series))):
        explicit_series = None
    if state == "finished" and explicit_series is not None and total != (0, 0) and explicit_series != total:
        # Do not attach incomplete/contradictory maps to a final series.
        raise HltvError("invalid")
    series_score = explicit_series or (total if total != (0, 0) else None)
    if state == "finished" and series_score == (0, 0):
        series_score = None
    players = _players(sections.get("all"), team_ids, teams) if state == "finished" else ()
    logos = tuple(logo for node in team_nodes if (logo := _team_logo(node)) is not None)
    return HltvMatch(match_id, clean_url, state, start_at, event_ref[0] if event_ref else None, event, stage,
                     best_of, team_ids, teams, series_score, tuple(maps), players, logos, _veto_lines(soup))


def parse_hltv_map_stats(html: bytes | str, *, match_id=None, team_ids=None, score=None) -> tuple[HltvPlayer, ...]:
    soup = BeautifulSoup(html, "html.parser")
    info = soup.select_one(".match-info-box")
    if info is None:
        raise HltvError("invalid")
    first, second = (_team(info.select_one(selector), stats=True) for selector in (".team-left", ".team-right"))
    if first is None or second is None or first[0] == second[0]:
        raise HltvError("invalid")
    actual_ids = (first[0], second[0])
    parent = _linked(soup.select_one(".match-page-link"), "match")
    if match_id is not None and (parent is None or parent[0] != match_id):
        raise HltvError("invalid")
    if team_ids is not None and set(actual_ids) != set(team_ids):
        raise HltvError("invalid")
    actual_score = _maybe_pair(_score_from_labels(info, ".team-left .bold, .team-left .team-score"),
                               _score_from_labels(info, ".team-right .bold, .team-right .team-score"))
    if score is not None and team_ids is not None:
        expected = tuple(score[team_ids.index(team_id)] for team_id in actual_ids)
        if actual_score != expected:
            raise HltvError("invalid")
    return _players(soup, actual_ids, (first[1], second[1]))


def _event_timestamps(anchor: Tag) -> tuple[float | None, float | None]:
    stamps = [ts for span in anchor.select("[data-unix]") if (ts := _timestamp(span.get("data-unix"))) is not None]
    start_at = stamps[0] if stamps else None
    end_at = stamps[1] if len(stamps) >= 2 else start_at
    return start_at, end_at


def _is_non_match_event(name: str, url: str, teams_text: str = "") -> bool:
    return ("hltv awards" in name.casefold()
            or "/hltv-awards" in url.casefold()
            or teams_text.strip() == "-")


def parse_hltv_big_events(html: bytes | str) -> tuple[HltvEvent, ...]:
    """Parse featured ongoing and upcoming HLTV Big Events from /events HTML."""
    soup = BeautifulSoup(html, "html.parser")
    if soup.select_one(".events-page, .big-events, .ongoing-events-holder") is None:
        raise HltvError("invalid")
    seen: dict[int, HltvEvent] = {}

    for anchor in soup.select("#FEATURED a.ongoing-event[href]"):
        link = _source_link(anchor.get("href"), "event")
        if link is None:
            continue
        event_id, url = link
        name = _text(anchor.select_one(".event-name-small .text-ellipsis, .event-name-small, .event-name"), 120)
        if not name:
            img = anchor.select_one("img[alt], img[title]")
            if img is not None:
                name = _clean(img.get("alt") or img.get("title"), 120)
        if not name or _is_non_match_event(name, url) or event_id in seen:
            continue
        start_at, end_at = _event_timestamps(anchor)
        location = _text(anchor.select_one(".big-event-location, .location-span"), 80)
        if location.casefold() in _INVALID_TEXT:
            location = ""
        seen[event_id] = HltvEvent(
            event_id=event_id, name=name, url=url,
            start_at=start_at, end_at=end_at, location=location, ongoing=True,
        )

    for anchor in soup.select(".big-events a.big-event[href], .big-events a[href]"):
        link = _source_link(anchor.get("href"), "event")
        if link is None or link[0] in seen:
            continue
        event_id, url = link
        name = _text(anchor.select_one(".big-event-name"), 120)
        if not name:
            continue
        prize, teams_val = "", ""
        for val_node, desc_node in zip(anchor.select(".col-value"), anchor.select(".col-desc"), strict=False):
            desc = _text(desc_node, 80).casefold()
            val = _text(val_node, 60)
            if desc.startswith("prize"):
                if val.casefold() not in _INVALID_TEXT and val.casefold() != "other":
                    prize = val
            elif desc.startswith("teams"):
                teams_val = val
        if _is_non_match_event(name, url, teams_val):
            continue
        location = _text(anchor.select_one(".big-event-location"), 80)
        if location.casefold() in _INVALID_TEXT:
            location = ""
        start_at, end_at = _event_timestamps(anchor)
        seen[event_id] = HltvEvent(
            event_id=event_id, name=name, url=url,
            start_at=start_at, end_at=end_at, location=location, prize=prize, ongoing=False,
        )

    ordered = sorted(seen.values(), key=lambda ev: (not ev.ongoing, ev.start_at is None, ev.start_at or 0.0, ev.event_id))
    return tuple(ordered[:100])


def _retry_after(value: str | None) -> float | None:
    if not value or len(value) > 96:
        return None
    if value.isascii() and value.isdecimal() and len(value) <= 10:
        return float(min(MAX_RETRY_AFTER, int(value)))
    try:
        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return min(MAX_RETRY_AFTER, max(0.0, (when - datetime.now(timezone.utc)).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return None


_FETCH_PATHS = ("/ranking", "/search", "/player/", "/team/", "/stats/", "/events", "/news/")


class HltvClient:
    def __init__(self, settings=None, *, transport=None, browser=None, solver=None, solver_transport=None):
        # Settings is accepted for the same construction pattern as other sources.
        # `transport` keeps the httpx path available to tests; production sends a
        # browser TLS fingerprint so Cloudflare returns the real page.
        self.transport, self.browser = transport, browser
        configured = getattr(settings, "flaresolverr_url", "") or ""
        self.solver = (solver if solver is not None else configured).rstrip("/")
        self.solver_transport = solver_transport
        self._session = None
        self._solver_dir = Path(getattr(settings, "data_dir", "data")) / "solver-runtime"
        self._solver_idle = getattr(settings, "flaresolverr_idle_seconds", 0)

    def _browser(self):
        if self.browser is not None:
            return self.browser
        if self._session is None:
            if _BrowserSession is None:
                raise HltvError("network")
            self._session = _BrowserSession(impersonate=BROWSER_IMPERSONATE, trust_env=False,
                                            headers=BROWSER_HEADERS)
        return self._session

    async def _download(self, url: str) -> bytes:
        if self.transport is not None:
            return await self._download_http(url)
        try:
            return await self._download_browser(url)
        except HltvError as exc:
            # /stats/ pages need an interactive challenge solve; hand those to
            # the browser service instead of failing the whole poll.
            if exc.code != "blocked" or not self.solver:
                raise
            return await self._download_solved(url)

    async def _download_solved(self, url: str) -> bytes:
        endpoint = self.solver + "/v1"
        request = {"cmd": "request.get", "url": url, "maxTimeout": (SOLVER_TIMEOUT - 15) * 1000}
        if self._solver_idle:
            request["session"] = solver_budget.WARM_SESSION

        async def fetch():
            async with asyncio.timeout(SOLVER_TIMEOUT):
                async with httpx.AsyncClient(transport=self.solver_transport, trust_env=False,
                                             timeout=httpx.Timeout(SOLVER_TIMEOUT - 10, connect=5.0)) as client:
                    response = await client.post(endpoint, json=request)
                    return response.json()

        try:
            data = await solver_budget.limited(self._solver_dir, (endpoint, url, self._solver_idle),
                                               SOLVER_TIMEOUT, self._solver_idle, fetch)
        except solver_budget.Busy:
            raise HltvError("rate_limited", 5) from None
        except (TimeoutError, httpx.HTTPError, OSError, ValueError):
            raise HltvError("network") from None
        if data.get("status") != "ok":
            message = str(data.get("message", "")).casefold()
            raise HltvError("blocked" if "challenge" in message or "timeout" in message else "network")
        body = (data.get("solution") or {}).get("response")
        if not isinstance(body, str) or not body:
            raise HltvError("invalid")
        content = body.encode("utf-8", errors="replace")
        if len(content) > MAX_HTML_BYTES:
            raise HltvError("invalid")
        if _CHALLENGE_TITLE.search(content[:8192].decode("utf-8", errors="replace")):
            raise HltvError("blocked")
        return content

    async def _download_browser(self, url: str, *, redirects: bool = False) -> bytes:
        content = bytearray()
        try:
            async with asyncio.timeout(10):
                async with self._browser().stream("GET", url, timeout=8.0,
                                                  allow_redirects=redirects) as response:
                    if redirects:
                        landed = _parts(str(response.url), relative=False)
                        if landed is None or not landed.path.startswith(_FETCH_PATHS):
                            raise HltvError("invalid")
                    status = response.status_code
                    if status in (401, 403) or response.headers.get("cf-mitigated", "").casefold() == "challenge":
                        raise HltvError("blocked")
                    if status == 429:
                        raise HltvError("rate_limited", _retry_after(response.headers.get("retry-after")))
                    if status >= 500:
                        raise HltvError("network")
                    if status != 200 or response.headers.get("content-type", "").partition(";")[0].strip().casefold() not in {
                        "text/html", "application/xhtml+xml",
                    }:
                        raise HltvError("invalid")
                    # curl decompresses transparently, so Content-Encoding is not an invariant here.
                    async for chunk in response.aiter_content(65536):
                        if len(content) + len(chunk) > MAX_HTML_BYTES:
                            raise HltvError("invalid")
                        content.extend(chunk)
        except HltvError:
            raise
        except (TimeoutError, OSError):
            # curl_cffi request errors subclass OSError.
            raise HltvError("network") from None
        if _CHALLENGE_TITLE.search(content[:8192].decode("utf-8", errors="replace")):
            raise HltvError("blocked")
        return bytes(content)

    async def _download_http(self, url: str) -> bytes:
        try:
            async with asyncio.timeout(10):
                async with httpx.AsyncClient(
                    transport=self.transport, trust_env=False, follow_redirects=False,
                    timeout=httpx.Timeout(8.0, connect=4.0),
                    headers={"User-Agent": "Kurisu-CS-Results/1.0", "Accept": "text/html, application/xhtml+xml",
                             "Accept-Encoding": "identity"},
                ) as client, client.stream("GET", url) as response:
                    status = response.status_code
                    if status in (401, 403) or response.headers.get("cf-mitigated", "").casefold() == "challenge":
                        raise HltvError("blocked")
                    if status == 429:
                        raise HltvError("rate_limited", _retry_after(response.headers.get("retry-after")))
                    if status >= 500:
                        raise HltvError("network")
                    if status != 200 or response.headers.get("content-type", "").partition(";")[0].strip().casefold() not in {
                        "text/html", "application/xhtml+xml",
                    }:
                        raise HltvError("invalid")
                    if response.headers.get("content-encoding", "identity").strip().casefold() not in {"", "identity"}:
                        raise HltvError("invalid")
                    content = bytearray()
                    async for chunk in response.aiter_bytes(65536):
                        if len(content) + len(chunk) > MAX_HTML_BYTES:
                            raise HltvError("invalid")
                        content.extend(chunk)
        except (TimeoutError, httpx.HTTPError):
            raise HltvError("network") from None
        if _CHALLENGE_TITLE.search(content[:8192].decode("utf-8", errors="replace")):
            raise HltvError("blocked")
        return bytes(content)

    async def list_matches(self) -> tuple[HltvCandidate, ...]:
        html = await self._download(HLTV_ORIGIN + "/matches")
        return await asyncio.to_thread(parse_hltv_list, html)

    async def list_results(self) -> tuple[HltvCandidate, ...]:
        html = await self._download(HLTV_ORIGIN + "/results")
        return await asyncio.to_thread(parse_hltv_list, html, results=True)

    async def list_big_events(self) -> tuple[HltvEvent, ...]:
        html = await self.fetch(HLTV_ORIGIN + "/events")
        return await asyncio.to_thread(parse_hltv_big_events, html)

    async def fetch(self, url: str) -> bytes:
        """Read one named HLTV page (ranking, search, profile) outside the match path."""
        parts = _parts(url, relative=False)
        if parts is None or not parts.path.startswith(_FETCH_PATHS):
            raise HltvError("invalid")
        if self.transport is not None:
            return await self._download_http(url)
        # /ranking/teams redirects to the current month, so follow redirects here.
        try:
            return await self._download_browser(url, redirects=True)
        except HltvError as exc:
            if exc.code != "blocked" or not self.solver:
                raise
            return await self._download_solved(url)

    async def scoreboard_asset(self, url: str, resource_type: str):
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.netloc not in {"www.hltv.org", "hltv.org",
                "static.hltv.org", "img-cdn.hltv.org", "resources.hltv.org"}):
            raise HltvError("invalid")
        prefixes = {"stylesheet": ("text/css",), "image": ("image/",),
                    "font": ("font/", "application/font", "application/octet-stream")}
        try:
            async with self._browser().stream("GET", url, timeout=8, allow_redirects=False) as response:
                mime = response.headers.get("content-type", "").split(";")[0].lower()
                if response.status_code != 200 or not mime.startswith(prefixes.get(resource_type, ())):
                    raise HltvError("invalid")
                body = bytearray()
                async for chunk in response.aiter_content(65536):
                    if len(body) + len(chunk) > 5 * 1024 * 1024:
                        raise HltvError("invalid")
                    body.extend(chunk)
                return mime, bytes(body)
        except (TimeoutError, OSError):
            raise HltvError("network") from None

    async def scoreboard_html(self, url: str) -> bytes:
        """Read a public report page with the same client used for match polling."""
        if not any(_source_link(url, kind, relative=False) for kind in ("match", "map", "series_stats")):
            raise HltvError("invalid")
        return await self._download(url)

    async def match(self, url: str) -> HltvMatch:
        link = _source_link(url, "match", relative=False)
        if link is None:
            raise HltvError("invalid")
        html = await self._download(link[1])
        return await asyncio.to_thread(parse_hltv_match, html, link[1])

    async def map_stats(self, url: str, *, match_id=None, team_ids=None, score=None) -> tuple[HltvPlayer, ...]:
        link = _source_link(url, "map", relative=False)
        if link is None:
            raise HltvError("invalid")
        html = await self._download(link[1])
        return await asyncio.to_thread(parse_hltv_map_stats, html, match_id=match_id, team_ids=team_ids, score=score)
