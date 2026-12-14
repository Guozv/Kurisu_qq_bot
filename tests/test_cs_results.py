import json
from contextlib import closing
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from packages.core.config import Settings
from packages.core.cs_hltv import HltvCandidate, HltvError, HltvMap, HltvMatch, HltvPlayer
from packages.core.cs_results import CsResults, DELIVERY_SECONDS
from packages.core.db import Database

MATCH_URL = "https://www.hltv.org/matches/2397618/alliance-vs-magic-fissure-playground-3"
OTHER_URL = "https://www.hltv.org/matches/2397619/legacy-test"
STATS_URL = "https://www.hltv.org/stats/matches/mapstatsid/237648/sample"
START = 1800000000
MATCH_ID = 2397618
STATS = (HltvPlayer(team_id=101, name="Player A", kills=24, deaths=19, adr=89.4, kast=71.4, rating=1.23),
         HltvPlayer(team_id=102, name="Player B", kills=19, deaths=24, adr=80.2, kast=70.0, rating=0.89))


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now

    def advance(self, value):
        self.now += value


def candidate(match_id=MATCH_ID, *, event_id=10, team_ids=(101, 102), state="live", start_at=START):
    return HltvCandidate(match_id=match_id, url=MATCH_URL if match_id == MATCH_ID else OTHER_URL, state=state,
                         start_at=start_at, event_id=event_id, team_ids=team_ids)


def snapshot(*maps, state="live", score=(0, 0), best_of=3, stats=(), match_id=MATCH_ID, veto=()):
    return HltvMatch(match_id=match_id, url=MATCH_URL if match_id == MATCH_ID else OTHER_URL, state=state,
                     start_at=START, event_id=10, event="FISSURE", stage="Group B", best_of=best_of,
                     team_ids=(101, 102), teams=("Alliance", "magic"), series_score=score, maps=tuple(maps),
                     players=stats, veto=veto)


def game(number=1, score=(16, 13), *, name="Ancient", finished=True, stats=STATS, stats_url=None):
    return HltvMap(number=number, name=name, score=score, finished=finished, stats_url=stats_url, players=stats)


class Source:
    def __init__(self):
        self.schedule = (candidate(),)
        self.results = ()
        self.detail = {MATCH_URL: snapshot()}
        self.calls = []
        self.stats = ()
        self.stats_error = None
        self.error = None

    async def list_matches(self):
        self.calls.append(("schedule",))
        if self.error:
            raise self.error
        return self.schedule

    async def list_results(self):
        self.calls.append(("results",))
        return self.results

    async def match(self, url):
        self.calls.append(("detail", url))
        result = self.detail[url]
        if isinstance(result, Exception):
            raise result
        return result

    async def map_stats(self, url, **kwargs):
        self.calls.append(("stats", url, kwargs))
        if self.stats_error:
            raise self.stats_error
        return self.stats


@pytest.fixture
def data(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, allowed_groups="1001,1002")
    db = Database(settings.database_path)
    clock, source = Clock(), Source()
    return CsResults(settings, db, source=source, clock=clock), db, source, clock


def publish(cs, db):
    assert cs.subscribe(1001, "team", 101)
    db.set_state("features", "cs", True)


def outbox(db):
    with closing(db.connect()) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM outbox ORDER BY id")]


def test_series_players_receive_summed_rating_30_detail():
    from packages.core.cs_results import _series_players

    maps = [
        {"players": [{"team_id": 101, "name": "Player A", "headshots": 5, "swing": 2.5}]},
        {"players": [{"team_id": 101, "name": "Player A", "headshots": 7, "swing": -1.5}]},
    ]
    players = (HltvPlayer(101, "Player A", 40, 30, 80.0, 70.0, 1.2),)
    rows = _series_players(players, maps)
    assert rows[0]["headshots"] == 12
    assert rows[0]["swing"] is None  # a percentage is never added across maps
    assert rows[0]["series_stats_verified"] is True
    assert rows[0]["kills"] == 40 and rows[0]["adr"] == 80.0


