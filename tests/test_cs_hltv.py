import json
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from packages.core.cs_hltv import (
    HLTV_ORIGIN, HltvCandidate, HltvClient, HltvError, HltvPlayer,
    parse_hltv_list, parse_hltv_map_stats, parse_hltv_match, parse_hltv_subscription_url,
)

MATCH = f"{HLTV_ORIGIN}/matches/100/test-match"
MAP_STATS = f"{HLTV_ORIGIN}/stats/matches/mapstatsid/300/test-match"
HTTP_HTML = {"content-type": "text/html; charset=UTF-8"}
START = 1796223600.0

# Compact synthetic representations of the documented livescore and result
# layouts. Use no downloaded HTML, player data, or challenge material.
LIVE_LIST = """
<div class="event-filter-popup">
    <a href="/matches?event=90"><span class="event-name">Grand Cup 2026</span></a>
</div>
<section class="liveMatches">
  <div class="liveMatch-container" team1="11" team2="12">
    <a class="a-reset" href="/matches/100/test-match"><span class="matchTime matchLive">LIVE</span>
    <img class="matchEventLogo" title="Grand Cup 2026"></a>
  </div>
</section>
<section class="upcomingMatches">
  <div class="upcomingMatch" data-event-id="90" team1="11" team2="12">
    <a class="a-reset" href="/matches/100/test-match"><span class="matchTime" data-unix="1796223600000">19:00</span></a>
  </div>
  <div class="upcomingMatch" data-event-id="91" team1="13" team2="14">
    <a class="a-reset" href="/matches/101/next-match"><span class="matchTime" data-unix="1796223700000">19:01</span></a>
  </div>
</section>
<aside><a href="/matches/1000/advert">not a match card</a></aside>
"""
RESULT_LIST = """
<div class="big-results">
 <div class="result-con"><a href="/matches/100/test-match">2-0</a></div>
</div>
<div class="results-all">
 <div class="result-con" data-zonedgrouping-entry-unix="1796223600000">
 <a href="/matches/100/test-match?campaign=synthetic">2-0</a>
 </div>
 <div class="result-con"><a href="//999.example.org/matches/203/external">invalid</a></div>
</div>
"""


def scoreboard(team: int, nickname: str, kills: str, deaths: str, rating="1.29", rating_title="Rating 3.0"):
    return f"""
    <table class="stats-table totalstats"><thead><tr>
      <th class="st-teamname"><a href="/team/{team}/team">{team}</a></th><th>K</th><th>D</th>
      <th>ADR</th><th>KAST</th><th>{rating_title}</th></tr></thead><tbody>
      <tr><td class="st-player"><a href="/player/{team}/nick">{nickname}</a></td>
      <td class="st-kills">{kills}</td><td class="st-deaths">{deaths}</td>
      <td class="st-adr">101.5</td><td class="st-kast">73.5%</td><td class="st-rating">{rating}</td></tr>
    </tbody></table>
    """


def map_holder(name, left, right, *, stats="", end="", left_team="Alpha", right_team="Bravo"):
    return f"""
    <div class="mapholder" data-status="{end}">
        <div class="mapname">{name}</div>
        <div class="results-left"><span class="results-teamname">{left_team}</span>
          <span class="results-team-score">{left}</span></div>
        {f'<a class="results-stats" href="{stats}">STATS</a>' if stats else ""}
        <div class="results-right"><span class="results-teamname">{right_team}</span>
          <span class="results-team-score">{right}</span></div>
    </div>"""


FIRST_MAP = map_holder("Ancient", 16, 13, end="finished", stats=MAP_STATS)
SECOND_MAP = map_holder("Inferno", 13, 7)
UNPLAYED = map_holder("Dust2", "-", "-")


def match_page(state="Match over", left=2, right=0, maps=FIRST_MAP + SECOND_MAP + UNPLAYED, *, bo=3, stats=""):
    return f"""
    <div class="team1-gradient"><a href="/team/11/alpha" class="teamName">Alpha</a><div class="team-score">{left}</div></div>
    <div class="team2-gradient"><a href="/team/12/bravo" class="teamName">Bravo</a><div class="team-score">{right}</div></div>
    <div class="timeAndEvent"><div class="date" data-unix="1796223600000">3rd Dec</div>
    <div class="event"><a href="/events/90/grand-cup">Grand Cup 2026</a></div><span class="countdown">{state}</span></div>
    <div class="veto-box"><div class="preformatted-text">Best of {bo} (LAN)<br>* Group B · Round 4</div></div>
    {maps}
    {stats}
    """


