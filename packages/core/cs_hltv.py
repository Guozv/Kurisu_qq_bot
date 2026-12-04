"""Read and validate CS2 scores from HLTV's public HTML."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup, Tag

HLTV_ORIGIN = "https://www.hltv.org"
HLTV_HOSTS = {"www.hltv.org", "hltv.org"}
MAX_HTML_BYTES = 4 * 1024 * 1024
MAX_LISTED_MATCHES = 350
MAX_RETRY_AFTER = 86400
_PATHS = {
    "match": re.compile(r"/matches/([1-9][0-9]{0,9})(?:/[a-zA-Z0-9-]{1,180})?/?\Z"),
    "map": re.compile(r"/stats/matches/mapstatsid/([1-9][0-9]{0,9})(?:/[a-zA-Z0-9-]{1,180})?/?\Z"),
    "series_stats": re.compile(r"/stats/matches/([1-9][0-9]{0,9})(?:/[a-zA-Z0-9-]{1,180})?/?\Z"),
    "map_performance": re.compile(r"/stats/matches/performance/mapstatsid/([1-9][0-9]{0,9})(?:/[a-zA-Z0-9-]{1,180})?/?\Z"),
    "series_performance": re.compile(r"/stats/matches/performance/([1-9][0-9]{0,9})(?:/[a-zA-Z0-9-]{1,180})?/?\Z"),
    "player": re.compile(r"/(?:stats/)?players?/([1-9][0-9]{0,9})(?:/[a-zA-Z0-9-]{1,180})?/?\Z"),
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
_TEAM_LOGO_PATH = re.compile(r"/teamlogo/[a-zA-Z0-9_-]{1,180}\.(?:png|svg|gif|webp|jpg)\Z")
# Keep signed Imgix queries intact. Reject unrelated parameters rather than
# handing their contents downstream as part of a report.
_TEAM_LOGO_QUERY = {
    "ixlib": re.compile(r"[a-zA-Z0-9.-]{1,32}\Z"),
    "s": re.compile(r"[a-fA-F0-9]{32}\Z"),
    "w": re.compile(r"[1-9][0-9]{0,3}\Z"),
    "h": re.compile(r"[1-9][0-9]{0,3}\Z"),
}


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


@dataclass(frozen=True, slots=True)
class HltvPlayer:
    team_id: int
    name: str
    kills: int | None
    deaths: int | None
    adr: float | None
    kast: float | None
    rating: float | None
    swing: float | None = None
    opening_kills: int | None = None
    opening_deaths: int | None = None
    headshot_pct: float | None = None
    player_id: int | None = None
    country: str | None = None
    headshots: int | None = None
    assists: int | None = None
    flash_assists: int | None = None
    traded_deaths: int | None = None
    multi_kills: int | None = None
    clutches: int | None = None
    full_name: str | None = None


@dataclass(frozen=True, slots=True)
class HltvDuel:
    """Team 1 player's actual kills and deaths against a team 2 player."""

    player_id: int
    opponent_id: int
    kills: int
    deaths: int
    opening_kills: int | None = None
    opening_deaths: int | None = None
    awp_kills: int | None = None
    awp_deaths: int | None = None


@dataclass(frozen=True, slots=True)
class HltvDetails:
    players: tuple[HltvPlayer, ...]
    duels: tuple[HltvDuel, ...] = ()


@dataclass(frozen=True, slots=True)
class HltvMap:
    number: int
    name: str
    score: tuple[int, int] | None
    finished: bool
    stats_url: str | None
    players: tuple[HltvPlayer, ...]
    duels: tuple[HltvDuel, ...] = ()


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
    duels: tuple[HltvDuel, ...] = ()
    series_stats_url: str | None = None
    team_logo_urls: tuple[str | None, str | None] = (None, None)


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
    marker = card.select_one(".matchTime.matchLive, .match-time.match-live, .live-status")
    return (bool({"liveMatch-container", "liveMatch", "live-match"} & set(card.get("class", [])))
            or _text(marker).casefold() in _LIVE or card.get("data-status") in _LIVE)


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
        candidate = HltvCandidate(match_id, url, state, stamp, _card_event(card, mapping), _card_teams(card))
        previous = matches.get(match_id)
        if previous is not None:
            # Featured rows and wrappers may repeat; preserve separately verified metadata.
            candidate = replace(candidate, state="live" if previous.state == "live" else candidate.state,
                                start_at=candidate.start_at or previous.start_at, event_id=candidate.event_id or previous.event_id,
                                team_ids=candidate.team_ids or previous.team_ids)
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


