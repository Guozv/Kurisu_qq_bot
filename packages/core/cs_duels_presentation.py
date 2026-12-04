"""Render one head-to-head picture from explicitly attributed HLTV duel records."""

from __future__ import annotations

import io
import unicodedata
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

MAX_IMAGE_BYTES = 1024 * 1024
MAX_TEAM_PLAYERS = 10
MAX_PAIR_RECORDS = 2 * MAX_TEAM_PLAYERS**2
DEFAULT_WIDTH = 900

_PAGE = "#1b2635"
_HEADER = "#2d3c50"
_STRIPES = ("#253244", "#29384b")
_GRID = "#35465b"
_TEXT = "#e4e9f0"
_MUTED = "#a6b4c5"
_POSITIVE = "#a6d88d"
_NEGATIVE = "#eea5a5"


def _label(value, limit):
    if not isinstance(value, str):
        return ""
    clean = "".join(ch for ch in value[:limit * 4] if not unicodedata.category(ch).startswith("C") or ch.isspace())
    return " ".join(clean.split())[:limit]


def _id(value):
    return value if type(value) is int and 0 < value < 2**63 else None


def _count(value):
    return value if type(value) is int and 0 <= value <= 10_000 else None


def _table(block, team_ids):
    """Orient every pair by team and leave ambiguous or unreported pairs blank."""
    sides = ([], [])
    player_side = {}
    collisions = set()
    players = block.get("players")
    if not isinstance(players, (list, tuple)):
        players = ()
    seen = (set(), set())
    for record in players[:4 * MAX_TEAM_PLAYERS]:
        if not isinstance(record, dict) or _id(record.get("team_id")) not in team_ids:
            continue
        side = team_ids.index(record["team_id"])
        name = _label(record.get("name"), 48)
        player_id = _id(record.get("player_id"))
        if not name:
            continue
        if player_id is not None:
            previous = player_side.setdefault(player_id, side)
            if previous != side:
                collisions.add(player_id)
        key = ("id", player_id) if player_id is not None else ("name", name.casefold())
        if key not in seen[side] and len(sides[side]) < MAX_TEAM_PLAYERS:
            seen[side].add(key)
            sides[side].append((player_id, name))

    axis_ids = ({player_id for player_id, _ in side if player_id is not None} for side in sides)
    left, right = axis_ids
    values = {}
    conflicts = set()
    duels = block.get("duels")
    if not isinstance(duels, (list, tuple)):
        duels = ()
    for record in duels[:MAX_PAIR_RECORDS]:
        if not isinstance(record, dict):
            continue
        a, b = _id(record.get("player_id")), _id(record.get("opponent_id"))
        kills, deaths = _count(record.get("kills")), _count(record.get("deaths"))
        if a in collisions or b in collisions or kills is None or deaths is None:
            continue
        if a in right and b in left:
            a, b, kills, deaths = b, a, deaths, kills
        elif not (a in left and b in right):
            continue
        if values.setdefault((a, b), (kills, deaths)) != (kills, deaths):
            conflicts.add((a, b))
    for pair in conflicts:
        del values[pair]
    return sides, values


@lru_cache(maxsize=8)
def _font(size):
    return ImageFont.load_default(size=size)


def _fit(value, size, pixels):
    font = _font(size)
    if font.getlength(value) <= pixels:
        return value
    while value and font.getlength(value + "...") > pixels:
        value = value[:-1]
    return value + "..."


def _section_height(sides):
    return 92 + 29 * len(sides[0]) if all(sides) else 76