def map_stats_page(*, match_id=100, score=(16, 13), order=(11, 12)):
    return f"""
    <a class="match-page-link" href="/matches/{match_id}/test-match">More info on match page</a>
    <div class="match-info-box">
      <div class="team-left"><a href="/stats/teams/{order[0]}/team">
      <img class="team-logo" title="Team {order[0]}"/></a><span class="bold">{score[0]}</span></div>
      <div class="team-right"><a href="/stats/teams/{order[1]}/team">
      <img class="team-logo" title="Team {order[1]}"/></a><span class="bold">{score[1]}</span></div>
    </div>
    {scoreboard(order[0], "Player A", "28 (14)", "17 (4)")}
    {scoreboard(order[1], "Player B", "23", "20", rating="1.22", rating_title="Rating 2.0")}
    """


def test_discovery_uses_stable_site_ids_and_merges_featured_duplicates():
    matches = parse_hltv_list(LIVE_LIST)
    assert matches == (HltvCandidate(100, MATCH, "live", START, 90, (11, 12)),
                       HltvCandidate(101, f"{HLTV_ORIGIN}/matches/101/next-match", "upcoming", START + 100, 91, (13, 14)))
    assert parse_hltv_list(RESULT_LIST, results=True) == (
        replace(matches[0], state="finished", event_id=None, team_ids=()),
    )


def test_unrecognized_html_is_not_a_successful_empty_schedule():
    for html in ("<title>Just a moment...</title>", "<h1>Other page</h1>"):
        with pytest.raises(HltvError, match="invalid"):
            parse_hltv_list(html)
    assert parse_hltv_list('<div class="empty-state">No matches found</div>') == ()


def test_live_match_needs_confirmed_map_not_merely_a_valid_round_total():
    match = parse_hltv_match(match_page("LIVE", 1, 0), MATCH)
    assert match.state == "live" and match.series_score == (1, 0)
    assert [item.finished for item in match.maps] == [True, False, False]
    assert match.maps[0].score == (16, 13) and match.maps[0].stats_url == MAP_STATS
    assert match.maps[1].score == (13, 7) and match.maps[-1].score is None


def test_found_final_uses_map_wins_not_bo1_rounds():
    match = parse_hltv_match(match_page(left=13, right=7, maps=SECOND_MAP, bo=1), MATCH)
    assert match.state == "finished" and match.series_score == (1, 0) and match.best_of == 1
    assert match.maps[0].score == (13, 7) and match.maps[0].finished
    assert match.start_at == START and match.event_id == 90 and match.event == "Grand Cup 2026"
    assert match.stage == "Group B · Round 4"


@pytest.mark.parametrize("status", ["Match postponed", "Match cancelled", "Match deleted"])
def test_removed_match_is_not_a_result(status):
    match = parse_hltv_match(match_page(status, 2, 0), MATCH)
    assert match.state == "cancelled"
    assert not any(item.finished for item in match.maps)


def test_maps_are_oriented_to_match_order_and_incomplete_maps_stay_unconfirmed():
    maps = map_holder("Ancient", 12, 13, end="finished") + map_holder(
        "Inferno", 7, 13, end="finished", left_team="Bravo", right_team="Alpha"
    ) + map_holder("Nuke", 13, 0, end="finished", left_team="Fake", right_team="Alpha")
    match = parse_hltv_match(match_page("LIVE", 1, 0, maps=maps), MATCH)
    assert len(match.maps) == 2
    assert not match.maps[0].finished
    assert match.maps[1].score == (13, 7) and match.maps[1].finished


