"""Build the QQ text and HLTV-style scorecards from a stored CS2 report."""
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

try:  # Team logos are often SVG; rasterising them is optional.
    import cairosvg
except ImportError:  # pragma: no cover - the monogram badge fallback still renders.
    cairosvg = None

WIDTH = 1240
MAX_IMAGE_BYTES = 1024 * 1024
MAX_PLAYERS = 20
MAX_ASSET_BYTES = 512 * 1024
ASSET_HOSTS = {"img-cdn.hltv.org", "www.hltv.org"}
FLAG_TEMPLATE = "https://www.hltv.org/img/static/flags/30x20/{code}.gif"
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

# HLTV's scoreboard palette.
_BG = "#141a21"
_PANEL = "#232c37"
_HEADER = "#2f3a48"
_ROW_A = "#2a3340"
_ROW_B = "#252e3a"
_LINE = "#3a4553"
_TEXT = "#e8eef5"
_MUTED = "#a8b4c3"
_WHITE = "#ffffff"
_GREEN = "#4cd07d"
_RED = "#ff6b6b"

_MAP_COLUMNS = (
    ("Op. K-D", 96), ("MKs", 70), ("KAST", 84), ("1vsX", 70), ("K (hs)", 108),
    ("A (f)", 86), ("D (t)", 94), ("ADR", 78), ("Swing", 94), ("Rating 3.0", 96),
)
_SERIES_COLUMNS = (
    ("K-D", 84), ("Op. K-D", 88), ("MKs", 62), ("KAST", 76), ("1vsX", 62), ("K (hs)", 96),
    ("A (f)", 76), ("D (t)", 86), ("ADR", 68), ("Swing", 84), ("Rating 3.0", 88),
)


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


