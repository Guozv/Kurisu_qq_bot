"""Build the first QQ node and native-resolution CS2 scorecards from a stored report."""
from __future__ import annotations

import io
import math
import re
import unicodedata
from datetime import datetime
from functools import lru_cache
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFont


WIDTH = 1080
MAX_IMAGE_BYTES = 1024 * 1024
MAX_PLAYERS = 20
MAP_NAMES = {
    "mirage": "荒漠迷城",
    "inferno": "炼狱小镇",
    "nuke": "核子危机",
    "ancient": "远古遗迹",
    "overpass": "死亡游乐园",
    "anubis": "阿努比斯",
    "cache": "死城之谜",
    "dust2": "炙热沙城 II",
    "dust 2": "炙热沙城 II",
    "train": "列车停放站",
    "vertigo": "殒命大厦",
}
_MATCH_PATH = re.compile(r"/matches/([1-9][0-9]{0,11})(?:/[a-z0-9_-]+)?/?\Z")

_BACKGROUND = "#111820"
_PANEL = "#1c2732"
_ROW = "#18222d"
_LINE = "#344251"
_TEXT = "#eef3fa"
_MUTED = "#abb9c8"
_TEAM_COLORS = ("#6be6c9", "#ffbc71")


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


def _reported_number(value: object, maximum: int, *, whole=False, minimum: int = 0) -> int | float | None:
    if value is None:
        return None
    if (type(value) not in ((int,) if whole else (int, float)) or not minimum <= value <= maximum
            or not math.isfinite(value)):
        raise ValueError("Invalid CS player statistic")
    return value


def _players(value: object, teams: tuple[int, int]) -> tuple[list[tuple[str, ...]], list[tuple[str, ...]]]:
    if not isinstance(value, list) or len(value) > MAX_PLAYERS:
        raise ValueError("Invalid CS player list")

    def display(number, style: str, suffix: str = "") -> str:
        return "-" if number is None else format(number, style) + suffix

    def detail(whole, extra) -> str:
        if whole is None and extra is None:
            return "-"
        return f"{-'-' if whole is None else whole} ({'-' if extra is None else extra})"

    def opening(kills, deaths) -> str:
        if kills is None and deaths is None:
            return "-"
        return f"{-'-' if kills is None else kills} : {-'-' if deaths is None else deaths}"

    def swing(value) -> str:
        return "-" if value is None else f"{value:+.1f}%"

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
        headshots = _reported_number(item.get("headshots"), 10_000, whole=True)
        assists = _reported_number(item.get("assists"), 10_000, whole=True)
        flash = _reported_number(item.get("flash_assists"), 10_000, whole=True)
        traded = _reported_number(item.get("traded_deaths"), 10_000, whole=True)
        opening_kills = _reported_number(item.get("opening_kills"), 10_000, whole=True)
        opening_deaths = _reported_number(item.get("opening_deaths"), 10_000, whole=True)
        multikills = _reported_number(item.get("multikills"), 10_000, whole=True)
        clutches = _reported_number(item.get("clutches"), 10_000, whole=True)
        swing_value = _reported_number(item.get("swing"), 1000, minimum=-1000)
        rows[teams.index(item["team_id"])].append((
            name, f"{display(kills, 'd')} / {display(deaths, 'd')}",
            opening(opening_kills, opening_deaths), display(multikills, "d"), display(clutches, "d"),
            detail(kills, headshots), detail(assists, flash), detail(deaths, traded),
            display(adr, ".1f"), display(kast, ".1f", "%"), swing(swing_value), display(rating, ".2f"),
        ))
    return rows


@lru_cache(maxsize=8)
def _font(size: int):
    # Pillow ships this scalable font, so no OS font assets are required.
    return ImageFont.load_default(size=size)


def _fit(value: str, font, pixels: int) -> str:
    """Keep labels inside fixed columns even when the source has a long team name."""
    if font.getlength(value) <= pixels:
        return value
    while value and font.getlength(value + "...") > pixels:
        value = value[:-1]
    return value + "..."


