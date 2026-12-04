"""Build the first QQ node and native-resolution CS2 scorecards from a stored report."""
from __future__ import annotations

import io
import math
import re
import unicodedata
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont

from packages.core.cs_artwork import decode_cs_art
from packages.core.cs_duels_presentation import render_duel_card


WIDTH = 1414
DETAIL_WIDTH = 1294
MAX_IMAGE_BYTES = 1024 * 1024
MAX_PLAYERS = 20
MAP_NAMES = {
    "mirage": "荒漠迷城",
    "inferno": "炼狱小镇",
    "nuke": "核子危机",
    "ancient": "远古遗迹",
    "overpass": "死亡游乐园",
    "anubis": "阿努比斯",
    "dust2": "炙热沙城 II",
    "dust 2": "炙热沙城 II",
    "vertigo": "殒命大厦",
}
_MATCH_PATH = re.compile(r"/matches/([1-9][0-9]{0,11})(?:/[a-z0-9_-]+)?/?\Z")

# Square tables, centered metric columns and a separate map-selection strip
# follow the match-page Match stats layout, not the stats-directory layout.
_BACKGROUND = "#1b1f23"
_BAR = "#354250"
_HEADER = "#232d38"
_ROW = "#2d3844"
_LINE = "#495867"
_MUTED = "#919a9e"
_LINK = "#86a3be"
_POSITIVE = "#0cc100"
_NEGATIVE = "#fb1d1d"
_MISSING = "–"


def _text(value: object, limit: int, *, required=False) -> str:
    if not isinstance(value, str):
        raise ValueError("Invalid CS report text")
    safe = " ".join("".join(ch for ch in value[: 4 * limit] if not unicodedata.category(ch).startswith("C")
                            or ch in "\n\t\r").split())[:limit]
    if required and not safe:
        raise ValueError("Missing CS report text")
    return safe


def _int_pair(value: object, maximum: int) -> tuple[int, int]:
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or any(type(number) is not int or not 0 <= number <= maximum for number in value)):
        raise ValueError("Invalid CS report score")
    return value[0], value[1]


def _source(value: object, match_id: object) -> str:
    if (not isinstance(value, str) or not 1 <= len(value) <= 400 or not value.isascii()
            or any(ord(ch) <= 32 or ord(ch) == 127 for ch in value)
            or type(match_id) is not int or not 0 < match_id < 10**12):
        raise ValueError("Invalid HLTV report source")
    parts = urlsplit(value)
    path = _MATCH_PATH.fullmatch(parts.path)
    if (parts.scheme != "https" or parts.netloc != "www.hltv.org" or parts.query or parts.fragment
            or path is None or int(path[1]) != match_id):
        raise ValueError("Invalid HLTV report source")
    return value


def _reported_number(value: object, maximum: int, *, whole=False) -> int | float | None:
    if value is None:
        return None
    if (type(value) not in ((int,) if whole else (int, float)) or not 0 <= value <= maximum
            or not math.isfinite(value)):
        raise ValueError("Invalid CS player statistic")
    return value