def _canonical_team_logo_url(value: str) -> str | None:
    if not isinstance(value, str) or not 0 < len(value) <= 512 or re.search(r"[\x00-\x20\x7f\\]", value):
        return None
    try:
        url = urlsplit(value)
        if (url.scheme != "https" or url.netloc != "img-cdn.hltv.org" or url.fragment
                or not _TEAM_LOGO_PATH.fullmatch(url.path)):
            return None
        options = parse_qs(url.query, keep_blank_values=True, strict_parsing=True, max_num_fields=4)
    except ValueError:
        return None
    if any(key not in _TEAM_LOGO_QUERY or len(values) != 1 or not _TEAM_LOGO_QUERY[key].fullmatch(values[0])
           for key, values in options.items()):
        return None
    return urlunsplit(("https", "img-cdn.hltv.org", url.path, url.query, ""))


def _team_logo(node: Tag, team_id: int) -> str | None:
    # HLTV emits light and dark assets for some teams. Use the marked dark
    # variant for our dark report if present, then a regular team logo.
    groups = (node.select("img.night-only"), node.select("img.team-logo, img.teamLogo"), node.select("img"))
    images = list(dict.fromkeys(image for group in groups for image in group))
    for image in images:
        anchor = image.find_parent("a", href=True)
        linked = _source_link(anchor.get("href"), "team") if anchor else None
        if linked and linked[0] != team_id:
            continue
        for attribute in ("src", "data-src", "data-original"):
            if source := _canonical_team_logo_url(image.get(attribute)):
                return source
    return None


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


def _swing(value: str) -> float | None:
    number = value.replace("−", "-").removesuffix("%").strip()
    if not re.fullmatch(r"[+-]?[0-9]{1,3}(?:\.[0-9]{1,5})?", number):
        return None
    parsed = float(number)
    return parsed if -100 <= parsed <= 100 else None


def _duel_counts(value: str) -> tuple[int, int] | None:
    pair = re.fullmatch(r"([0-9]{1,3})\s*[-–:/]\s*([0-9]{1,3})", value)
    return (int(pair[1]), int(pair[2])) if pair else None


def _split_metric(value: str) -> tuple[int, int] | None:
    pair = re.fullmatch(r"([0-9]{1,3})\s*\(\s*([0-9]{1,3})\s*\)", value)
    if pair and int(pair[2]) <= int(pair[1]):
        return int(pair[1]), int(pair[2])
    return None


def _first_int(value: str) -> int | None:
    match = re.fullmatch(r"([0-9]{1,3})(?:\s*\([0-9]{1,3}\))?", value)
    return _number(match[1]) if match else None