def _paint_card(
    heading: str,
    matchup: tuple[str, str],
    scores: tuple[int, int],
    rows: tuple[list[tuple[str, ...]], list[tuple[str, ...]]],
    map_lines: list[str],
) -> bytes:
    top = 184 + len(map_lines) * 28
    height = top + 88 + sum(max(1, len(side)) * 34 + 78 for side in rows)
    image = Image.new("RGB", (WIDTH, height), _BACKGROUND)
    draw = ImageDraw.Draw(image)
    draw.text((34, 21), "COUNTER-STRIKE 2   /   HLTV", font=_font(16), fill=_MUTED)
    draw.text((34, 46), _fit(heading, _font(30), WIDTH - 68), font=_font(30), fill=_TEXT)
    draw.rounded_rectangle((32, 90, WIDTH - 32, 164), radius=12, fill=_PANEL)
    draw.text((53, 113), _fit(matchup[0], _font(23), 284), font=_font(23), fill=_TEAM_COLORS[0], anchor="lt")
    draw.text((WIDTH - 53, 113), _fit(matchup[1], _font(23), 284), font=_font(23),
              fill=_TEAM_COLORS[1], anchor="rt")
    draw.text((WIDTH // 2, 104), f"{scores[0]} - {scores[1]}", font=_font(39), fill=_TEXT, anchor="mt")

    for index, line in enumerate(map_lines):
        draw.text((38, 174 + index * 28), _fit(line, _font(18), WIDTH - 76), font=_font(18), fill=_MUTED)

    columns = (34, 210, 290, 380, 436, 492, 580, 646, 722, 788, 858, 954)
    widths = (168, 74, 84, 50, 50, 80, 58, 68, 60, 64, 90, 88)
    labels = ("Player", "K / D", "Op. K-D", "MKs", "1vsX", "K (hs)", "A (f)", "D (t)",
              "ADR", "KAST", "Swing", "Rating 3.0")
    y = top
    for side, entries in enumerate(rows):
        draw.rounded_rectangle((32, y, WIDTH - 32, y + 65), radius=8, fill=_PANEL)
        draw.text((52, y + 6), _fit(matchup[side], _font(22), WIDTH - 108), font=_font(22),
                  fill=_TEAM_COLORS[side])
        for x, label in zip(columns, labels, strict=True):
            draw.text((x, y + 39), label, font=_font(14), fill=_MUTED)
        y += 65
        if not entries:
            draw.rectangle((32, y, WIDTH - 32, y + 33), fill=_ROW)
            draw.text((52, y + 7), "Player statistics not available", font=_font(15), fill=_MUTED)
            y += 34
        for row_index, entry in enumerate(entries):
            draw.rectangle((32, y, WIDTH - 32, y + 33), fill=_ROW if row_index % 2 == 0 else _PANEL)
            for x, content, width in zip(columns, entry, widths, strict=True):
                draw.text((x, y + 7), _fit(content, _font(15), width), font=_font(15), fill=_TEXT)
            y += 34
        y += 13

    draw.line((35, y + 6, WIDTH - 35, y + 6), fill=_LINE)
    draw.text((35, y + 20), "- = Not reported by HLTV", font=_font(16), fill=_MUTED)
    output = io.BytesIO()
    image.save(output, "PNG", optimize=True)
    payload = output.getvalue()
    if not 0 < len(payload) <= MAX_IMAGE_BYTES:
        raise ValueError("CS scorecard exceeds upload limit")
    return payload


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
    if played:
        number, name, score, players = played[-1]
        label = MAP_NAMES.get(name.casefold(), name)
        line = f"{label} {teams[0]} {score[0]}-{score[1]} {teams[1]}"
        images.append(_paint_card(f"Map {number}   /   {name}", teams, score, _players(players, team_ids), []))
    if is_series:
        map_lines = [f"Map {number}   {name}   {score[0]} - {score[1]}" for number, name, score, _ in played]
        images.append(_paint_card("Match complete", teams, series, _players(report.get("series_players"), team_ids),
                                 map_lines))
    return "\n".join(("赛果速报", headline, line, f"比赛时间：{started}", f"赛事：{event}")), images, source_url