def _players(value: object, teams: tuple[int, int]) -> tuple[list[tuple[str, ...]], list[tuple[str, ...]]]:
    if not isinstance(value, list) or len(value) > MAX_PLAYERS:
        raise ValueError("Invalid CS player list")

    def display(number, style: str, suffix: str = "") -> str:
        return _MISSING if number is None else format(number, style) + suffix

    rows: tuple[list[tuple[str, ...]], list[tuple[str, ...]]] = ([], [])
    for item in value:
        if not isinstance(item, dict) or type(item.get("team_id")) is not int or item["team_id"] not in teams:
            raise ValueError("Invalid CS player team")
        name = _text(item.get("name"), 48, required=True)
        kills = _reported_number(item.get("kills"), 10_000, whole=True)
        deaths = _reported_number(item.get("deaths"), 10_000, whole=True)
        adr = _reported_number(item.get("adr"), 1000)
        kast = _reported_number(item.get("kast"), 100)
        rating = _reported_number(item.get("rating"), 10)
        swing = item.get("swing")
        if swing is not None and (type(swing) not in (int, float) or not -100 <= swing <= 100):
            raise ValueError("Invalid CS player statistic")
        first_kills = _reported_number(item.get("opening_kills"), 10_000, whole=True)
        first_deaths = _reported_number(item.get("opening_deaths"), 10_000, whole=True)
        headshot_pct = _reported_number(item.get("headshot_pct"), 100)
        extras = tuple(_reported_number(item.get(field), 10_000, whole=True) for field in (
            "headshots", "assists", "flash_assists", "traded_deaths", "multi_kills", "clutches",
        ))
        rows[teams.index(item["team_id"])].append((
            name, f"{display(kills, 'd')}-{display(deaths, 'd')}" if kills is not None or deaths is not None else _MISSING,
            display(swing, "+.2f", "%"), display(adr, ".1f"), display(kast, ".1f", "%"), display(rating, ".2f"),
            display(first_kills, "d"), display(first_deaths, "d"), display(headshot_pct, ".1f", "%"),
            *(display(value, "d") for value in extras),
            _text(item.get("full_name") or "", 100), _text(item.get("country") or "", 2).upper(),
        ))
    return rows


@lru_cache(maxsize=16)
def _font(size: int, bold=False):
    font = ImageFont.truetype(Path(__file__).with_name("assets") / "cs" / "OpenSans.ttf", size)
    if bold:
        font.set_variation_by_name("Bold")
    return font


def _fit(value, font, pixels):
    if font.getlength(value) <= pixels:
        return value
    while value and font.getlength(value + "…") > pixels:
        value = value[:-1]
    return value + "…"


def _ink(draw, xy, value, size, *, color=_MUTED, bold=False, anchor="lm"):
    draw.text(xy, value, font=_font(size, bold), fill=color, anchor=anchor)


