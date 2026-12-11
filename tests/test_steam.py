import asyncio
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from packages.core.config import Settings
from packages.core.db import Database
from services.steam_notifier import SteamService, classify_price

NOW = datetime(2026, 11, 1, 11, 0, tzinfo=UTC)  # 19:00 UTC+8


def price(amount, currency="CNY"):
    return {"amount": amount / 100, "amountInt": amount, "currency": currency}


class FixtureAPI:
    def __init__(self):
        self.current = 10000
        self.low = 10000
        self.currency = "CNY"
        self.shop = 61
        self.game_type = "game"
        self.active = True
        self.calls = []

    def __call__(self, request):
        if request.url.host == "store.steampowered.com":
            assert "ITAD-API-Key" not in request.headers
            return httpx.Response(200, json={"123": {"success": True, "data": {
                "steam_appid": 123, "short_description": "探索世界、体验故事的动作游戏。", "genres": [], "categories": [],
            }}})
        if request.url.path == "/games/info/v2":
            assert request.headers["ITAD-API-Key"] == "test-key"
            return httpx.Response(200, json={"id": "game-1", "appid": 123, "tags": ["动作"]})
        self.calls.append(request)
        assert request.headers["ITAD-API-Key"] == "test-key"
        assert request.headers["User-Agent"] == "myllm-qqbot/0.1"
        if request.url.path == "/stats/most-popular/v1":
            return httpx.Response(200, json=[
                {"id": "game-1", "title": "测试热门游戏", "slug": "test-game", "position": 1, "type": self.game_type, "count": 42}
            ])
        assert request.method == "POST"
        assert request.url.params["country"] == "CN"
        assert request.url.params["shops"] == "61"
        if request.url.path == "/games/storelow/v2":
            return httpx.Response(200, json=[{"id": "game-1", "lows": [] if self.low is None else [
                {"shop": {"id": self.shop}, "price": price(self.low, self.currency)}
            ]}])
        if request.url.path == "/games/prices/v3":
            return httpx.Response(200, json=[{
                "id": "game-1",
                # All-shop history deliberately differs from Steam history.
                "historyLow": {"all": price(1)},
                "deals": [] if not self.active else [{
                    "shop": {"id": self.shop}, "price": price(self.current, self.currency),
                    "regular": price(20000, self.currency), "cut": 50,
                    "voucher": None, "storeLow": price(1), "flag": "N",
                    "expiry": None, "url": "https://isthereanydeal.com/link/steam-game/",
                }],
            }])
        raise AssertionError(request.url)


@pytest.fixture
def setup(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, owner_qq=123456, itad_api_key="test-key",
                        steam_auto_push=True)
    db = Database(settings.database_path)
    return settings, db, FixtureAPI()


def outbox(db):
    with db.transaction() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM outbox ORDER BY id")]


def run(service, now=NOW):
    return asyncio.run(service.tick(now))


def test_bootstrap_equal_low_then_new_record_and_restart_deduplication(setup):
    settings, db, api = setup
    client = httpx.AsyncClient(transport=httpx.MockTransport(api))
    service = SteamService(settings, db, client)
    assert run(service) == "ok"
    rows = service.cached(now=NOW)
    assert rows[0]["status"] == "historical_low"
    assert rows[0]["historical_low"] == 10000  # no all-shop/flag confusion
    assert len(outbox(db)) == 1  # daily digest, no startup new-low alert
    api.current = api.low = 8000  # provider already includes current record
    run(service, NOW + timedelta(hours=1))
    assert service.cached(now=NOW + timedelta(hours=1))[0]["status"] == "new_low"
    assert len(outbox(db)) == 2
    assert "¥80.00" in outbox(db)[1]["body"]
    assert "新史低" in outbox(db)[1]["body"]
    assert service.cached(now=NOW + timedelta(hours=1))[0]["historical_low"] == 8000
    restarted = SteamService(settings, Database(settings.database_path), client)
    run(restarted, NOW + timedelta(hours=2))
    assert len(outbox(db)) == 2


def test_provider_revises_history_below_candidate_not_a_new_record(setup):
    settings, db, api = setup
    service = SteamService(settings, db, httpx.AsyncClient(transport=httpx.MockTransport(api)))
    run(service)
    api.current = 8000
    api.low = 5000
    run(service, NOW + timedelta(hours=1))
    row = service.cached(now=NOW + timedelta(hours=1))[0]
    assert row["status"] == "discount"
    assert row["historical_low"] == 5000
    assert len(outbox(db)) == 1