def test_series_and_map_stats_do_not_cross_tab_team_or_rating_version():
    all_stats = scoreboard(11, "Only series A", "40", "30") + scoreboard(12, "Only series B", "22", "40")
    ancient = scoreboard(12, "Map A", "11", "14", rating_title="Rating 2.0") + scoreboard(11, "Map B", "17", "11")
    page = match_page(stats=f'<div id="all-content">{all_stats}</div><div class="stats-content" id="anc-content">{ancient}</div>')
    match = parse_hltv_match(page, MATCH)
    assert [p.name for p in match.players] == ["Only series A", "Only series B"]
    assert [p.name for p in match.maps[0].players] == ["Map A", "Map B"]
    assert match.maps[0].players[0].team_id == 12 and match.maps[0].players[0].rating is None
    assert match.maps[0].players[1].kast == 73.5 and match.maps[1].players == ()


def test_match_id_mismatch_and_final_conflicting_scores_refuse_snapshot():
    with pytest.raises(HltvError, match="invalid"):
        parse_hltv_match('<link rel="canonical" href="/matches/999/different">' + match_page(), MATCH)
    with pytest.raises(HltvError, match="invalid"):
        parse_hltv_match(match_page(left=2, right=1), MATCH)


def test_map_stats_verifies_parent_and_rounds_without_inventing_rating():
    verified = parse_hltv_map_stats(map_stats_page(), match_id=100, team_ids=(11, 12), score=(16, 13))
    assert verified == (HltvPlayer(11, "Player A", 28, 17, 101.5, 73.5, 1.29, headshots=14, traded_deaths=4),
                        HltvPlayer(12, "Player B", 23, 20, 101.5, 73.5, None))
    reversed_order = parse_hltv_map_stats(map_stats_page(score=(13, 16), order=(12, 11)),
                                          match_id=100, team_ids=(11, 12), score=(16, 13))
    assert reversed_order[0].team_id == 12
    for invalid in (map_stats_page(match_id=900), map_stats_page(score=(13, 7)), map_stats_page(order=(11, 13))):
        with pytest.raises(HltvError, match="invalid"):
            parse_hltv_map_stats(invalid, match_id=100, team_ids=(11, 12), score=(16, 13))


@pytest.mark.parametrize("url", ["file:///tmp/secret", "http://hltv.org/events/42",
                                 "https://www.hltv.org.example/events/42", "https://user@hltv.org/events/42",
                                 "//hltv.org/events/42", "https://hltv.org:80/events/42",
                                 "https://hltv.org/events/%2E%2E", "https://hltv.org/team/42"])
def test_subscription_rejects_other_origins_paths_or_kind(url):
    with pytest.raises(ValueError):
        parse_hltv_subscription_url(url, "event")


def test_subscription_accepts_public_links_and_ignores_origin_tracking_data():
    assert parse_hltv_subscription_url("https://hltv.org/events/42/cup?campaign=test#info", "event") == 42
    assert parse_hltv_subscription_url("https://www.hltv.org/team/12/test-team", "team") == 12


@pytest.mark.parametrize("status,headers,body,code,retry", [
    (403, {}, "<html>challenge</html>", "blocked", None),
    (200, HTTP_HTML | {"cf-mitigated": "challenge"}, LIVE_LIST, "blocked", None),
    (200, HTTP_HTML, "<title>Just a moment...</title>", "blocked", None),
    (429, {"retry-after": "183"}, "", "rate_limited", 183),
    (503, {}, "", "network", None),
    (200, {"content-type": "application/json"}, "{}", "invalid", None),
    (302, {"location": "http://127.0.0.1/"}, "", "invalid", None),
])
async def test_http_failure_is_typed_and_never_retries_automatically(status, headers, body, code, retry):
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(status, headers=headers, text=body)

    with pytest.raises(HltvError) as error:
        await HltvClient(transport=httpx.MockTransport(respond)).list_matches()
    assert error.value.code == code and error.value.retry_after == retry
    assert len(requests) == 1 and str(requests[0].url) == f"{HLTV_ORIGIN}/matches"
    assert "cookie" not in requests[0].headers and "authorization" not in requests[0].headers