def _logos(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or len(value) > 2:
        raise ValueError("Invalid CS team logo list")
    output = []
    for url in value:
        if not isinstance(url, str) or not 1 <= len(url) <= 500 or not url.isascii():
            raise ValueError("Invalid CS team logo")
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname not in ASSET_HOSTS:
            raise ValueError("Invalid CS team logo")
        output.append(url)
    return tuple(output)


def _reported_number(value: object, maximum: int, *, whole=False, minimum: int = 0) -> int | float | None:
    if value is None:
        return None
    if (type(value) not in ((int,) if whole else (int, float)) or not minimum <= value <= maximum
            or not math.isfinite(value)):
        raise ValueError("Invalid CS player statistic")
    return value


def _flag(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) != 2 or not value.isascii() or not value.isalpha():
        raise ValueError("Invalid CS player flag")
    return value.upper()


# --- cell formatting ---------------------------------------------------------
def _count(value) -> tuple[str, str]:
    number = _reported_number(value, 10_000, whole=True)
    return ("-" if number is None else str(number), _TEXT)


def _decimal(value, digits=1, suffix="") -> tuple[str, str]:
    number = _reported_number(value, 1000)
    return ("-" if number is None else f"{number:.{digits}f}{suffix}", _TEXT)


def _pair(whole, extra) -> tuple[str, str]:
    first = _reported_number(whole, 10_000, whole=True)
    second = _reported_number(extra, 10_000, whole=True)
    if first is None and second is None:
        return ("-", _TEXT)
    return (f"{'-' if first is None else first} ({'-' if second is None else second})", _TEXT)


def _opening(kills, deaths) -> tuple[str, str]:
    first = _reported_number(kills, 10_000, whole=True)
    second = _reported_number(deaths, 10_000, whole=True)
    if first is None and second is None:
        return ("-", _TEXT)
    return (f"{'-' if first is None else first} : {'-' if second is None else second}", _TEXT)


def _swing(value) -> tuple[str, str]:
    number = _reported_number(value, 1000, minimum=-1000)
    if number is None:
        return ("-", _TEXT)
    return (f"{number:+.1f}%", _GREEN if number > 0 else _RED if number < 0 else _TEXT)


def _rating(value) -> tuple[str, str]:
    number = _reported_number(value, 10)
    if number is None:
        return ("-", _TEXT)
    return (f"{number:.2f}", _GREEN if number >= 1.0 else _RED)


def _kd(item) -> tuple[str, str]:
    kills = _reported_number(item.get("kills"), 10_000, whole=True)
    deaths = _reported_number(item.get("deaths"), 10_000, whole=True)
    return (f"{'-' if kills is None else kills} / {'-' if deaths is None else deaths}", _TEXT)


def _map_cells(item) -> list[tuple[str, str]]:
    return [
        _opening(item.get("opening_kills"), item.get("opening_deaths")),
        _count(item.get("multikills")),
        _decimal(item.get("kast"), 1, "%"),
        _count(item.get("clutches")),
        _pair(item.get("kills"), item.get("headshots")),
        _pair(item.get("assists"), item.get("flash_assists")),
        _pair(item.get("deaths"), item.get("traded_deaths")),
        _decimal(item.get("adr"), 1),
        _swing(item.get("swing")),
        _rating(item.get("rating")),
    ]


def _series_cells(item) -> list[tuple[str, str]]:
    return [
        _kd(item),
        _opening(item.get("opening_kills"), item.get("opening_deaths")),
        _count(item.get("multikills")),
        _decimal(item.get("kast"), 1, "%"),
        _count(item.get("clutches")),
        _pair(item.get("kills"), item.get("headshots")),
        _pair(item.get("assists"), item.get("flash_assists")),
        _pair(item.get("deaths"), item.get("traded_deaths")),
        _decimal(item.get("adr"), 1),
        _swing(item.get("swing")),
        _rating(item.get("rating")),
    ]


def _rows(value: object, teams: tuple[int, int], style: str) -> tuple[list[dict], list[dict]]:
    if not isinstance(value, list) or len(value) > MAX_PLAYERS:
        raise ValueError("Invalid CS player list")
    rows: tuple[list[dict], list[dict]] = ([], [])
    for item in value:
        if not isinstance(item, dict) or type(item.get("team_id")) is not int or item["team_id"] not in teams:
            raise ValueError("Invalid CS player team")
        nick = _text(item.get("name"), 48, required=True)
        full = _text(item.get("full_name") or "", 80)
        rows[teams.index(item["team_id"])].append({
            "label": (full or nick) if style == "series" else nick,
            "flag": _flag(item.get("flag")),
            "cells": _map_cells(item) if style == "map" else _series_cells(item),
        })
    return rows


# --- assets ------------------------------------------------------------------
@lru_cache(maxsize=8)
def _font(size: int):
    # Pillow ships this scalable font, so no OS font assets are required.
    return ImageFont.load_default(size=size)


def _fit(value: str, font, pixels: int) -> str:
    if font.getlength(value) <= pixels:
        return value
    while value and font.getlength(value + "...") > pixels:
        value = value[:-1]
    return value + "..."


_ASSETS: dict[tuple[str, int], Image.Image | None] = {}


def _safe_asset(url: str) -> bool:
    if not isinstance(url, str) or not 1 <= len(url) <= 500 or not url.isascii():
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and parts.hostname in ASSET_HOSTS


def _download_asset(url: str, height: int) -> Image.Image | None:
    try:
        from curl_cffi import requests as browser_requests

        response = browser_requests.Session(impersonate="safari17_0", timeout=6).get(
            url, allow_redirects=False)
    except Exception:
        return None
    if response.status_code != 200 or not response.content or len(response.content) > MAX_ASSET_BYTES:
        return None
    content = response.content
    if "svg" in response.headers.get("content-type", "").casefold() or b"<svg" in content[:300]:
        if cairosvg is None:
            return None
        try:
            content = cairosvg.svg2png(bytestring=content, output_height=max(height, 16) * 3)
        except Exception:
            return None
    try:
        return Image.open(io.BytesIO(content)).convert("RGBA")
    except Exception:
        return None


def _asset(url: str | None, height: int) -> Image.Image | None:
    if not url or not _safe_asset(url):
        return None
    key = (url, height)
    if key in _ASSETS:
        return _ASSETS[key]
    image = _download_asset(url, height)
    if image is not None:
        width = max(1, round(image.width * height / image.height))
        image = image.resize((width, height), Image.LANCZOS)
    _ASSETS[key] = image
    return image


def _badge(draw: ImageDraw.ImageDraw, x: int, y: int, size: int, label: str):
    draw.rounded_rectangle((x, y, x + size, y + size), radius=6, fill="#3b4a5d")
    if label:
        draw.text((x + size / 2, y + size / 2), label[:2].upper(), font=_font(13),
                  fill=_WHITE, anchor="mm")


# --- card --------------------------------------------------------------------
def _paint_card(heading: str, matchup: tuple[str, str], scores: tuple[int, int],
                rows: tuple[list[dict], list[dict]], map_lines: list[str], *,
                logos: tuple[str, ...] = (), style: str = "map") -> bytes:
    columns = _MAP_COLUMNS if style == "map" else _SERIES_COLUMNS
    player_width = 290 if style == "map" else 300
    left = 36 + player_width
    top = 176 + len(map_lines) * 30
    team_rows = [len(entries) for entries in rows]
    team_height = 46 + 34 + max(1, max(team_rows)) * 36 + 16
    height = top + team_height * 2 + 52

    image = Image.new("RGB", (WIDTH, height), _BG)
    draw = ImageDraw.Draw(image)

    draw.text((36, 22), "COUNTER-STRIKE 2   /   HLTV", font=_font(15), fill=_MUTED)
    draw.text((36, 44), _fit(heading, _font(30), WIDTH - 72), font=_font(30), fill=_WHITE)

    draw.rounded_rectangle((36, 92, WIDTH - 36, 160), radius=12, fill=_PANEL)
    draw.text((58, 112), _fit(matchup[0], _font(24), 380), font=_font(24), fill=_WHITE)
    draw.text((WIDTH - 58, 112), _fit(matchup[1], _font(24), 380), font=_font(24),
              fill=_WHITE, anchor="rt")
    draw.text((WIDTH // 2, 100), f"{scores[0]} - {scores[1]}", font=_font(40), fill=_WHITE, anchor="mt")

    for index, line in enumerate(map_lines):
        draw.text((38, 172 + index * 30), _fit(line, _font(17), WIDTH - 76), font=_font(17), fill=_MUTED)

    y = top
    for side, entries in enumerate(rows):
        draw.rounded_rectangle((36, y, WIDTH - 36, y + team_height), radius=10, fill=_PANEL)
        draw.rounded_rectangle((36, y, WIDTH - 36, y + 46), radius=10, fill=_HEADER)
        draw.rectangle((36, y + 30, WIDTH - 36, y + 46), fill=_HEADER)

        logo = _asset(logos[side], 26) if side < len(logos) else None
        name_x = 56
        if logo is not None:
            image.paste(logo, (52, y + 10), logo)
            name_x = 88
        else:
            _badge(draw, 52, y + 10, 26, matchup[side])
            name_x = 88
        draw.text((name_x, y + 12), _fit(matchup[side], _font(21), WIDTH - name_x - 60),
                  font=_font(21), fill=_WHITE)

        label_y = y + 46 + 18
        for label, offset, width in _columns(columns, left):
            draw.text((offset + width / 2, label_y), label, font=_font(12), fill=_MUTED, anchor="mm")

        row_y = y + 80
        if not entries:
            draw.rectangle((36, row_y, WIDTH - 36, row_y + 36), fill=_ROW_A)
            draw.text((56, row_y + 9), "Player statistics not available", font=_font(16), fill=_MUTED)
            row_y += 36
        for index, row in enumerate(entries):
            draw.rectangle((36, row_y, WIDTH - 36, row_y + 36),
                           fill=_ROW_A if index % 2 == 0 else _ROW_B)
            draw.line((36, row_y, WIDTH - 36, row_y), fill=_LINE)
            flag = _asset(FLAG_TEMPLATE.format(code=row["flag"]), 14) if row["flag"] else None
            name_x = 56
            if flag is not None:
                image.paste(flag, (56, row_y + 11), flag)
                name_x = 82
            draw.text((name_x, row_y + 9), _fit(row["label"], _font(16), left - name_x - 24),
                      font=_font(16), fill=_TEXT)
            for (_, offset, width), (text, color) in zip(_columns(columns, left), row["cells"],
                                                         strict=True):
                draw.text((offset + width / 2, row_y + 11), text, font=_font(15),
                          fill=color, anchor="mt")
            row_y += 36
        y += team_height

    draw.text((36, height - 34), "- = Not reported by HLTV", font=_font(14), fill=_MUTED)

    output = io.BytesIO()
    image.save(output, "PNG", optimize=True)
    payload = output.getvalue()
    if not 0 < len(payload) <= MAX_IMAGE_BYTES:
        raise ValueError("CS scorecard exceeds upload limit")
    return payload


def _columns(columns, left):
    offset = left
    for label, width in columns:
        yield label, offset, width
        offset += width


_VETO_ACTION = re.compile(r"([0-9]{1,2})\.\s+(.+?)\s+(removed|picked)\s+(.+?)\Z")
_VETO_LEFT = re.compile(r"([0-9]{1,2})\.\s+(.+?)\s+was left over\Z")
_VETO_VERBS = {"removed": "禁用", "picked": "选择"}


def prepare_veto_text(match) -> str:
    """Render the published veto steps as a short group message."""
    teams = tuple(getattr(match, "teams", ()) or ())
    headline = (f"BP 结果 · {teams[0]} vs {teams[1]}" if len(teams) == 2
                else f"BP 结果 · 比赛 {match.match_id}")
    lines = [headline]
    context = " · ".join(piece for piece in (getattr(match, "event", ""),
                                             _text(getattr(match, "stage", ""), 90)) if piece)
    if context:
        lines.append(context)
    for raw in tuple(getattr(match, "veto", ()))[:12]:
        text = _text(raw, 120)
        if not text:
            continue
        action = _VETO_ACTION.fullmatch(text)
        if action is not None:
            lines.append(f"{action[1]}. {action[2]} {_VETO_VERBS[action[3]]} {action[4]}")
            continue
        leftover = _VETO_LEFT.fullmatch(text)
        if leftover is not None:
            lines.append(f"{leftover[1]}. {leftover[2]} 为剩余地图")
            continue
        lines.append(text)
    return "\n".join(lines)


def _player_notes(scope, players, teams, team_ids, *, series=False):
    """One line per player, without treating absent data as zero."""
    if not players:
        return ""
    columns = "K/D/A · 爆头率 · Swing · Rating 3.0"
    lines = [f"{scope}战绩", columns]
    for team_id, team in zip(team_ids, teams, strict=True):
        squad = [player for player in players if player["team_id"] == team_id]
        if not squad:
            continue
        lines.append(team)
        for item in squad:
            nick = _text(item["name"], 48, required=True)
            kills = item.get("kills")
            deaths = item.get("deaths")
            verified = not series or item.get("series_stats_verified") is True
            assists = item.get("assists") if verified else None
            headshots = item.get("headshots") if verified else None
            hs_pct = item.get("headshot_pct") if verified else None
            if (type(hs_pct) not in (int, float) or not 0 <= hs_pct <= 100):
                hs_pct = (headshots / kills * 100 if type(kills) is int and type(headshots) is int
                          and kills > 0 and 0 <= headshots <= kills else None)
            swing = item.get("swing") if verified else None
            rating = item.get("rating")
            kda = "/".join(_count(value)[0] for value in (kills, deaths, assists))
            hs = "-" if hs_pct is None else f"{hs_pct:.1f}%"
            swing_text = f"{swing:+.2f}%" if type(swing) in (int, float) and -100 <= swing <= 100 else "-"
            lines.append(f"{nick}  {kda} · {hs} · {swing_text} · {_rating(rating)[0]}")
    return "\n".join(lines)


def prepare_cs_package(report: dict, timezone: str, *, render_cards=True) -> tuple[str, list[bytes], str, list[str]]:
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
    logos = _logos(report.get("team_logos"))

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
    if is_series:
        headline = f"全场 · {headline}"
    line = "无已确认的地图比分"
    images = []
    notes = []
    if played:
        number, name, score, players = played[-1]
        label = MAP_NAMES.get(name.casefold(), name)
        line = f"{label} {teams[0]} {score[0]}-{score[1]} {teams[1]}"
        if is_series:
            line = f"图 {number} · {line}"
        if render_cards:
            images.append(_paint_card(f"Map {number}   /   {name}", teams, score,
                                      _rows(players, team_ids, "map"), [], logos=logos, style="map"))
            if note := _player_notes(f"图 {number} · {label} ", players, teams, team_ids):
                notes.append(note)
    if is_series and render_cards:
        map_lines = [f"Map {number}   {name}   {score[0]} - {score[1]}" for number, name, score, _ in played]
        players = report.get("series_players")
        images.append(_paint_card("Match complete", teams, series,
                                  _rows(players, team_ids, "series"), map_lines, logos=logos, style="series"))
        if note := _player_notes("全场", players, teams, team_ids, series=True):
            notes.append(note)
    return "\n".join(("赛果速报", headline, line, f"比赛时间：{started}", f"赛事：{event}")), images, source_url, notes