def test_today_schedule_keeps_only_followed_today_or_live_matches():
    from packages.core.cs_results import _today_schedule

    zone = ZoneInfo("Asia/Hong_Kong")
    now = datetime(2026, 12, 5, 12, 0, tzinfo=zone).timestamp()
    midnight = datetime(2026, 12, 5, 0, 0, tzinfo=zone).timestamp()
    rows = (
        HltvCandidate(1, MATCH_URL, "upcoming", midnight + 7 * 3600, 10, (101, 102), ("A", "B"), "Cup"),
        HltvCandidate(2, MATCH_URL, "live", midnight - 3 * 3600, 10, (101, 102), ("C", "D"), "Cup"),
        HltvCandidate(3, MATCH_URL, "upcoming", midnight + 86400 + 60, 10, (101, 102)),
        HltvCandidate(4, MATCH_URL, "upcoming", midnight + 3600, 99, (201, 202)),
    )
    event_rule = [{"group_id": 1001, "kind": "event", "source_id": 10}]
    assert [item.match_id for item in _today_schedule(rows, event_rule, now, "Asia/Hong_Kong")] == [2, 1]
    team_rule = [{"group_id": 1001, "kind": "team", "source_id": 102}]
    assert [item.match_id for item in _today_schedule(rows, team_rule, now, "Asia/Hong_Kong")] == [2, 1]
    unknown = [{"group_id": 1001, "kind": "team", "source_id": 999}]
    assert _today_schedule(rows, unknown, now, "Asia/Hong_Kong") == ()


async def test_schedule_is_scoped_to_one_group(data):
    cs, db, source, _ = data
    cs.subscribe(1001, "event", 10)
    cs.subscribe(1002, "team", 999)
    source.schedule = (candidate(), candidate(2397619, event_id=11))
    rows = await cs.schedule(1001)
    assert [row.match_id for row in rows] == [MATCH_ID]
    assert rows[0].stage == "Group B" and rows[0].best_of == 3
    assert await cs.schedule(1002) == ()
    with pytest.raises(ValueError):
        await cs.schedule(9999)


async def test_schedule_caches_the_stage_line_between_queries(data):
    cs, db, source, _ = data
    cs.subscribe(1001, "event", 10)
    await cs.schedule(1001)
    await cs.schedule(1001)
    assert [call for call in source.calls if call[0] == "detail"] == [("detail", MATCH_URL)]


async def test_schedule_keeps_the_match_when_its_detail_page_fails(data):
    cs, db, source, _ = data
    cs.subscribe(1001, "event", 10)
    source.detail[MATCH_URL] = HltvError("blocked")
    rows = await cs.schedule(1001)
    assert [row.match_id for row in rows] == [MATCH_ID] and rows[0].stage == ""


async def test_veto_is_published_once_per_group(data):
    cs, db, source, clock = data
    publish(cs, db)
    source.detail[MATCH_URL] = snapshot(state="upcoming", veto=("1. magic removed Inferno",
                                                               "2. Alliance picked Ancient"))
    assert await cs.tick() == "ready"
    rows = [row for row in outbox(db) if ":veto:" in row["dedupe_key"]]
    assert len(rows) == 1
    assert rows[0]["dedupe_key"] == f"cs:{MATCH_ID}:veto:group:1001"
    assert rows[0]["message_format"] == "text" and rows[0]["target_id"] == 1001
    assert rows[0]["body"].startswith("BP 结果 · Alliance vs magic")
    assert "1. magic 禁用 Inferno" in rows[0]["body"]
    assert "2. Alliance 选择 Ancient" in rows[0]["body"]
    assert cs.delivery_allowed(rows[0])
    clock.advance(60)
    await cs.tick()
    assert len([row for row in outbox(db) if ":veto:" in row["dedupe_key"]]) == 1
    cs.unsubscribe(1001, "team", 101)
    assert not cs.delivery_allowed(rows[0])