async def test_client_reads_known_pages_only_and_cross_validates_map_stats(monkeypatch):
    document = {
        "/matches": LIVE_LIST,
        "/results": RESULT_LIST,
        "/matches/100/test-match": match_page(),
        "/stats/matches/mapstatsid/300/test-match": map_stats_page(),
    }
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, headers=HTTP_HTML, text=document[request.url.path])

    client = HltvClient(transport=httpx.MockTransport(respond))
    assert (await client.list_matches())[0].state == "live"
    assert (await client.list_results())[0].state == "finished"
    match = await client.match(MATCH + "?tracking=removed")
    assert match.state == "finished"
    assert len(await client.map_stats(MAP_STATS, match_id=100, team_ids=(11, 12), score=(16, 13))) == 2
    with pytest.raises(HltvError, match="invalid"):
        await client.match("https://hltv.org.invalid/matches/100/test-match")
    assert len(requests) == 4 and not requests[2].url.query
    monkeypatch.setattr("packages.core.cs_hltv.MAX_HTML_BYTES", 10)
    with pytest.raises(HltvError, match="invalid"):
        await client.list_matches()


# --- Current HLTV markup (December 2026) -------------------------------------
# Live pages now render .mapholder.simulated-map veto cards above the real map
# list and embed per-map tables as `table.totalstats` with td.kd/td.adr cells.
def current_scoreboard(team, nickname, kd, *, rating="1.32", rating_version="3.0"):
    return f"""
    <table class="table totalstats">
      <tr class="header-row">
        <td class="players"><div class="align-logo"><a href="/team/{team}/team" class="teamName team">
          Team {team}</a></div></td>
        <td class="kd text-center">K-D</td><td class="adr text-center">ADR</td>
        <td class="kast text-center">KAST</td>
        <td class="rating text-center">Rating<span class="ratingDesc">{rating_version}</span></td>
      </tr>
      <tr>
        <td class="players"><div class="flagAlign"><a href="/player/{team}/{nickname}" class="text-ellipsis">
          <div class="gtSmartphone-only statsPlayerName">Real '<span class="player-nick">{nickname}</span>' Name</div>
          <div class="smartphone-only statsPlayerName">{nickname}</div></a></div></td>
        <td class="kd text-center">{kd}</td><td class="adr text-center">85.3</td>
        <td class="kast text-center">82.6%</td><td class="rating text-center ratingPositive">{rating}</td>
      </tr>
    </table>
    """


def simulated_map(name, chance):
    return f'<div class="mapholder simulated-map standard-box"><div class="mapname">{name} - {chance}%</div></div>'


def current_map(name, left, right, *, map_id=None, winner="left", left_team="Alpha", right_team="Bravo"):
    stats = (f'<div class="results-center"><a href="/stats/matches/mapstatsid/{map_id}/x" '
             'class="results-stats">STATS</a></div>') if map_id else ""
    left_class = {"left": "results-left won", "right": "results-left lost"}.get(winner, "results-left")
    right_class = {"left": "results-right lost", "right": "results-right won"}.get(winner, "results-right")
    return f"""
    <div class="mapholder">
      <div class="played"><div class="map-name-holder"><div class="mapname">{name}</div></div></div>
      <div class="results played">
        <div class="{left_class}"><div class="results-teamname">{left_team}</div>
          <div class="results-team-score">{left}</div></div>
        {stats}
        <span class="{right_class}"><div class="results-teamname">{right_team}</div>
          <div class="results-team-score">{right}</div></span>
      </div>
    </div>"""


def current_page(maps, *, state="LIVE", sections="", best_of=3):
    return f"""
    <div class="team1-gradient"><a href="/team/11/alpha"><div class="teamName">Alpha</div></a></div>
    <div class="team2-gradient"><a href="/team/12/bravo"><div class="teamName">Bravo</div></a></div>
    <div class="timeAndEvent"><div class="date" data-unix="1796223600000">4th of December</div>
      <div class="event text-ellipsis"><a href="/events/90/grand-cup">Grand Cup 2026</a></div>
      <div class="countdown" data-time-countdown="{state}">{state}</div></div>
    <div class="veto-box"><div class="padding preformatted-text">Best of {best_of} (LAN)<br>* Group B · Round 4</div></div>
    {maps}
    {sections}
    """


