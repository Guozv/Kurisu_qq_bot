from io import BytesIO

import pytest
from PIL import Image

from packages.core import cs_duels_presentation as presentation


TEAMS = ("FUT", "Spirit")
TEAM_IDS = (101, 202)
PLAYERS = [
    {"name": "xfl0ud", "team_id": 101, "player_id": 11},
    {"name": "dem0n", "team_id": 101, "player_id": 12},
    {"name": "donk", "team_id": 202, "player_id": 21},
    {"name": "sh1ro", "team_id": 202, "player_id": 22},
]


def duel(player, opponent, kills, deaths):
    return {"player_id": player, "opponent_id": opponent, "kills": kills, "deaths": deaths}


def scope(*duels, label="Dust2"):
    return {"label": label, "players": PLAYERS, "duels": duels}


def test_player_ids_define_orientation_not_source_list_order():
    sides, cells = presentation._table(scope(duel(21, 11, 2, 5), duel(11, 21, 5, 2),
                                              duel(12, 22, 0, 0), duel(22, 99, 8, 1),
                                              duel(11, 12, 1, 0), duel(12, 21, None, 1)), TEAM_IDS)
    assert sides == ([(11, "xfl0ud"), (12, "dem0n")], [(21, "donk"), (22, "sh1ro")])
    assert cells == {(11, 21): (5, 2), (12, 22): (0, 0)}


def test_conflicting_duel_is_unknown_even_after_an_agreeing_duplicate():
    _, cells = presentation._table(scope(duel(11, 21, 1, 2), duel(21, 11, 3, 1),
                                         duel(21, 11, 2, 1)), TEAM_IDS)
    assert cells == {}


def test_team_id_collision_cannot_assign_duels_to_a_player():
    block = scope(duel(11, 21, 5, 2), duel(12, 22, 2, 1))
    block["players"] = PLAYERS + [{"name": "other", "team_id": 202, "player_id": 11}]
    _, cells = presentation._table(block, TEAM_IDS)
    assert cells == {(12, 22): (2, 1)}


def test_render_uses_verified_values_and_dashes_for_unreported_pairs(monkeypatch):
    labels = []
    strokes = []
    original = presentation.ImageDraw.ImageDraw.text
    original_line = presentation.ImageDraw.ImageDraw.line

    def record(self, xy, text, *args, **kwargs):
        labels.append(text)
        return original(self, xy, text, *args, **kwargs)

    def line(self, xy, *args, **kwargs):
        strokes.append(xy)
        return original_line(self, xy, *args, **kwargs)

    monkeypatch.setattr(presentation.ImageDraw.ImageDraw, "text", record)
    monkeypatch.setattr(presentation.ImageDraw.ImageDraw, "line", line)
    result = presentation.render_duel_card(TEAMS, TEAM_IDS, [scope(duel(11, 21, 5, 2)), scope(label="All maps")])
    with Image.open(BytesIO(result)) as image:
        assert image.format == "PNG"
        assert image.width == presentation.DEFAULT_WIDTH
        image.load()
    assert len(result) <= presentation.MAX_IMAGE_BYTES
    assert labels[0] == "Player head-to-head"
    assert labels.index("Dust2") < labels.index("All maps")
    assert "5:2" in labels and "0:0" not in labels
    assert sum(x2 - x1 == 14 and y2 == y1 for x1, y1, x2, y2 in strokes) == 8
    assert "Duel data not available" in labels


def test_old_reports_without_player_ids_can_still_render_a_card():
    block = scope(duel(11, 21, 5, 2))
    block["players"] = [{key: value for key, value in player.items() if key != "player_id"} for player in PLAYERS]
    assert presentation._table(block, TEAM_IDS)[1] == {}
    assert presentation.render_duel_card(TEAMS, TEAM_IDS, [block]).startswith(b"\x89PNG")


def test_empty_duel_source_is_a_clear_placeholder():
    result = presentation.render_duel_card(TEAMS, TEAM_IDS, [{"label": "All maps"}], width=680)
    with Image.open(BytesIO(result)) as image:
        assert image.size == (680, 154)


@pytest.mark.parametrize("parts", [[], ["not a scope"], [{"label": ""}], [scope()] * 3])
def test_invalid_scope_count_or_label_is_rejected(parts):
    with pytest.raises(ValueError, match="scope"):
        presentation.render_duel_card(TEAMS, TEAM_IDS, parts)