def test_missing_history_first_observation_never_invents_record(setup):
    settings, db, api = setup
    api.low = None
    service = SteamService(settings, db, httpx.AsyncClient(transport=httpx.MockTransport(api)))
    run(service)
    assert service.cached(now=NOW)[0]["status"] == "unknown"
    assert "历史数据不足" in outbox(db)[0]["body"]
    api.low = 10000
    run(service, NOW + timedelta(hours=1))
    assert service.cached(now=NOW + timedelta(hours=1))[0]["status"] == "historical_low"
    assert len(outbox(db)) == 1


@pytest.mark.parametrize("field,value", [("currency", "USD"), ("shop", 35), ("game_type", "dlc"), ("game_type", "package")])
def test_excludes_wrong_currency_shop_and_non_game(setup, field, value):
    settings, db, api = setup
    setattr(api, field, value)
    service = SteamService(settings, db, httpx.AsyncClient(transport=httpx.MockTransport(api)))
    run(service)
    assert service.cached(now=NOW) == []
    assert outbox(db) == []


def test_expired_or_missing_current_price_cannot_leak_stale_cache(setup):
    settings, db, api = setup
    service = SteamService(settings, db, httpx.AsyncClient(transport=httpx.MockTransport(api)))
    run(service)
    assert service.cached(now=NOW + timedelta(hours=3)) == []
    api.active = False
    run(service, NOW + timedelta(hours=1))
    assert service.cached(now=NOW + timedelta(hours=1)) == []


def test_subscriptions_default_owner_and_single_daily_digest(setup):
    settings, db, api = setup
    service = SteamService(settings, db, httpx.AsyncClient(transport=httpx.MockTransport(api)))
    service.subscribe("group", 998877)
    service.subscribe("group", 998877)
    service.subscribe("private", settings.owner_qq)
    with pytest.raises(ValueError):
        service.subscribe("private", 888888)
    run(service)
    assert {(row["target_kind"], row["target_id"]) for row in outbox(db)} == {("private", 123456), ("group", 998877)}
    run(service, NOW + timedelta(minutes=30))
    assert len(outbox(db)) == 2
    service.unsubscribe("group", 998877)
    assert service.subscriptions() == [{"target_kind": "private", "target_id": 123456}]
    run(service, NOW + timedelta(days=1))
    assert len(outbox(db)) == 3


def test_disabled_and_missing_configuration_do_not_call_provider(setup):
    settings, db, api = setup
    settings.itad_api_key = ""
    service = SteamService(settings, db, httpx.AsyncClient(transport=httpx.MockTransport(api)))
    assert run(service) == "awaiting_configuration"
    db.set_state("features", "steam", False)
    assert run(service) == "disabled"
    assert api.calls == []


def test_exact_cents_and_classification_boundaries():
    assert classify_price(10, 10, 10) == ("historical_low", 10)
    assert classify_price(9, 10, 9) == ("new_low", 9)
    assert classify_price(9, 10, 8) == ("discount", 8)
    assert classify_price(9, None, 9, bootstrap=True) == ("historical_low", 9)
    assert classify_price(9, None, None) == ("unknown", None)


def test_daily_digest_uses_minute_schedule_independent_of_hourly_refresh(setup):
    settings, db, api = setup
    service = SteamService(settings, db, httpx.AsyncClient(transport=httpx.MockTransport(api)))
    startup = NOW - timedelta(minutes=30)  # 18:30, so next price refresh is 19:30
    run(service, startup)
    assert len(api.calls) == 3
    assert outbox(db) == []
    run(service, NOW - timedelta(minutes=1))
    assert len(api.calls) == 3
    assert outbox(db) == []
    # A restart must preserve the successful refresh timestamp, too.
    service = SteamService(settings, Database(settings.database_path), service.client)
    run(service, NOW)  # 19:00 sends the fresh cached digest without any API call
    assert len(api.calls) == 3
    assert len(outbox(db)) == 1
    assert outbox(db)[0]["dedupe_key"].startswith("steam:digest:")
    run(service, NOW + timedelta(minutes=1))
    run(service, NOW + timedelta(minutes=29))
    assert len(api.calls) == 3
    assert len(outbox(db)) == 1
    run(service, NOW + timedelta(minutes=30))  # 19:30 resumes the hourly API refresh
    assert len(api.calls) == 6
    assert len(outbox(db)) == 1


def test_failed_refresh_can_send_fresh_digest_but_still_raises_for_worker_health(setup):
    settings, db, api = setup
    failing = False

    def transport(req):
        if failing:
            return httpx.Response(503)
        return api(req)

    service = SteamService(settings, db, httpx.AsyncClient(transport=httpx.MockTransport(transport)))
    run(service, NOW - timedelta(hours=1))
    assert outbox(db) == []
    failing = True
    with pytest.raises(httpx.HTTPStatusError):
        run(service, NOW)
    assert len(outbox(db)) == 1  # 18:00 price data is still fresh at 19:00
    with db.transaction() as conn:
        last_refresh = float(conn.execute("SELECT value FROM steam_meta WHERE key='last_refresh'").fetchone()[0])
    assert last_refresh == (NOW - timedelta(hours=1)).timestamp()
    with pytest.raises(httpx.HTTPStatusError):
        run(service, NOW + timedelta(minutes=1))
    assert len(outbox(db)) == 1