def test_current_live_markup_ignores_simulated_veto_and_reads_inline_stats():
    page = current_page(
        simulated_map("Dust2", 57) + simulated_map("Nuke", 60) + simulated_map("Ancient", 74)
        + current_map("Ancient", 13, 2, map_id=300)
        + current_map("Inferno", 5, 2, map_id=301, winner=None),
        sections=f'<div class="stats-content" id="300-content">'
                 f'{current_scoreboard(11, "alpha1", "15-2")}{current_scoreboard(12, "bravo1", "2-15")}</div>',
    )
    match = parse_hltv_match(page, MATCH)
    assert match.state == "live" and match.best_of == 3
    assert [(item.number, item.name, item.score, item.finished) for item in match.maps] == [
        (1, "Ancient", (13, 2), True), (2, "Inferno", (5, 2), False)]
    assert [player.name for player in match.maps[0].players] == ["alpha1", "bravo1"]
    assert (match.maps[0].players[0].kills, match.maps[0].players[0].deaths) == (15, 2)
    assert match.maps[0].players[0].adr == 85.3 and match.maps[0].players[0].kast == 82.6
    assert match.maps[0].players[0].rating == 1.32
    assert match.maps[1].players == () and match.maps[1].stats_url.endswith("/301/x")


def test_current_finished_markup_reads_series_section_but_refuses_rating_20():
    page = current_page(
        current_map("Ancient", 13, 10, map_id=300) + current_map("Nuke", 13, 7, map_id=301),
        state="Match over", best_of=3,
        sections=f'<div class="stats-content" id="all-content">'
                 f'{current_scoreboard(11, "alpha1", "40-30", rating_version="2.0")}'
                 f'{current_scoreboard(12, "bravo1", "30-40")}</div>',
    )
    match = parse_hltv_match(page, MATCH)
    assert match.state == "finished" and match.series_score == (2, 0)
    assert [player.name for player in match.players] == ["alpha1", "bravo1"]
    assert match.players[0].rating is None and match.players[1].rating == 1.32
    assert match.players[0].kills == 40 and match.players[0].deaths == 30


def test_current_live_card_wrapper_is_not_mistaken_for_upcoming():
    html = """
    <div class="matches-chronologically live-match-container">
      <section class="liveMatches">
        <div class="match-wrapper live-match-container" data-match-id="777" data-stars="2"
             data-event-id="90" live="true" team1="11" team2="12">
          <a href="/matches/777/alpha-vs-bravo" class="match-top a-reset">
            <div class="match-event text-ellipsis" data-event-id="90"
                 data-event-headline="Grand Cup 2026">Grand Cup 2026</div></a>
          <div class="match-teams">
            <div class="match-team"><div class="match-teamname">Alpha</div></div>
            <div class="match-team"><div class="match-teamname">Bravo</div></div>
          </div>
          <div class="match-bottom"><div class="match-meta match-meta-live">Live</div></div>
        </div>
      </section>
    </div>
    <section class="upcomingMatches"><div class="upcomingMatch" data-event-id="91" team1="13" team2="14">
      <a href="/matches/778/next-match"><span class="matchTime" data-unix="1796223700000">19:01</span></a>
    </div></section>
    """
    items = parse_hltv_list(html)
    assert [(item.match_id, item.state, item.event_id, item.team_ids) for item in items] == [
        (777, "live", 90, (11, 12)), (778, "upcoming", 91, (13, 14))]
    assert items[0].teams == ("Alpha", "Bravo") and items[0].event_name == "Grand Cup 2026"


# --- Per-map Rating 3.0 page (needs a real browser to clear Cloudflare) ------
def advanced_table(team, nickname):
    return f"""
    <table class="stats-table totalstats"><thead><tr>
      <th class="st-teamname"><img class="logo" title="Team {team}"/>Team {team}</th>
      <th class="st-opkd">Op. K-D</th><th class="st-mks">MKs</th><th class="st-kast">KAST</th>
      <th class="st-clutches">1vsX</th><th class="st-kills">K (hs)</th><th class="st-assists">A (f)</th>
      <th class="st-deaths">D (t)</th><th class="st-adr">ADR</th><th class="st-roundSwing">Swing</th>
      <th class="st-rating">Rating 3.0</th></tr></thead><tbody>
      <tr><td class="st-player"><a href="/stats/players/{team}/{nickname}">{nickname}</a></td>
      <td class="st-opkd traditional-data">4 : 2</td><td class="st-mks">5</td>
      <td class="st-kast traditional-data">77.2%</td><td class="st-clutches">1</td>
      <td class="st-kills traditional-data">21<span> (12)</span></td>
      <td class="st-assists">4<span> (1)</span></td>
      <td class="st-deaths traditional-data">15<span> (3)</span></td>
      <td class="st-adr traditional-data">94.6</td><td class="st-roundSwing won">+7.70%</td>
      <td class="st-rating ratingPositive">1.24</td></tr>
    </tbody></table>"""


