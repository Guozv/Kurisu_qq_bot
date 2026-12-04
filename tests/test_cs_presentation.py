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
    description, images, source = cs_presentation.prepare_cs_package(report, "Asia/Hong_Kong")
    assert description.splitlines() == [
        "赛果速报", "Alliance 1-0 magic", "远古遗迹 Alliance 16-13 magic", "比赛时间：09-10 22:10",
        "赛事：FISSURE Playground 3 · Group B lower bracket final",
    ]
    assert source == report["source_url"] and len(images) == 3
    for contents, width in zip(images, (1414, 1294, 900), strict=True):
        with Image.open(BytesIO(contents)) as image:
            assert image.format == "PNG"
            assert image.width == width and image.height < 1800
            assert 0 < len(contents) <= cs_presentation.MAX_IMAGE_BYTES
            image.load()
    with Image.open(BytesIO(images[0])) as primary, Image.open(BytesIO(images[1])) as detail:
        assert primary.getpixel((0, 0)) == (27, 31, 35)
        assert primary.getpixel((30, 30)) == (53, 66, 80)
        assert primary.getpixel((600, 101)) == (35, 45, 56)
        assert primary.getpixel((200, 150)) == (45, 56, 68)
        assert detail.getpixel((200, 100)) == (53, 66, 80)


def test_last_map_and_series_images_use_final_order_and_real_aggregate_stats(report, monkeypatch):
    report["kind"] = "series"
    report["series_score"] = [2, 0]
    report["maps"].append({"number": 2, "name": "Inferno", "score": [13, 7], "players": []})
    report["series_players"] = [{"team_id": 1001, "name": "player_a", "kills": 42, "deaths": None,
                                 "adr": None, "kast": None, "rating": 1.37, "opening_deaths": 2,
                                 "swing": -1.69, "headshot_pct": 45.6}]
    observed = []
    scopes = []

    def record(heading, team_names, score, players, maps, artwork):
        observed.append((heading, team_names, score, players, maps))
        return heading.encode()

    monkeypatch.setattr(cs_presentation, "_paint_card", record)
    monkeypatch.setattr(cs_presentation, "_paint_detail", lambda *_: b"detail")
    def duel_record(teams, team_ids, items):
        scopes.extend(items)
        return b"duels"
    monkeypatch.setattr(cs_presentation, "render_duel_card", duel_record)
    summary, images, _ = cs_presentation.prepare_cs_package(report, "Asia/Hong_Kong")
    assert summary.splitlines()[1:3] == ["Alliance 2-0 magic", "炼狱小镇 Alliance 13-7 magic"]
    assert images == [b"Map 2   /   Inferno", b"detail", b"All maps", b"detail", b"duels"]
    assert observed[0][2:] == ((13, 7), ([], []), [])
    assert observed[1][2] == (2, 0)
    assert observed[1][3][0][0][:9] == ("player_a", "42-–", "-1.69%", "–", "–", "1.37", "–", "2", "45.6%")
    assert observed[1][4] == ["Ancient", "Inferno"]
    assert [scope["label"] for scope in scopes] == ["Inferno", "All maps"]


def test_scorecard_marks_missing_stats_and_does_not_invent_a_rating(report, monkeypatch):
    labels = []
    original = cs_presentation.ImageDraw.ImageDraw.text

    def record(self, xy, text, *args, **kwargs):
        labels.append(text)
        return original(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(cs_presentation.ImageDraw.ImageDraw, "text", record)
    cs_presentation.prepare_cs_package(report, "Asia/Hong_Kong")
    assert "21-15" in labels and "94.6" in labels and "77.2%" in labels
    assert "Player statistics not available" in labels and "–" in labels
    assert all(label in labels for label in ("Swing", "Op.", "K-D", "K (hs)", "A (f)", "D (t)"))
    assert "1.00" not in labels


def test_administrative_series_with_no_confirmed_maps_uses_all_maps_scope_only(report):
    report.update(kind="series", maps=[], start_at=None, stage="", event_name="中文赛事")
    summary, images, _ = cs_presentation.prepare_cs_package(report, "Asia/Hong_Kong")
    assert summary.splitlines()[2:] == ["无已确认的地图比分", "比赛时间：未公布", "赛事：中文赛事"]
    assert len(images) == 3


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
