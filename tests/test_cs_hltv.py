from dataclasses import replace

import httpx
import pytest

from packages.core.cs_hltv import (
    HLTV_ORIGIN, HltvCandidate, HltvClient, HltvDuel, HltvError, HltvPlayer,
    parse_hltv_kill_matrix, parse_hltv_list, parse_hltv_map_stats, parse_hltv_match, parse_hltv_subscription_url,
)

MATCH = f"{HLTV_ORIGIN}/matches/100/test-match"
MAP_STATS = f"{HLTV_ORIGIN}/stats/matches/mapstatsid/300/test-match"
MAP_PERF = f"{HLTV_ORIGIN}/stats/matches/performance/mapstatsid/300/test-match"
SERIES_STATS = f"{HLTV_ORIGIN}/stats/matches/200/test-match"
SERIES_PERF = f"{HLTV_ORIGIN}/stats/matches/performance/200/test-match"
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
    assert verified == (HltvPlayer(11, "Player A", 28, 17, 101.5, 73.5, 1.29, player_id=11),
                        HltvPlayer(12, "Player B", 23, 20, 101.5, 73.5, None, player_id=12))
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


def detailed_table(team, player, country, opening, kills, assists, deaths, swing):
    return f"""
    <table class="stats-table totalstats"><thead><tr>
      <th class="st-teamname"><a href="/team/{team}/team">Team {team}</a></th>
      <th>Op.K-D</th><th>MKs</th><th>KAST</th><th>1vsX</th><th>K (hs)</th>
      <th>A (f)</th><th>D (t)</th><th>ADR</th><th>KAST</th><th>Swing</th><th>Rating 3.0</th>
    </tr></thead><tbody><tr>
      <td><img src="/img/static/flags/30x20/{country}.gif"><a href="/stats/players/{player}/nick">Player {player}</a></td>
      <td>{opening}</td><td>3</td><td>79.0%</td><td>0</td><td>{kills}</td><td>{assists}</td>
      <td>{deaths}</td><td>90.3</td><td>79.0%</td><td>{swing}</td><td>1.42</td>
    </tr></tbody></table>
    """


def detailed_overview(*, series=False, perf_url=None, parent=100):
    stats = map_stats_page(match_id=parent, score=(2, 1) if series else (16, 13))
    perf_url = perf_url or (SERIES_PERF if series else MAP_PERF)
    return (
        stats.split("<table", 1)[0] + f'<a href="{perf_url}">Performance</a>'
        + detailed_table(11, 101, "TR", "5 : 1", "21 (13)", "9 (4)", "14 (4)", "+10.58%")
        + detailed_table(12, 201, "PL", "1 : 5", "17 (1)", "5 (2)", "21 (0)", "−2.30%")
    )


def performance_page(*, scope=None, swapped=False, unknown_player=False, series=False, overview=None):
    overview = overview or (SERIES_STATS if series else MAP_STATS)
    # Real HLTV lists the second team's player on the row and the first on
    # the column; validate the reverse layout separately using linked IDs.
    alt = 999 if unknown_player else 201
    left, right = (101, alt) if swapped else (alt, 101)
    values = ("8:2", "3:0", "0:5") if swapped else ("2:8", "0:3", "5:0")
    tables = "".join(
        f"""<table {f'data-type="{kind}"' if scope else ''}><thead><tr>
        <th></th><th><a href="/stats/players/{right}/nick">Col</a></th>
        </tr></thead><tr>
        <td><a href="/stats/players/{left}/nick">Row</a></td><td>{value}</td>
        </tr></table>"""
        for kind, value in zip(("all", "opening", "awp"), values, strict=True)
    )
    return f'<a href="{overview}">Overview</a><h2>Kill matrix</h2><label>All</label><label>First kills</label><label>AWP kills</label>{tables}<h2>Player performance overview</h2>'


def test_detailed_stats_use_explicit_headshot_counts_and_signed_swing():
    one, two = parse_hltv_map_stats(detailed_overview(), match_id=100, team_ids=(11, 12), score=(16, 13))
    assert (one.player_id, one.country, one.kills, one.headshots, one.headshot_pct) == (101, "TR", 21, 13, 61.90)
    assert (one.opening_kills, one.opening_deaths, one.swing) == (5, 1, 10.58)
    assert (one.assists, one.flash_assists, one.traded_deaths, one.multi_kills, one.clutches) == (9, 4, 4, 3, 0)
    assert (two.player_id, two.country, two.headshot_pct, two.swing) == (201, "PL", 5.88, -2.30)
    invalid = detailed_overview().replace("21 (13)", "21 (37)").replace("+10.58%", "-inf")
    corrupt = parse_hltv_map_stats(invalid, team_ids=(11, 12))[0]
    assert corrupt.headshots is None and corrupt.headshot_pct is None and corrupt.swing is None
    assert corrupt.opening_kills == 5


def test_player_full_display_name_is_separate_from_the_nickname():
    overview = detailed_overview().replace(
        '<a href="/stats/players/101/nick">Player 101</a>',
        '<a title="Yasin ‘xfl0ud’ Koç" href="/stats/players/101/nick"><span class="player-nick">xfl0ud</span></a>',
    ).replace(
        '<a href="/stats/players/201/nick">Player 201</a>',
        '<a title="View profile" href="/stats/players/201/nick">example</a>',
    )
    one, two = parse_hltv_map_stats(overview, match_id=100, team_ids=(11, 12), score=(16, 13))
    assert (one.name, one.full_name) == ("xfl0ud", "Yasin ‘xfl0ud’ Koç")
    assert (two.name, two.full_name) == ("example", None)
    # HLTV can render the real-name segment alongside the nickname link.
    overview = overview.replace(
        '<a title="View profile" href="/stats/players/201/nick">example</a>',
        '<span class="playerFullName">Wyatt Earp</span><a href="/stats/players/201/nick">example</a>',
    )
    assert parse_hltv_map_stats(overview)[1].full_name == "Wyatt Earp"