async def test_veto_is_not_replayed_for_a_match_joined_late(data):
    cs, db, source, clock = data
    publish(cs, db)
    source.detail[MATCH_URL] = snapshot(state="live", veto=("1. magic removed Inferno",))
    clock.advance(3600)
    await cs.tick()
    assert [row for row in outbox(db) if ":veto:" in row["dedupe_key"]] == []


async def test_feature_is_off_by_default_and_idle_never_contacts_hltv(data):
    cs, db, source, _ = data
    assert cs.subscribe(1001, "event", 10)
    assert cs.status()["state"] == await cs.tick() == "disabled"
    assert source.calls == []
    db.set_state("features", "cs", True)
    assert cs.unsubscribe(1001, "event", 10)
    assert cs.status()["state"] == await cs.tick() == "idle"
    assert not source.calls


async def test_group_rules_are_unique_scoped_and_unsubscribe_is_idempotent(data):
    cs, db, _, _ = data
    with pytest.raises(ValueError):
        cs.subscribe(999, "team", 101)
    with pytest.raises(ValueError):
        cs.subscribe(1001, "match", 101)
    assert cs.subscribe(1001, "team", 101)
    assert not cs.subscribe(1001, "team", 101)
    assert cs.subscribe(1002, "event", 10)
    assert [(item["kind"], item["source_id"]) for item in cs.subscriptions(1002)] == [("event", 10)]
    assert cs.unsubscribe(1002, "event", 10)
    assert not cs.unsubscribe(1002, "event", 10)
    db.set_state("access", "groups", [1002])
    assert not cs.subscriptions()


async def test_overtime_and_final_map_share_one_series_delivery_per_group_after_restarts(data):
    cs, db, source, clock = data
    publish(cs, db)
    assert cs.subscribe(1001, "event", 10)  # Match both, but send once per destination.
    assert cs.subscribe(1002, "event", 10)
    await cs.tick()
    assert not outbox(db)
    assert len(source.calls) == 3
    clock.advance(59)
    await cs.tick()
    assert len(source.calls) == 3
    clock.advance(1)
    one = game()
    two = game(2, (13, 7), name="Inferno")
    source.detail[MATCH_URL] = snapshot(one, game(2, (13, 11), name="Inferno", finished=False), score=(1, 0))
    await cs.tick()
    messages = outbox(db)
    assert len(messages) == 2
    assert all(r["message_format"] == "image_forward" and r["target_kind"] == "group" for r in messages)
    assert messages[0]["expires_at"] == START + 60 + DELIVERY_SECONDS
    for row in messages:
        report = cs.report_for_delivery(row)
        assert report["kind"] == "map" and report["series_score"] == [1, 0]
        assert [(item["number"], item["score"]) for item in report["maps"]] == [(1, [16, 13])]
        assert set(json.loads(row["body"])) == {"report_id"}

    clock.advance(60)
    source.detail[MATCH_URL] = snapshot(one, two, score=(2, 0))
    await cs.tick()
    assert len(outbox(db)) == 2  # Decider known, wait for series to finish explicitly.

    clock.advance(60)
    source.schedule = ()
    source.results = (candidate(state="finished", event_id=None, team_ids=(), start_at=None),)
    source.detail[MATCH_URL] = snapshot(one, two, game(3, None, name="Dust II", finished=False),
                                        state="finished", score=(2, 0), stats=STATS)
    restored = CsResults(cs.settings, db, source=source, clock=clock)
    await restored.tick()
    messages = outbox(db)
    assert len(messages) == 4
    for row in messages[-2:]:
        report = restored.report_for_delivery(row)
        assert report["kind"] == "series" and report["series_score"] == [2, 0]
        assert [item["number"] for item in report["maps"]] == [1, 2]
        assert report["series_players"][0]["rating"] == 1.23
    with closing(db.connect()) as conn:
        assert [tuple(row) for row in conn.execute("SELECT group_id,map_number FROM cs_deliveries "
                                                   "ORDER BY group_id,map_number")] == [(1001, 0), (1001, 1), (1001, 2),
                                                                                      (1002, 0), (1002, 1), (1002, 2)]
    clock.advance(600)
    await restored.tick()
    assert len(outbox(db)) == 4