def test_failed_refresh_never_sends_stale_cached_digest(setup):
    settings, db, api = setup
    service = SteamService(settings, db, httpx.AsyncClient(transport=httpx.MockTransport(api)))
    run(service, NOW - timedelta(hours=3))
    service.client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(503)))
    with pytest.raises(httpx.HTTPStatusError):
        run(service, NOW)
    assert outbox(db) == []


def test_scheduled_pushes_stay_off_until_queried(tmp_path):
    # Scheduled bulletins are opt-in, so a fresh deployment never posts on its own.
    settings = Settings(_env_file=None, data_dir=tmp_path, owner_qq=123456, itad_api_key="test-key")
    assert settings.steam_auto_push is False
    db, api = Database(settings.database_path), FixtureAPI()
    service = SteamService(settings, db, httpx.AsyncClient(transport=httpx.MockTransport(api)))
    assert run(service) == "ok"  # 19:00 digest hour passes without enqueueing anything
    api.current = api.low = 8000
    run(service, NOW + timedelta(hours=1))  # a brand-new record is still not pushed
    assert outbox(db) == []
    rows = service.cached(now=NOW + timedelta(hours=1))
    assert rows and rows[0]["status"] == "new_low"
    assert "¥80.00" in service.query_text(rows=rows)


def test_provider_cooldown_defers_without_changing_snapshot_then_resumes(setup, caplog):
    settings, db, api = setup
    now = [NOW.timestamp()]
    attempts = []

    def transport(req):
        if req.url.path == "/stats/most-popular/v1":
            attempts.append(req.url.path)
            if len(attempts) == 2:
                return httpx.Response(429, headers={"Retry-After": "175"})
        return api(req)

    service = SteamService(settings, db, httpx.AsyncClient(transport=httpx.MockTransport(transport)))
    service.queries.catalog.clock = lambda: now[0]
    assert run(service) == "ok"
    now[0] += 3600
    assert run(service, datetime.fromtimestamp(now[0], UTC)) == "rate_limited"
    assert db.get_state("steam_provider", "itad_retry_until") == now[0] + 175
    assert "retry_after_seconds=175.0" in caplog.text
    now[0] += 60
    assert run(service, datetime.fromtimestamp(now[0], UTC)) == "rate_limited"
    assert len(attempts) == 2
    with db.transaction() as conn:
        assert float(conn.execute("SELECT value FROM steam_meta WHERE key='last_refresh'").fetchone()[0]) == NOW.timestamp()
    now[0] += 115
    completed = datetime.fromtimestamp(now[0], UTC)
    with caplog.at_level("INFO", logger="steam"):
        assert run(service, completed) == "ok"
    assert len(attempts) == 3
    assert f"Steam poll completed ranked=1 priced=1 checked_at={completed.isoformat()}" in caplog.text
    with db.transaction() as conn:
        assert float(conn.execute("SELECT value FROM steam_meta WHERE key='last_refresh'").fetchone()[0]) == now[0]


async def test_daemon_warm_is_store_only_and_rotates_bounded_batches(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, owner_qq=1, bot_qq=2, itad_api_key="test-key")
    db = Database(settings.database_path)
    details = []
    expected = {"deals": set(range(101, 121)), "new": set(range(201, 221))}

    def transport(req):
        assert req.url.host == "store.steampowered.com"
        assert "ITAD-API-Key" not in req.headers
        appid = int(req.url.params["appids"])
        details.append(appid)
        return httpx.Response(200, json={str(appid): {"success": True, "data": {
            "steam_appid": appid, "type": "game", "name": "Test",
        }}})

    async def candidates(mode):
        start = 101 if mode == "deals" else 201
        return [{"appid": appid} for appid in range(start, start + 21)]

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        service = SteamService(settings, db, client)
        service.queries.catalog.candidates = candidates
        db.set_state("steam_provider", "itad_retry_until", datetime.now(UTC).timestamp() + 300)
        assert await service.queries.warm() == "ok"
        assert len(details) == 40 and set(details) == expected["deals"] | expected["new"]
        assert [db.get_state("steam_query_warm", mode) for mode in ("deals", "new")] == [20, 20]
        details.clear()
        assert await service.queries.warm() == "ok"
        assert details == [121, 221]
        assert [db.get_state("steam_query_warm", mode) for mode in ("deals", "new")] == [0, 0]
        assert db.get_state("health", "steam_catalog")["status"] == "ok"