def _draw_section(draw, y, width, teams, scope_label, sides, cells):
    left, right = sides
    x, end = 16, width - 16
    area = end - x
    draw.rectangle((x, y, end - 1, y + 27), fill=_HEADER)
    draw.text((x + 10, y + 6), _fit(scope_label, 15, area - 20), font=_font(15), fill=_TEXT)
    y += 28
    if not all(sides):
        draw.rectangle((x, y, end - 1, y + 41), fill=_STRIPES[0])
        draw.text((x + 10, y + 12), "Duel data not available", font=_font(15), fill=_MUTED)
        return

    label_width = min(150, area // 4)
    columns = [x + label_width + i * (area - label_width) // len(right) for i in range(len(right) + 1)]
    draw.rectangle((x, y, end - 1, y + 25), fill=_HEADER)
    draw.text((x + 8, y + 5), _fit(teams[0], 13, label_width - 16), font=_font(13), fill=_TEXT)
    draw.text(((columns[0] + end) // 2, y + 5), _fit(teams[1], 13, end - columns[0] - 16),
              font=_font(13), fill=_TEXT, anchor="mt")
    y += 26
    draw.rectangle((x, y, end - 1, y + 26), fill=_STRIPES[1])
    for i, (_, name) in enumerate(right):
        draw.text(((columns[i] + columns[i + 1]) // 2, y + 6),
                  _fit(name, 13, columns[i + 1] - columns[i] - 8), font=_font(13), fill=_TEXT, anchor="mt")
    y += 27
    for rank, (player_id, name) in enumerate(left):
        draw.rectangle((x, y, end - 1, y + 28), fill=_STRIPES[rank % 2])
        draw.text((x + 8, y + 6), _fit(name, 14, label_width - 16), font=_font(14), fill=_TEXT)
        for i, (opponent_id, _) in enumerate(right):
            value = cells.get((player_id, opponent_id))
            center = (columns[i] + columns[i + 1]) // 2
            draw.line((columns[i], y, columns[i], y + 28), fill=_GRID)
            if value is None:
                # Pillow's bundled font has no em dash. Paint one instead of a missing-glyph box.
                draw.line((center - 7, y + 13, center + 7, y + 13), fill=_MUTED)
                continue
            kills, deaths = value
            color = _POSITIVE if kills > deaths else _NEGATIVE if kills < deaths else _TEXT
            draw.text((center, y + 6), _fit(f"{kills}:{deaths}", 14, columns[i + 1] - columns[i] - 6),
                      font=_font(14), fill=color, anchor="mt")
        y += 29
    if not cells:
        draw.text((x + 8, y + 2), "Duel data not available", font=_font(12), fill=_MUTED)


def render_duel_card(teams, team_ids, scopes, *, width=DEFAULT_WIDTH):
    """Build one PNG for the map, or two scopes (deciding map and All maps) in one PNG."""
    if (not isinstance(teams, (list, tuple)) or len(teams) != 2 or not all(_label(n, 64) for n in teams)
            or not isinstance(team_ids, (list, tuple)) or len(team_ids) != 2 or not all(map(_id, team_ids))
            or team_ids[0] == team_ids[1] or type(width) is not int or not 600 <= width <= 1100):
        raise ValueError("Invalid HLTV duel teams or dimensions")
    if not isinstance(scopes, (list, tuple)) or not 1 <= len(scopes) <= 2:
        raise ValueError("Invalid HLTV duel scopes")
    parts = []
    for block in scopes:
        if not isinstance(block, dict) or not (label := _label(block.get("label"), 70)):
            raise ValueError("Invalid HLTV duel scope")
        parts.append((label, *_table(block, tuple(team_ids))))

    def section_height(sides, cells):
        return _section_height(sides) + (13 if all(sides) and not cells else 0)

    teams = tuple(_label(n, 64) for n in teams)
    height = 78 + sum(section_height(sides, cells) for _, sides, cells in parts)
    image = Image.new("RGB", (width, height), _PAGE)
    draw = ImageDraw.Draw(image)
    draw.text((16, 12), "Player head-to-head", font=_font(21), fill=_TEXT)
    y = 44
    for label, sides, cells in parts:
        _draw_section(draw, y, width, teams, label, sides, cells)
        y += section_height(sides, cells)
    draw.text((16, y + 8), "Kills : Deaths", font=_font(13), fill=_MUTED)
    draw.line((106, y + 16, 120, y + 16), fill=_MUTED)
    draw.text((125, y + 8), "= Not reported by HLTV", font=_font(13), fill=_MUTED)

    output = io.BytesIO()
    image.save(output, "PNG", optimize=True)
    payload = output.getvalue()
    if not 0 < len(payload) <= MAX_IMAGE_BYTES:
        raise ValueError("HLTV duel card exceeds upload limit")
    return payload