async def test_initial_scan_skips_recent_finished_matches_and_completed_maps_of_live_matches(data):
    cs, db, source, clock = data
    publish(cs, db)
    source.schedule = (candidate(), candidate(2397619))
    source.results = (candidate(2397619, state="finished"),)
    source.detail[MATCH_URL] = snapshot(game(), score=(1, 0))
    await cs.tick()
    assert outbox(db) == []
    assert ("detail", OTHER_URL) not in source.calls
    clock.advance(60)
    source.detail[MATCH_URL] = snapshot(game(), game(2, (10, 13), name="Inferno"), score=(1, 1))
    await cs.tick()
    assert len(outbox(db)) == 1
    assert cs.report_for_delivery(outbox(db)[0])["maps"][0]["number"] == 2


async def test_out_of_order_or_inconsistent_terminal_scores_do_not_become_a_series(data):
    cs, db, source, clock = data
    publish(cs, db)
    await cs.tick()
    clock.advance(60)
    two = game(2, score=(13, 8), name="Inferno")
    source.detail[MATCH_URL] = snapshot(two, state="finished", score=(2, 0))
    await cs.tick()
    assert not outbox(db)
    clock.advance(60)
    source.detail[MATCH_URL] = snapshot(game(), two, state="finished", score=(2, 1))
    await cs.tick()
    assert not any(":series:group:" in row["dedupe_key"] for row in outbox(db))


@pytest.mark.parametrize("best_of", [1, 3])
async def test_score_only_after_three_minutes_and_never_creates_fake_stats(data, best_of):
    cs, db, source, clock = data
    publish(cs, db)
    source.detail[MATCH_URL] = snapshot(best_of=best_of)
    await cs.tick()
    first = game(stats=())
    state = "finished" if best_of == 1 else "live"
    source.detail[MATCH_URL] = snapshot(first, state=state, score=(1, 0), best_of=best_of)
    clock.advance(60)
    await cs.tick()
    clock.advance(120)
    await cs.tick()
    assert not outbox(db)
    clock.advance(60)
    await cs.tick()
    messages = outbox(db)
    assert len(messages) == 1
    report = cs.report_for_delivery(messages[0])
    assert report["kind"] == ("series" if best_of == 1 else "map")
    assert report["maps"][0]["score"] == [16, 13] and not report["maps"][0]["players"]
    assert not report["series_players"]


async def test_per_map_stats_have_source_identity_guard_and_are_persisted(data):
    cs, db, source, clock = data
    publish(cs, db)
    await cs.tick()
    clock.advance(60)
    source.stats = STATS
    source.detail[MATCH_URL] = snapshot(game(stats=(), stats_url=STATS_URL), score=(1, 0))
    await cs.tick()
    assert len(outbox(db)) == 1
    assert ("stats", STATS_URL, {"match_id": MATCH_ID, "team_ids": (101, 102), "score": (16, 13)}) in source.calls
    assert cs.report_for_delivery(outbox(db)[0])["maps"][0]["players"][0]["kills"] == 24
    clock.advance(60)
    await cs.tick()
    assert len([call for call in source.calls if call[0] == "stats"]) == 1


async def test_blocked_per_map_endpoint_still_reports_the_confirmed_score(data):
    cs, db, source, clock = data
    publish(cs, db)
    await cs.tick()
    clock.advance(60)
    source.stats_error = HltvError("blocked")
    source.detail[MATCH_URL] = snapshot(game(stats=(), stats_url=STATS_URL), score=(1, 0))
    assert await cs.tick() == "ready"
    assert not outbox(db)  # Score stored, the stats window is still open.
    clock.advance(180)
    assert await cs.tick() == "ready"
    messages = outbox(db)
    assert len(messages) == 1
    report = cs.report_for_delivery(messages[0])
    assert report["maps"][0]["score"] == [16, 13] and not report["maps"][0]["players"]


