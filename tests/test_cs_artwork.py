import io

import pytest
from PIL import Image

from packages.core.cs_artwork import fetch_cs_artwork, official_team_logo_url
from packages.core.cs_duels_presentation import render_duel_card


async def test_empty_and_unrecognized_artwork_has_no_network_dependency():
    assert official_team_logo_url("https://img-cdn.hltv.org/teamlogo/example.png")
    assert official_team_logo_url("https://example.org/teamlogo/example.png") is None
    assert await fetch_cs_artwork(["https://example.org/no-logo"], []) == {"logos": [None, None], "flags": {}}


def test_two_teams_render_a_card_and_duplicate_team_ids_are_rejected():
    scope = {"label": "All maps", "duels": []}
    card = render_duel_card(["Blue", "Red"], [11, 12], [scope])
    with Image.open(io.BytesIO(card)) as im:
        assert im.format == "PNG" and im.width == 900 and im.height > 80
    with pytest.raises(ValueError):
        render_duel_card(["Blue", "Blue"], [11, 11], [scope])