def advanced_page():
    return f"""
    <a class="match-page-link" href="/matches/100/test-match">More info on match page</a>
    <div class="match-info-box">
      <div class="team-left"><a href="/stats/teams/11/team"><img class="team-logo" title="Team 11"/></a>
        <span class="bold">16</span></div>
      <div class="team-right"><a href="/stats/teams/12/team"><img class="team-logo" title="Team 12"/></a>
        <span class="bold">13</span></div>
    </div>
    {advanced_table(11, "alpha1")}
    {advanced_table(12, "bravo1")}"""


def test_advanced_stats_page_reads_rating_30_detail():
    players = parse_hltv_map_stats(advanced_page(), match_id=100, team_ids=(11, 12), score=(16, 13))
    assert len(players) == 2
    first = players[0]
    assert (first.kills, first.deaths, first.adr, first.kast, first.rating) == (21, 15, 94.6, 77.2, 1.24)
    assert (first.opening_kills, first.opening_deaths) == (4, 2)
    assert (first.multikills, first.clutches) == (5, 1)
    assert (first.headshots, first.assists, first.flash_assists, first.traded_deaths) == (12, 4, 1, 3)
    assert first.swing == 7.7


class FakeSolver:
    def __init__(self, page, *, fail=False):
        self.page, self.fail, self.calls = page, fail, []

    def __call__(self, request):
        self.calls.append(request)
        body = json.loads(request.content)
        if body["cmd"] == "sessions.create":
            return httpx.Response(200, json={"status": "ok"})
        if self.fail or not self.page:
            return httpx.Response(200, json={"status": "error",
                                             "message": "Error: Timeout after 120 seconds."})
        return httpx.Response(200, json={"status": "ok", "solution": {"response": self.page}})


async def test_browser_challenge_is_handed_to_the_browser_service():
    solver = FakeSolver(advanced_page())
    client = HltvClient(
        browser=FakeBrowser(FakeResponse(403, {}, [b"<html>challenge</html>"])),
        solver="http://solver:8191", solver_transport=httpx.MockTransport(solver),
    )
    players = await client.map_stats(MAP_STATS, match_id=100, team_ids=(11, 12), score=(16, 13))
    assert players[0].headshots == 12 and players[0].swing == 7.7
    assert [json.loads(call.content)["cmd"] for call in solver.calls] == ["request.get"]
    assert "session" not in json.loads(solver.calls[0].content)


async def test_warm_mode_sets_only_the_managed_session_and_arms_reaper(tmp_path):
    from packages.core.solver_budget import WARM_SESSION

    solver = FakeSolver(advanced_page())
    settings = SimpleNamespace(data_dir=tmp_path, flaresolverr_idle_seconds=30)
    client = HltvClient(settings, solver="http://solver:8191", solver_transport=httpx.MockTransport(solver))
    await client._download_solved(MAP_STATS)
    assert len(solver.calls) == 1
    assert json.loads(solver.calls[0].content)["session"] == WARM_SESSION
    state = json.loads((tmp_path / "solver-runtime/state.json").read_text())
    assert state["idle"] > 0 and state["fence"] == 0


async def test_solver_failure_keeps_the_blocked_category():
    solver = FakeSolver("", fail=True)
    client = HltvClient(browser=FakeBrowser(FakeResponse(403, {}, [b"challenge"])),
                        solver="http://solver:8191", solver_transport=httpx.MockTransport(solver))
    with pytest.raises(HltvError) as error:
        await client.list_matches()
    assert error.value.code == "blocked"


# --- Browser transport --------------------------------------------------------
class FakeResponse:
    def __init__(self, status, headers=None, chunks=()):
        self.status_code, self.headers, self._chunks = status, headers or {}, list(chunks)

    async def aiter_content(self, size):
        for chunk in self._chunks:
            yield chunk


def test_countdown_timer_marks_an_upcoming_match():
    match = parse_hltv_match(match_page("1h : 26m : 58s", 0, 0, maps=""), MATCH)
    assert match.state == "upcoming" and match.veto == ()