def test_team_logo_assets_stay_bound_to_own_team_and_signed_official_cdn():
    a = "https://img-cdn.hltv.org/teamlogo/Safe0123.svg?ixlib=java-2.1.0&s=" + "a" * 32 + "&w=50"
    b = "https://img-cdn.hltv.org/teamlogo/Other-logo_7.png"
    html = match_page().replace(
        'class="teamName">Alpha</a>', f'class="teamName">Alpha<img class="team-logo" src="{a}"></a>',
    ).replace(
        'class="teamName">Bravo</a>', f'class="teamName">Bravo<img class="team-logo" data-src="{b}"></a>',
    )
    assert parse_hltv_match(html, MATCH).team_logo_urls == (a, b)
    wrong = html.replace(
        f'<img class="team-logo" data-src="{b}"></a>',
        f'</a><a href="/team/11/alpha"><img class="team-logo" data-src="{b}"></a>',
    )
    assert parse_hltv_match(wrong, MATCH).team_logo_urls == (a, None)
    dark = html.replace(f'<img class="team-logo" data-src="{b}">', (
        f'<img class="team-logo day-only" src="{a}"><img class="team-logo night-only" data-src="{b}">'
    ))
    assert parse_hltv_match(dark, MATCH).team_logo_urls == (a, b)


@pytest.mark.parametrize("asset", [
    "http://img-cdn.hltv.org/teamlogo/A.svg",
    "https://img-cdn.hltv.org.evil.example/teamlogo/A.svg",
    "https://img-cdn.hltv.org@evil.example/teamlogo/A.svg",
    "https://img-cdn.hltv.org/playerbodyshot/A.png",
    "https://img-cdn.hltv.org/teamlogo/%2e%2e/A.png",
    "https://img-cdn.hltv.org/teamlogo/A.png?w=40&token=private",
    "https://img-cdn.hltv.org/teamlogo/A.png?w=40&w=50",
])
def test_logo_only_accepts_official_teamlogo_paths(asset):
    html = match_page().replace(
        'class="teamName">Alpha</a>', f'class="teamName">Alpha<img class="team-logo" src="{asset}"></a>',
    )
    assert parse_hltv_match(html, MATCH).team_logo_urls == (None, None)


def test_series_stats_link_is_whitelisted_and_scope_bound():
    scored = match_page(stats=f'<a href="{SERIES_STATS}">Detailed stats</a>')
    assert parse_hltv_match(scored, MATCH).series_stats_url == SERIES_STATS
    assert parse_hltv_match(scored.replace(SERIES_STATS, "https://wrong.example/stats/matches/200/test-match"), MATCH).series_stats_url is None


@pytest.mark.parametrize("swapped", [True, False])
@pytest.mark.parametrize("scope", [True, False])
def test_performance_matrix_uses_real_counts_and_validated_player_orientation(swapped, scope):
    players = parse_hltv_map_stats(detailed_overview())
    fields = {"stats_url": MAP_STATS, "team_ids": (11, 12), "players": players}
    assert parse_hltv_kill_matrix(performance_page(swapped=swapped, scope=scope), **fields) == (
        HltvDuel(101, 201, 8, 2, 3, 0, 0, 5),
    )
    assert parse_hltv_kill_matrix(performance_page(unknown_player=True), **fields) == ()
    assert parse_hltv_kill_matrix(performance_page().replace("<label>First kills</label>", ""), **fields) == ()
    with pytest.raises(HltvError, match="invalid"):
        parse_hltv_kill_matrix(performance_page(overview=SERIES_STATS), **fields)


@pytest.mark.parametrize("series", [True, False])
async def test_client_enhances_map_or_series_only_on_matching_public_paths(series):
    overview, performance = (SERIES_STATS, SERIES_PERF) if series else (MAP_STATS, MAP_PERF)
    def mock(req):
        if str(req.url) == overview:
            return httpx.Response(200, headers=HTTP_HTML, text=detailed_overview(series=series))
        assert str(req.url) == performance
        return httpx.Response(200, headers=HTTP_HTML, text=performance_page(series=series))
    client = HltvClient(transport=httpx.MockTransport(mock))
    method = client.series_details if series else client.map_details
    fields = {"match_id": 100, "team_ids": (11, 12), "score": (2, 1) if series else (16, 13)}
    details = await method(overview, **fields)
    assert details.players[0].headshot_pct == 61.90 and details.duels[0].deaths == 2
    with pytest.raises(HltvError, match="invalid"):
        await method(performance, **fields)


async def test_map_details_keeps_known_players_without_bypassing_optional_block():
    requests = []
    def mock(req):
        requests.append(str(req.url))
        if str(req.url) == MAP_STATS:
            return httpx.Response(200, headers=HTTP_HTML, text=detailed_overview())
        return httpx.Response(403)
    details = await HltvClient(transport=httpx.MockTransport(mock)).map_details(
        MAP_STATS, match_id=100, team_ids=(11, 12), score=(16, 13))
    assert details.players[0].swing == 10.58 and not details.duels
    assert requests == [MAP_STATS, MAP_PERF]