def _fields(table: Tag) -> tuple[dict[str, int], bool]:
    row = table.select_one("thead tr") or table.find("tr")
    labels: dict[str, int] = {}
    rating3 = False
    if row is None:
        return labels, rating3
    for index, cell in enumerate(row.find_all(["th", "td"], recursive=False)):
        label = _text(cell).casefold().replace("–", "-")
        aliases = {
            "player": "name", "players": "name", "kills": "kills", "k": "kills", "k (hs)": "kills_hs",
            "deaths": "deaths", "d": "deaths", "d (t)": "deaths_traded", "assists": "assists",
            "a": "assists", "a (f)": "assists_flash", "headshot %": "headshot_pct", "hs%": "headshot_pct",
            "headshots": "headshots", "hs": "headshots", "swing": "swing", "round swing": "swing",
            "op.k-d": "opening", "op. k-d": "opening", "opening k-d": "opening", "opening kills": "opening_kills",
            "opening deaths": "opening_deaths", "first kills": "opening_kills", "first deaths": "opening_deaths",
            "mks": "multi_kills", "1vsx": "clutches",
            "adr": "adr", "kast": "kast", "k-d": "kd", "k–d": "kd", "k/d": "kd", "k - d": "kd",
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


def _player_country(row: Tag) -> str | None:
    for flag in row.select("img[src]"):
        attrs = _parts(flag.get("src"), relative=True)
        path = attrs.path if attrs else ""
        code = re.search(r"/flags/(?:[0-9]+x[0-9]+/)?([a-zA-Z]{2})\.(?:svg|png|gif)\Z", path)
        if code:
            return code[1].upper()
    return None


def _player_names(player: Tag) -> tuple[str, str | None]:
    nickname = player.select_one(".player-nick, .player-nickname, .playerNickname, .nickname")
    nick = _text(nickname, 50) or _clean(player.get("data-nickname") or player.get("data-nick"), 50) or _text(player, 50)
    cell = player.find_parent("td") or player
    full = cell.select_one(".player-full-name, .playerFullName, .player-realname, .playerRealName, .full-name")
    # Source content, not an invented augmentation of a nickname. The title
    # often preserves typographic quotation marks in a full display name.
    candidates = [player.get("data-full-name"), player.get("data-player-name"), _text(full, 100),
                  cell.get("data-full-name"), cell.get("data-player-name"),
                  nickname.get("data-full-name") if nickname else None, player.get("title"),
                  nickname.get("title") if nickname else None, player.get("aria-label")]
    for candidate in candidates:
        name = _clean(candidate, 100)
        if (name.casefold() != nick.casefold() and name.casefold() not in _INVALID_TEXT and any(ch.isalpha() for ch in name)
                and not re.match(r"(?i)(?:click\b|view\b|(?:player )?profile\b|(?:player )?stats\b|go to\b)", name)):
            return nick, name
    return nick, None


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
        nick, full_name = _player_names(player)
        if not nick or nick.casefold() in _INVALID_TEXT or nick.casefold() in names:
            continue
        kill_value = _text(_column(row, ".st-kills", indices, "kills_hs" if "kills_hs" in indices else "kills"))
        death_value = _text(_column(row, ".st-deaths", indices, "deaths_traded" if "deaths_traded" in indices else "deaths"))
        assist_value = _text(_column(row, ".st-assists", indices, "assists_flash" if "assists_flash" in indices else "assists"))
        kills = _first_int(kill_value)
        deaths = _first_int(death_value)
        assists = _first_int(assist_value)
        kd = _duel_counts(_text(_column(row, ".st-kd, .st-killsdeaths, .st-kills-deaths", indices, "kd")))
        if kd:
            kills = kills if kills is not None else kd[0]
            deaths = deaths if deaths is not None else kd[1]
        kill_split = _split_metric(kill_value) if "kills_hs" in indices else None
        death_split = _split_metric(death_value) if "deaths_traded" in indices else None
        assist_split = _split_metric(assist_value) if "assists_flash" in indices else None
        headshots = kill_split[1] if kill_split else _first_int(_text(_column(row, ".st-headshots", indices, "headshots")))
        if kills is not None and headshots is not None and headshots > kills:
            headshots = None
        headshot_pct = _metric_float(_text(_column(row, ".st-headshot-percent", indices, "headshot_pct")), 100)
        if headshot_pct is None and kills and headshots is not None:
            headshot_pct = round(headshots / kills * 100, 2)
        opening = _duel_counts(_text(_column(row, ".st-opkd, .st-opening", indices, "opening")))
        opening_kills = opening[0] if opening else _first_int(_text(_column(row, ".st-opening-kills", indices, "opening_kills")))
        opening_deaths = opening[1] if opening else _first_int(_text(_column(row, ".st-opening-deaths", indices, "opening_deaths")))
        swing = _swing(_text(_column(row, ".st-swing, .st-roundswing", indices, "swing")))
        adr = _metric_float(_text(_column(row, ".st-adr", indices, "adr")), 500)
        kast = _metric_float(_text(_column(row, ".st-kast", indices, "kast")), 100)
        rating_node = _column(row, ".st-rating", indices, "rating")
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
        player_link = _linked(player, "player")
        if any(value is not None for value in (kills, deaths, adr, kast, rating, swing, opening_kills, opening_deaths)):
            output.append(HltvPlayer(
                team_id, nick, kills, deaths, adr, kast, rating,
                swing=swing, opening_kills=opening_kills, opening_deaths=opening_deaths, headshot_pct=headshot_pct,
                player_id=player_link[0] if player_link else None, country=_player_country(row), headshots=headshots,
                assists=assists, flash_assists=assist_split[1] if assist_split else None,
                traded_deaths=death_split[1] if death_split else None,
                multi_kills=_first_int(_text(_column(row, ".st-mks", indices, "multi_kills"))),
                clutches=_first_int(_text(_column(row, ".st-clutches", indices, "clutches"))),
                full_name=full_name,
            ))
            names.add(nick.casefold())
    return output[:12]


def _table_team(table: Tag, teams: dict[str, int]) -> int | None:
    attr = _id(table.get("data-team-id"))
    if attr:
        return attr
    heading = table.select_one(".st-teamname") or table.find("thead") or table.find("caption")
    linked = _linked(heading, "team") or _linked(heading, "stats_team")
    if linked:
        return linked[0]
    return teams.get(_text(heading).casefold()) if heading and "st-teamname" in heading.get("class", []) else None


def _players(section: Tag | None, team_ids: tuple[int, int], names: tuple[str, str]) -> tuple[HltvPlayer, ...]:
    if section is None:
        return ()
    tables = section.select("table.stats-table.totalstats")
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
    maps = []
    for index, holder in enumerate(soup.select(".mapholder"), start=1):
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
        players = _players(sections.get(_map_key(name)), team_ids, teams) if finished else ()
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
    series_refs = {
        found[1] for anchor in soup.select("a[href]")
        if _text(anchor).casefold() == "detailed stats" and (found := _source_link(anchor.get("href"), "series_stats"))
    } if state == "finished" else set()
    return HltvMatch(match_id, clean_url, state, start_at, event_ref[0] if event_ref else None, event, stage,
                     best_of, team_ids, teams, series_score, tuple(maps), players,
                     series_stats_url=next(iter(series_refs)) if len(series_refs) == 1 else None,
                     team_logo_urls=(_team_logo(team_nodes[0], team_ids[0]), _team_logo(team_nodes[1], team_ids[1])))


def _stats_players(soup: BeautifulSoup, *, match_id=None, team_ids=None, score=None) -> tuple[HltvPlayer, ...]:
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


def parse_hltv_map_stats(html: bytes | str, *, match_id=None, team_ids=None, score=None) -> tuple[HltvPlayer, ...]:
    return _stats_players(BeautifulSoup(html, "html.parser"), match_id=match_id, team_ids=team_ids, score=score)


def _details_overview(html: bytes | str, kind: str, stats_id: int, match_id: int,
                      team_ids: tuple[int, int], score: tuple[int, int]) -> tuple[tuple[HltvPlayer, ...], str | None]:
    soup = BeautifulSoup(html, "html.parser")
    canonical = soup.select_one('link[rel="canonical"][href]')
    if canonical:
        identity = _source_link(canonical.get("href"), kind)
        if not identity or identity[0] != stats_id:
            raise HltvError("invalid")
    players = _stats_players(soup, match_id=match_id, team_ids=team_ids, score=score)
    perf_kind = "map_performance" if kind == "map" else "series_performance"
    links = {
        target[1] for anchor in soup.select("a[href]") if _text(anchor).casefold() == "performance"
        and (target := _source_link(anchor.get("href"), perf_kind)) and target[0] == stats_id
    }
    return players, next(iter(links)) if len(links) == 1 else None


def _matrix_scope(table: Tag) -> str | None:
    # On layouts with three panels the site labels them All, First kills and
    # AWP kills. Use the panel identity if the markup carries it.
    for node in (table, *list(table.parents)[:4]):
        if not isinstance(node, Tag):
            continue
        names = " ".join(str(node.get(key, "")) for key in ("id", "class", "data-type", "data-filter", "data-kill-type"))
        key = re.sub(r"[^a-z0-9 ]+", " ", names.casefold())
        if re.search(r"\b(?:opening|first\s*kills?|firstkills)\b", key):
            return "opening"
        if re.search(r"\bawp(?:\s*kills?)?\b", key):
            return "awp"
        if re.search(r"\b(?:all|allkills|all\s*kills?|total)\b", key):
            return "all"
    return None


def _matrix_tables(soup: BeautifulSoup) -> tuple[list[Tag], bool]:
    # Interpret table order only inside the real Kill matrix section with all
    # three documented tabs, not arbitrary tables in the rest of the page.
    headings = soup.find_all(string=lambda value: isinstance(value, str) and value.strip().casefold() == "kill matrix",
                             limit=2)
    if len(headings) != 1 or headings[0].parent.name in {"script", "style"}:
        return [], False
    tables = []
    tabs = set()
    for element in headings[0].next_elements:
        if isinstance(element, str):
            label = element.strip().casefold()
            if label in {"player performance overview", "navigation"}:
                break
            if not tables and label in {"all", "first kills", "awp kills"}:
                tabs.add(label)
        elif isinstance(element, Tag) and element.name == "table" and element.find_parent("table") is None:
            tables.append(element)
            if len(tables) > 3:
                return [], False
    return tables, tabs == {"all", "first kills", "awp kills"}


def _read_matrix(table: Tag, sides: tuple[set[int], set[int]]) -> dict[tuple[int, int], tuple[int, int]] | None:
    rows = table.find_all("tr", limit=16)
    if len(rows) < 2 or len(rows) > 13:
        return None
    header = rows[0].find_all(["th", "td"], recursive=False)
    if not 2 <= len(header) <= 13:
        return None
    columns = [link[0] for cell in header[1:] if (link := _linked(cell, "player")) is not None]
    if len(columns) != len(header) - 1 or len(set(columns)) != len(columns):
        return None
    if set(columns) <= sides[0]:
        column_side = 0
    elif set(columns) <= sides[1]:
        column_side = 1
    else:
        return None
    result = {}
    seen = set()
    for row in rows[1:]:
        cells = row.find_all(["th", "td"], recursive=False)
        if len(cells) != len(columns) + 1:
            return None
        link = _linked(cells[0], "player")
        if link is None or link[0] not in sides[1 - column_side] or link[0] in seen:
            return None
        player_id = link[0]
        seen.add(player_id)
        for opponent_id, cell in zip(columns, cells[1:], strict=True):
            counts = _duel_counts(_text(cell))
            if counts:
                if column_side == 1:
                    result[player_id, opponent_id] = counts
                else:
                    result[opponent_id, player_id] = counts[1], counts[0]
    return result


def parse_hltv_kill_matrix(html: bytes | str, *, stats_url: str, team_ids: tuple[int, int],
                           players: tuple[HltvPlayer, ...]) -> tuple[HltvDuel, ...]:
    origin = next(((kind, found) for kind in ("map", "series_stats")
                   if (found := _source_link(stats_url, kind, relative=False))), None)
    if origin is None:
        raise HltvError("invalid")
    kind, overview = origin
    overview_id = overview[0]
    perf_kind = "map_performance" if kind == "map" else "series_performance"
    soup = BeautifulSoup(html, "html.parser")
    canonical = soup.select_one('link[rel="canonical"][href]')
    if canonical:
        identity = _source_link(canonical.get("href"), perf_kind)
        if not identity or identity[0] != overview_id:
            raise HltvError("invalid")
    # The Performance tab links to the corresponding Overview, which was
    # already checked against the match's backlink, teams and score.
    if not any(_text(anchor).casefold() == "overview" and (back := _source_link(anchor.get("href"), kind))
               and back[0] == overview_id for anchor in soup.select("a[href]")):
        raise HltvError("invalid")
    sides = tuple({p.player_id for p in players if p.team_id == team_id and p.player_id is not None}
                  for team_id in team_ids)
    if len(sides) != 2 or not all(sides) or sides[0] & sides[1]:
        return ()
    tables, documented_order = _matrix_tables(soup)
    matrices = {}
    for index, table in enumerate(tables):
        scope = _matrix_scope(table)
        if scope is None and documented_order and len(tables) == 3:
            scope = ("all", "opening", "awp")[index]
        if scope is None or scope in matrices:
            return ()
        matrix = _read_matrix(table, sides)
        if matrix is None:
            return ()
        matrices[scope] = matrix
    return tuple(
        HltvDuel(*pair, *overall, *matrices.get("opening", {}).get(pair, (None, None)),
                 *matrices.get("awp", {}).get(pair, (None, None)))
        for pair, overall in matrices.get("all", {}).items()
    )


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


class HltvClient:
    def __init__(self, settings=None, *, transport=None):
        # Settings is accepted for the same construction pattern as other sources.
        self.transport = transport

    async def _download(self, url: str) -> bytes:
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

    async def _details(self, url: str, kind: str, *, match_id: int, team_ids: tuple[int, int],
                       score: tuple[int, int]) -> HltvDetails:
        overview = _source_link(url, kind, relative=False)
        if overview is None:
            raise HltvError("invalid")
        html = await self._download(overview[1])
        players, performance_url = await asyncio.to_thread(
            _details_overview, html, kind, overview[0], match_id, team_ids, score)
        if not performance_url or not players:
            return HltvDetails(players)
        try:
            perf_html = await self._download(performance_url)
            duels = await asyncio.to_thread(parse_hltv_kill_matrix, perf_html, stats_url=overview[1],
                                            team_ids=team_ids, players=players)
        except HltvError as error:
            if error.code == "rate_limited":
                raise
            # Supplementary statistics must not discard confirmed scores or
            # trigger retry loops on an infrastructure access restriction.
            duels = ()
        return HltvDetails(players, duels)

    async def map_details(self, url: str, *, match_id: int, team_ids: tuple[int, int],
                          score: tuple[int, int]) -> HltvDetails:
        return await self._details(url, "map", match_id=match_id, team_ids=team_ids, score=score)

    async def series_details(self, url: str, *, match_id: int, team_ids: tuple[int, int],
                             score: tuple[int, int]) -> HltvDetails:
        return await self._details(url, "series_stats", match_id=match_id, team_ids=team_ids, score=score)