async def test_send_time_validation_prevents_cross_group_and_removed_subscription(data):
    cs, db, source, clock = data
    publish(cs, db)
    await cs.tick()
    clock.advance(60)
    source.detail[MATCH_URL] = snapshot(game(), score=(1, 0))
    await cs.tick()
    row = outbox(db)[0]
    assert cs.delivery_allowed(row)
    assert not cs.delivery_allowed({**row, "target_id": 1002})
    assert not cs.delivery_allowed({**row, "dedupe_key": row["dedupe_key"].replace(":map:1:", ":series:")})
    assert not cs.delivery_allowed({**row, "body": '{"report_id":true}'})
    cs.unsubscribe(1001, "team", 101)
    assert not cs.delivery_allowed(row)
    with pytest.raises(ValueError):
        cs.report_for_delivery(row)
    clock.advance(1)
    cs.subscribe(1001, "team", 101)
    assert not cs.delivery_allowed(row)
    cs.unsubscribe_group(1001)
    assert outbox(db)[0]["status"] == "cancelled"


@pytest.mark.parametrize("code,delay", [("blocked", 1800), ("rate_limited", 379)])
async def test_provider_errors_have_distinct_status_and_persisted_backoff(data, code, delay):
    cs, db, source, clock = data
    publish(cs, db)
    source.error = HltvError(code, retry_after=379 if code == "rate_limited" else None)
    assert await cs.tick() == code
    assert cs.status()["retry_at"] == START + delay
    assert cs.status()["state"] == code and cs.status()["last_success_at"] is None
    assert source.calls == [("schedule",)]
    restored = CsResults(cs.settings, db, source=source, clock=clock)
    clock.advance(delay - 1)
    assert await restored.tick() == code
    assert source.calls == [("schedule",)] and not outbox(db)
    clock.advance(1)
    source.error = None
    assert await restored.tick() == "ready"
    assert cs.status()["last_success_at"] == START + delay


async def test_one_failed_detail_does_not_starve_another_subscription_match(data):
    cs, db, source, _ = data
    publish(cs, db)
    source.schedule = (candidate(), candidate(2397619))
    source.detail = {MATCH_URL: HltvError("invalid"), OTHER_URL: snapshot(match_id=2397619)}
    assert await cs.tick() == "invalid_feed"
    assert ("detail", OTHER_URL) in source.calls


async def test_resuming_after_days_does_not_republish_old_watched_or_unseen_results(data):
    cs, db, source, clock = data
    publish(cs, db)
    await cs.tick()
    db.set_state("features", "cs", False)
    clock.advance(3 * 86400)
    assert await cs.tick() == "disabled"
    db.set_state("features", "cs", True)
    source.schedule = ()
    source.results = (candidate(state="finished", start_at=START),
                      candidate(2397619, state="finished", start_at=START + 3600))
    source.detail[MATCH_URL] = snapshot(game(), state="finished", score=(1, 0), stats=STATS)
    await CsResults(cs.settings, db, source=source, clock=clock).tick()
    assert source.calls.count(("detail", MATCH_URL)) == 1
    assert ("detail", OTHER_URL) not in source.calls
    assert not outbox(db)


async def test_chat_sees_only_recent_sent_bp_for_its_subscribed_group(data):
    from packages.core.chat import ConversationScope
    from packages.core.cs_memory import recent_deliveries

    cs, db, source, _ = data
    publish(cs, db)
    source.detail[MATCH_URL] = snapshot(state="upcoming", veto=("1. magic removed Inferno",))
    await cs.tick()
    row = next(item for item in outbox(db) if ":veto:" in item["dedupe_key"])
    scope = ConversationScope(cs.settings.bot_qq, "group", 1001)
    start = row["created_at"] - 1
    assert not recent_deliveries(cs, scope, start)
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='sent' WHERE id=?", (row["id"],))
    assert recent_deliveries(cs, scope, start) == [row["body"]]
    assert not recent_deliveries(cs, ConversationScope(scope.bot_id, "group", 1002), start)
    assert not recent_deliveries(cs, scope, start + 90)
    cs.unsubscribe(1001, "team", 101)
    assert not recent_deliveries(cs, scope, start)