def test_match_page_reads_the_published_veto_not_the_simulation():
    page = current_page(
        current_map("Ancient", 13, 10, map_id=300),
        state="LIVE",
        sections='<div class="standard-box veto-box real-veto-only"><div class="padding">'
                 '<div>1. Bravo removed Inferno</div><div>2. Alpha removed Nuke</div>'
                 '<div>3. Bravo picked Ancient</div><div>4. Alpha picked Dust2</div>'
                 '<div>5. Cache was left over</div></div></div>'
                 '<div class="standard-box veto-box simulated-veto simulated-veto-only"><div class="padding">'
                 '<div>1. Alpha removed Mirage</div></div></div>',
    )
    match = parse_hltv_match(page, MATCH)
    assert match.veto == ("1. Bravo removed Inferno", "2. Alpha removed Nuke",
                          "3. Bravo picked Ancient", "4. Alpha picked Dust2", "5. Cache was left over")


def test_player_identity_reads_flag_and_full_name():
    from bs4 import BeautifulSoup

    from packages.core.cs_hltv import _player_rows

    table = BeautifulSoup("""
    <table class="stats-table totalstats"><thead><tr>
      <th class="st-teamname">Alpha</th><th>K</th><th>D</th><th>ADR</th><th>KAST</th><th>Rating 3.0</th>
    </tr></thead><tbody><tr>
      <td class="st-player"><img class="flag" src="/img/static/flags/30x20/UA.gif" title="Ukraine">
        <a href="/player/18987/b1t"><div class="gtSmartphone-only statsPlayerName">
          Valeriy '<span class="player-nick">b1t</span>' Vakhovskiy</div>
          <div class="smartphone-only statsPlayerName">b1t</div></a></td>
      <td class="st-kills">21 (12)</td><td class="st-deaths">15 (3)</td><td class="st-adr">94.6</td>
      <td class="st-kast">77.2%</td><td class="st-rating">1.24</td></tr></tbody></table>
    """, "html.parser").select_one("table")
    player = _player_rows(table, 11)[0]
    assert player.flag == "UA"
    assert player.full_name == "Valeriy 'b1t' Vakhovskiy"
    assert (player.kills, player.headshots) == (21, 12)


class FakeBrowser:
    def __init__(self, response):
        self.response, self.calls = response, []

    def stream(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return _ResponseContext(self.response)


class _ResponseContext:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, *exc_info):
        return False


async def test_browser_transport_reads_html_without_plain_http_fingerprint():
    browser = FakeBrowser(FakeResponse(200, HTTP_HTML, [LIVE_LIST.encode()]))
    client = HltvClient(browser=browser)
    assert (await client.list_matches())[0].match_id == 100
    method, url, options = browser.calls[0]
    assert (method, url) == ("GET", f"{HLTV_ORIGIN}/matches") and options["allow_redirects"] is False


@pytest.mark.parametrize("status,headers,body,code,retry", [
    (403, {}, "<html>challenge</html>", "blocked", None),
    (200, HTTP_HTML | {"cf-mitigated": "challenge"}, LIVE_LIST, "blocked", None),
    (200, HTTP_HTML, "<title>Just a moment...</title>", "blocked", None),
    (429, {"retry-after": "183"}, "", "rate_limited", 183),
    (503, {}, "", "network", None),
    (200, {"content-type": "application/json"}, "{}", "invalid", None),
    (302, {"location": "http://127.0.0.1/"}, "", "invalid", None),
])
async def test_browser_transport_failure_is_typed(status, headers, body, code, retry):
    client = HltvClient(browser=FakeBrowser(FakeResponse(status, headers, [body.encode()])))
    with pytest.raises(HltvError) as error:
        await client.list_matches()
    assert error.value.code == code and error.value.retry_after == retry


async def test_browser_transport_refuses_oversized_page(monkeypatch):
    monkeypatch.setattr("packages.core.cs_hltv.MAX_HTML_BYTES", 10)
    client = HltvClient(browser=FakeBrowser(FakeResponse(200, HTTP_HTML, [LIVE_LIST.encode()])))
    with pytest.raises(HltvError, match="invalid"):
        await client.list_matches()
