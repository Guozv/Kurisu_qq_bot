from datetime import UTC, datetime
from io import BytesIO

import pytest
from PIL import Image

from packages.core import cs_presentation


@pytest.fixture
def report():
    return {
        "kind": "map",
        "match_id": 2397618,
        "source_url": "https://www.hltv.org/matches/2397618/alliance-vs-magic-fissure-playground-3",
        "team_ids": [1001, 1002],
        "team_names": ["Alliance", "magic"],
        "series_score": [1, 0],
        "start_at": datetime(2026, 9, 10, 14, 10, tzinfo=UTC).timestamp(),
        "event_name": "FISSURE Playground 3",
        "stage": "Group B lower bracket final",
        "maps": [{
            "number": 1, "name": "Ancient", "score": [16, 13],
            "players": [{"team_id": 1001, "name": "player_a", "kills": 21, "deaths": 15,
                         "adr": 94.6, "kast": 77.2, "rating": None}],
        }],
        "series_players": [],
    }


def test_map_report_uses_verified_scores_and_formats_the_local_start_time(report):
    description, images, source, notes = cs_presentation.prepare_cs_package(report, "Asia/Hong_Kong")
    assert description.splitlines() == [
        "赛果速报", "Alliance 1-0 magic", "远古遗迹 Alliance 16-13 magic", "比赛时间：09-10 22:10",
        "赛事：FISSURE Playground 3 · Group B lower bracket final",
    ]
    assert source == report["source_url"] and len(images) == 1
    assert notes and "K/D/A" in notes[0] and "player_a" in notes[0]
    with Image.open(BytesIO(images[0])) as image:
        assert image.format == "PNG"
        assert image.width == cs_presentation.WIDTH and image.height < 1200
        assert 0 < len(images[0]) <= cs_presentation.MAX_IMAGE_BYTES
        image.load()


def test_last_map_and_series_images_use_final_order_and_real_aggregate_stats(report, monkeypatch):
    report["kind"] = "series"
    report["series_score"] = [2, 0]
    report["maps"].append({"number": 2, "name": "Inferno", "score": [13, 7], "players": []})
    report["series_players"] = [{"team_id": 1001, "name": "player_a", "kills": 42, "deaths": None,
                                 "adr": None, "kast": None, "rating": 1.37}]
    observed = []

    def record(heading, team_names, score, rows, maps, **kwargs):
        observed.append((heading, team_names, score, rows, maps, kwargs))
        return heading.encode()

    monkeypatch.setattr(cs_presentation, "_paint_card", record)
    summary, images, _, _ = cs_presentation.prepare_cs_package(report, "Asia/Hong_Kong")
    assert summary.splitlines()[1:3] == ["全场 · Alliance 2-0 magic", "图 2 · 炼狱小镇 Alliance 13-7 magic"]
    assert images == [b"Map 2   /   Inferno", b"Match complete"]
    assert observed[0][0] == "Map 2   /   Inferno" and observed[0][5]["style"] == "map"
    assert observed[1][0] == "Match complete" and observed[1][5]["style"] == "series"
    assert observed[1][2] == (2, 0)
    assert observed[1][4] == ["Map 1   Ancient   16 - 13", "Map 2   Inferno   13 - 7"]
    series_row = observed[1][3][0][0]
    assert series_row["label"] == "player_a" and series_row["cells"][0][0] == "42 / -"
    assert series_row["cells"][-1][0] == "1.37"


def test_scorecard_marks_missing_stats_and_does_not_invent_a_rating(report, monkeypatch):
    labels = []
    original = cs_presentation.ImageDraw.ImageDraw.text

    def record(self, xy, text, *args, **kwargs):
        labels.append(text)
        return original(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(cs_presentation.ImageDraw.ImageDraw, "text", record)
    cs_presentation.prepare_cs_package(report, "Asia/Hong_Kong")
    assert "21 (-)" in labels and "94.6" in labels and "77.2%" in labels
    assert "Player statistics not available" in labels and "- = Not reported by HLTV" in labels
    assert "1.00" not in labels


def test_scorecard_renders_rating_30_detail(report, monkeypatch):
    report["maps"][0]["players"] = [{
        "team_id": 1001, "name": "player_a", "kills": 21, "deaths": 15, "adr": 94.6, "kast": 77.2,
        "rating": 1.24, "opening_kills": 4, "opening_deaths": 2, "multikills": 5, "clutches": 1,
        "headshots": 12, "assists": 4, "flash_assists": 1, "traded_deaths": 3, "swing": 7.7,
    }]
    labels = []
    original = cs_presentation.ImageDraw.ImageDraw.text

    def record(self, xy, text, *args, **kwargs):
        labels.append(text)
        return original(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(cs_presentation.ImageDraw.ImageDraw, "text", record)
    cs_presentation.prepare_cs_package(report, "Asia/Hong_Kong")
    for expected in ("Op. K-D", "1vsX", "4 : 2", "21 (12)", "4 (1)", "15 (3)", "+7.7%", "1.24"):
        assert expected in labels


def test_scorecard_columns_fit_the_canvas():
    for columns, player_width in ((cs_presentation._MAP_COLUMNS, 290),
                                  (cs_presentation._SERIES_COLUMNS, 300)):
        assert 36 + player_width + sum(width for _, width in columns) <= cs_presentation.WIDTH - 20


def test_administrative_series_with_no_confirmed_maps_still_has_a_single_image(report):
    report.update(kind="series", maps=[], start_at=None, stage="", event_name="中文赛事")
    summary, images, _, _ = cs_presentation.prepare_cs_package(report, "Asia/Hong_Kong")
    assert summary.splitlines()[2:] == ["无已确认的地图比分", "比赛时间：未公布", "赛事：中文赛事"]
    assert len(images) == 1


@pytest.mark.parametrize("source", [
    "http://www.hltv.org/matches/2397618/slug",
    "https://api.hltv.org/matches/2397618/slug",
    "https://www.hltv.org/matches/111/slug",
    "https://www.hltv.org/matches/2397618/slug?token=private",
    "https://www.hltv.org/matches/2397618/slug#another",
])
def test_invalid_or_mismatched_link_is_never_exposed_as_the_source(report, source):
    report["source_url"] = source
    with pytest.raises(ValueError, match="HLTV report source"):
        cs_presentation.prepare_cs_package(report, "Asia/Hong_Kong")