async def test_stage_warmup_is_independent_of_delivery_and_survives_discovery(data):
    from dataclasses import replace
    from packages.core.cs_results import CHAT_STAGE_TTL

    cs, db, source, clock = data
    publish(cs, db)
    pending = candidate(state="upcoming", start_at=clock() + 86400)
    source.detail[MATCH_URL] = replace(snapshot(state="upcoming", best_of=5), stage="Grand final")
    cs._save_chat_schedule([pending], clock())
    assert not source.calls
    await cs.refresh_chat_stage()
    clock.advance(181)
    cs._save_chat_schedule([pending], clock())
    await CsResults(cs.settings, db, source=source, clock=clock).refresh_chat_stage()
    cache, = db.get_state("cs", "chat_schedule")["matches"]
    assert cache["stage"] == "Grand final" and cache["best_of"] == 5
    assert source.calls == [("detail", MATCH_URL)]
    clock.advance(CHAT_STAGE_TTL)
    cs._save_chat_schedule([pending], clock())
    await cs.refresh_chat_stage()
    assert len(source.calls) == 2
    with closing(db.connect()) as conn:
        assert not conn.execute("SELECT 1 FROM cs_watches").fetchone()
    assert not outbox(db)


@pytest.mark.parametrize("change", ["teams", "event", "revoke", "disable", "different_page", "started"])
async def test_stage_must_match_current_subscription_and_teams_after_download(data, change):
    from dataclasses import replace
    cs, db, source, clock = data
    publish(cs, db)
    row = candidate(state="upcoming", start_at=clock() + 7200)
    cs._save_chat_schedule([row], clock())

    async def fetch(url):
        if change == "teams":
            cs._save_chat_schedule([replace(row, team_ids=(101, 120))], clock())
        if change == "event":
            cs._save_chat_schedule([replace(row, event_id=40)], clock())
        if change == "revoke":
            cs.unsubscribe(1001, "team", 101)
        if change == "disable":
            db.set_state("features", "cs", False)
        return snapshot(state="live" if change == "started" else "upcoming",
                        match_id=23 if change == "different_page" else MATCH_ID)

    source.match = fetch
    await cs.refresh_chat_stage()
    saved, = db.get_state("cs", "chat_schedule")["matches"]
    assert not saved.get("stage") and not saved.get("best_of")
    assert not outbox(db)


async def test_stage_warmup_skips_stale_and_distant_matches_respects_provider_backoff(data):
    cs, db, source, clock = data
    publish(cs, db)
    pending = candidate(state="upcoming", start_at=clock() + 85000)
    cs._save_chat_schedule([pending], clock())
    clock.advance(600)
    await cs.refresh_chat_stage()
    cs._save_chat_schedule([candidate(state="upcoming", start_at=clock() + 86400 * 3)], clock())
    await cs.refresh_chat_stage()
    cs._save_chat_schedule([pending], clock())
    db.set_state("cs", "polling", {"retry_at": clock() + 60})
    await cs.refresh_chat_stage()
    assert not source.calls
    clock.advance(61)
    source.detail[MATCH_URL] = HltvError("rate_limited", retry_after=350)
    await cs.refresh_chat_stage()
    clock.advance(90)
    await cs.refresh_chat_stage()
    assert len(source.calls) == 1
    assert db.get_state("cs", "stage_retry") > clock()


@pytest.mark.parametrize("broken", ["not-json", "null", '{"matches":[{"match_id": [], "stage_until": "?"}]}'])
async def test_discovery_rebuilds_bad_stage_cache_without_affecting_score_poll(data, broken):
    cs, db, source, clock = data
    publish(cs, db)
    with db.transaction() as conn:
        conn.execute("INSERT OR REPLACE INTO state VALUES ('cs', 'chat_schedule', ?)", (broken,))
    source.schedule = [candidate(state="upcoming", start_at=clock()+3600)]
    assert await cs.tick() == "ready"
    row, = db.get_state("cs", "chat_schedule")["matches"]
    assert row["match_id"] == MATCH_ID and "stage" not in row
    assert not outbox(db)