def _artwork(image, data, x, center_y, width, height):
    icon = decode_cs_art(data, (width, height))
    if icon:
        image.paste(icon, (x + (width - icon.width) // 2, center_y - icon.height // 2), icon)
    return icon is not None


def _player_label(draw, entry, x, y, available, short):
    nick, full = entry[0], entry[15]
    if short or not full:
        _ink(draw, (x, y), _fit(nick, _font(24), available), 24, color=_LINK)
        return
    where = full.casefold().find(nick.casefold())
    if where == -1:
        first, sep, rest = full.partition(" ")
        full = f"{first} '{nick}'{sep}{rest}"
        where = len(first) + 2
    for part, bold in ((full[:where], False), (full[where:where + len(nick)], True),
                       (full[where + len(nick):], False)):
        if not part or available <= 16:
            continue
        chunk = _fit(part, _font(24, bold), available)
        _ink(draw, (x, y), chunk, 24, color=_LINK, bold=bold)
        moved = _font(24, bold).getlength(chunk)
        x += moved
        available -= moved
        if chunk != part:
            break


def _stat_color(value, role):
    if value == _MISSING:
        return _MUTED
    if role == "swing":
        signed = float(value.removesuffix("%"))
        return _POSITIVE if signed > 0 else _NEGATIVE if signed < 0 else _MUTED
    if role == "rating":
        rating = float(value)
        return _POSITIVE if rating > 1.05 else _NEGATIVE if rating < 0.95 else _MUTED
    return _MUTED


def _pair(first, second, *, paren=False):
    if first == second == _MISSING:
        return _MISSING
    return f"{first} ({second})" if paren else f"{first} : {second}"


def _detailed_values(entry):
    kd = entry[1].split("-", 1)
    kills, deaths = kd if len(kd) == 2 else (_MISSING, _MISSING)
    return (
        _pair(entry[6], entry[7]), entry[13], entry[4], entry[14],
        _pair(kills, entry[9], paren=True), _pair(entry[10], entry[11], paren=True),
        _pair(deaths, entry[12], paren=True), entry[3], entry[2], entry[5],
    )


def _score_table(image, draw, bounds, y, name, entries, logo, flags, detailed):
    left, right = bounds[0], bounds[-1]
    head, step = (68, 62) if detailed else (60, 60)
    body_start = y + head
    bottom = body_start + step * max(1, len(entries))
    base = _BAR if detailed else _HEADER
    draw.rectangle((left, y, right - 1, body_start - 1), fill=base)
    if detailed:
        draw.rectangle((left, y, right - 1, y + 1), fill=_LINE)
    header_y = (y + body_start) // 2
    icon_size = 36 if detailed else 48
    team_x = left + 22
    if _artwork(image, logo, left + 12, header_y, icon_size, icon_size):
        team_x = left + icon_size + 20
    team_font_size = 25 if detailed else 28
    _ink(draw, (team_x, header_y), _fit(name, _font(team_font_size, True), bounds[1] - team_x - 12),
         team_font_size, color=_MUTED if detailed else _LINK, bold=True)
    centers = [(a + b) // 2 for a, b in zip(bounds[1:-1], bounds[2:], strict=True)]
    labels = (("opening", "MKs", "KAST", "1vsX", "K (hs)", "A (f)", "D (t)", "ADR", "Swing", "rating")
              if detailed else ("K-D", "Swing", "ADR", "KAST", "rating"))
    for cx, label in zip(centers, labels, strict=True):
        if label == "rating":
            _ink(draw, (cx, header_y - 7), "Rating", 24, bold=True, anchor="mm")
            _ink(draw, (cx, header_y + 13), "3.0", 17, anchor="mm")
        elif label == "opening":
            _ink(draw, (cx, header_y - 15), "Op.", 17, anchor="mm")
            _ink(draw, (cx, header_y + 6), "K-D", 24, bold=True, anchor="mm")
        else:
            _ink(draw, (cx, header_y), label, 24, bold=True, anchor="mm")

    for i, entry in enumerate(entries):
        at = body_start + step * i
        middle = at + step // 2
        draw.rectangle((left, at, right - 1, at + step - 1), fill=_ROW if not i % 2 else base)
        flag_x = left + (10 if detailed else 20)
        have_flag = _artwork(image, flags.get(entry[16]), flag_x, middle, 36, 24)
        player_x = left + (56 if detailed else 65) if have_flag else flag_x
        _player_label(draw, entry, player_x, middle, bounds[1] - player_x - 12, detailed)
        values = _detailed_values(entry) if detailed else entry[1:6]
        for cx, value, label in zip(centers, values, labels, strict=True):
            _ink(draw, (cx, middle), value, 24, color=_stat_color(value, label.casefold()),
                 bold=label == "rating", anchor="mm")
    if not entries:
        draw.rectangle((left, body_start, right - 1, bottom - 1), fill=_ROW)
        _ink(draw, (left + 22, body_start + step // 2), "Player statistics not available", 21)
    for x in bounds[1:-1]:
        draw.line((x - 1, y, x - 1, bottom - 1), fill=_LINE, width=2)
    for y_line in range(body_start - 1, bottom - 1, step):
        draw.line((left, y_line, right - 1, y_line), fill=_LINE, width=2)
    draw.line((left, bottom, right - 1, bottom), fill="#0e1113", width=2)
    return bottom


def _encode(image):
    output = io.BytesIO()
    image.save(output, "PNG", optimize=True)
    payload = output.getvalue()
    if not 0 < len(payload) <= MAX_IMAGE_BYTES:
        raise ValueError("CS scorecard exceeds upload limit")
    return payload


def _artwork_parts(artwork):
    logos = artwork.get("logos") if isinstance(artwork, dict) else None
    flags = artwork.get("flags") if isinstance(artwork, dict) else None
    return (logos if isinstance(logos, list) and len(logos) == 2 else [None, None],
            flags if isinstance(flags, dict) else {})


def _paint_card(heading, matchup, scores, rows, map_lines, artwork=None):
    """The normal Match stats panel as shown in the supplied HLTV reference."""
    height = 112 + sum(60 * (1 + max(1, len(side))) for side in rows)
    image = Image.new("RGB", (WIDTH, height), _BACKGROUND)
    draw = ImageDraw.Draw(image)
    draw.rectangle((28, 0, 1303, 62), fill=_BAR)
    draw.line((28, 61, 1303, 61), fill=_LINE, width=2)
    _ink(draw, (48, 29), "All maps", 24, color=_LINK, bold=True)
    labels = map_lines if heading == "All maps" else [heading.rsplit("/", 1)[-1].strip()]
    x = 171
    for label in labels:
        width = _font(24).getlength(label)
        if x + width > 1050:
            break
        _ink(draw, (x, 29), label, 24, color=_LINK)
        x += width + 30
    _ink(draw, (1284, 29), "Detailed stats", 24, color=_LINK, anchor="rm")
    logos, flags = _artwork_parts(artwork)
    bounds = (28, 695, 825, 957, 1063, 1185, 1304)
    second = _score_table(image, draw, bounds, 83, matchup[0], rows[0], logos[0], flags, False) + 20
    _score_table(image, draw, bounds, second, matchup[1], rows[1], logos[1], flags, False)
    return _encode(image)


def _paint_detail(matchup, rows, artwork=None):
    """The Players table from HLTV Detailed stats, default raw/Both view."""
    height = 116 + sum(68 + 62 * max(1, len(side)) for side in rows)
    image = Image.new("RGB", (DETAIL_WIDTH, height), _BACKGROUND)
    draw = ImageDraw.Draw(image)
    _ink(draw, (16, 39), "Players", 24, color="#6d767c", bold=True)
    draw.rounded_rectangle((588, 18, 763, 69), radius=8, fill=_BAR)
    _ink(draw, (675, 44), "Eco-adjusted", 24, color="#75808a", anchor="mm")
    _ink(draw, (788, 44), "Side", 24, color="#75808a")
    draw.rounded_rectangle((843, 19, 1291, 69), radius=8, fill=_BAR)
    draw.rounded_rectangle((843, 19, 936, 69), radius=8, fill="#425971")
    draw.rectangle((926, 19, 934, 69), fill="#425971")
    _ink(draw, (888, 45), "Both", 24, bold=True, color="#ffffff", anchor="mm")
    _ink(draw, (999, 45), "Terrorist", 24, color="#75808a", anchor="mm")
    draw.line((1064, 19, 1064, 69), fill=_LINE, width=2)
    _ink(draw, (1178, 45), "Counter-Terrorist", 24, color="#75808a", anchor="mm")
    logos, flags = _artwork_parts(artwork)
    bounds = (16, 295, 393, 465, 571, 649, 775, 875, 971, 1059, 1177, 1292)
    second = _score_table(image, draw, bounds, 78, matchup[0], rows[0], logos[0], flags, True) + 34
    _score_table(image, draw, bounds, second, matchup[1], rows[1], logos[1], flags, True)
    return _encode(image)


def _hs_line(players, scope):
    values = []
    for player in players:
        pct = player.get("headshot_pct")
        if type(pct) in (int, float) and 0 <= pct <= 100:
            nick = _text(player["name"], 20)
            values.append(f"{nick} {pct:.1f}%")
    return f"{scope} 爆头率 · " + " / ".join(values[:10]) if values else ""


_STATS_PATH = re.compile(r"/stats/matches/(?:mapstatsid/)?[1-9][0-9]{0,11}(?:/[a-z0-9_-]+)?/?\Z")


def _detail_source(value):
    if not isinstance(value, str) or len(value) > 400 or not value.isascii():
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if (parts.scheme == "https" and parts.netloc == "www.hltv.org"
            and _STATS_PATH.fullmatch(parts.path) and not parts.query and not parts.fragment
            and not any(ch.isspace() for ch in value)):
        return value
    return None


def prepare_cs_package(report: dict, timezone: str) -> tuple[str, list[bytes], str]:
    """Render the last played map and, for terminal reports, the entire match."""
    if not isinstance(report, dict) or report.get("kind") not in ("map", "series"):
        raise ValueError("Invalid CS report kind")
    is_series = report["kind"] == "series"
    source_url = _source(report.get("source_url"), report.get("match_id"))
    team_ids = _int_pair(report.get("team_ids"), 2**63 - 1)
    if not all(team_ids) or team_ids[0] == team_ids[1]:
        raise ValueError("Invalid CS report teams")
    team_names = report.get("team_names")
    if not isinstance(team_names, (tuple, list)) or len(team_names) != 2:
        raise ValueError("Invalid CS report teams")
    teams = (_text(team_names[0], 64, required=True), _text(team_names[1], 64, required=True))
    series = _int_pair(report.get("series_score"), 9)

    maps = report.get("maps")
    if not isinstance(maps, list) or len(maps) > 9 or (not maps and not is_series):
        raise ValueError("Invalid CS map list")
    played = []
    for row in maps:
        if not isinstance(row, dict):
            raise ValueError("Invalid CS map")
        number = row.get("number")
        if type(number) is not int or not (played[-1][0] if played else 0) < number <= 9:
            raise ValueError("Invalid CS map order")
        score = _int_pair(row.get("score"), 199)
        played.append((number, _text(row.get("name"), 56, required=True), score, row.get("players")))

    event = _text(report.get("event_name"), 130, required=True)
    stage = _text(report.get("stage", ""), 96)
    if stage and stage.casefold() != event.casefold():
        event += f" · {stage}"
    stamp = report.get("start_at")
    if stamp is None:
        started = "未公布"
    else:
        if type(stamp) not in (int, float) or not 0 < stamp < 10**11 or not math.isfinite(stamp):
            raise ValueError("Invalid CS match timestamp")
        started = datetime.fromtimestamp(stamp, tz=ZoneInfo(timezone)).strftime("%m-%d %H:%M")

    headline = f"{teams[0]} {series[0]}-{series[1]} {teams[1]}"
    line = "无已确认的地图比分"
    images = []
    scopes = []
    supplements = []
    artwork = report.get("artwork")
    if played:
        number, name, score, players = played[-1]
        label = MAP_NAMES.get(name.casefold(), name)
        line = f"{label} {teams[0]} {score[0]}-{score[1]} {teams[1]}"
        rows = _players(players, team_ids)
        images.extend((_paint_card(f"Map {number}   /   {name}", teams, score, rows, [], artwork),
                       _paint_detail(teams, rows, artwork)))
        scopes.append({"label": name, "players": players, "duels": maps[-1].get("duels", [])})
        if detail := _detail_source(maps[-1].get("stats_url")):
            supplements.append(f"{name} Detailed stats · {detail}")
        if hs := _hs_line(players, name):
            supplements.append(hs)
    if is_series:
        map_lines = [name for _, name, _, _ in played]
        series_players = report.get("series_players")
        rows = _players(series_players, team_ids)
        images.extend((_paint_card("All maps", teams, series, rows, map_lines, artwork),
                       _paint_detail(teams, rows, artwork)))
        scopes.append({"label": "All maps", "players": series_players, "duels": report.get("series_duels", [])})
        if detail := _detail_source(report.get("series_stats_url")):
            supplements.append(f"All maps Detailed stats · {detail}")
        if hs := _hs_line(series_players, "全场"):
            supplements.append(hs)
    images.append(render_duel_card(teams, team_ids, scopes))
    summary = "\n".join(("赛果速报", headline, line, f"比赛时间：{started}", f"赛事：{event}"))
    for item in supplements:
        if len(summary) + len(item) + 1 <= 1000:
            summary += "\n" + item
    return summary, images, source_url
