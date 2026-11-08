import asyncio
import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import pytest

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.worker import failure_notice, http_failure_details, run_worker
from services.steam_notifier import SteamService
from services.steam_notifier.catalog import SteamRateLimitWait, retry_after_seconds

PATH = "/stats/most-popular/v1"


@pytest.fixture
def setup(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, owner_qq=900, bot_qq=800, itad_api_key="test-secret")
    return settings, Database(settings.database_path)


async def test_transient_monitor_failure_is_retried_before_a_tick_fails(setup):
    settings, db = setup
    calls = []

    def response(request):
        calls.append(request)
        return httpx.Response(503 if len(calls) == 1 else 200, json=[], headers={"Retry-After": "0"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        service = SteamService(settings, db, client)
        assert await service._request(client, "GET", PATH) == []
    assert len(calls) == 2


async def test_persistent_failure_stops_after_three_attempts_and_retains_snapshot(setup):
    settings, db = setup
    count = 0

    def response(request):
        nonlocal count
        count += 1
        return httpx.Response(503, headers={"Retry-After": "0"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        service = SteamService(settings, db, client)
        with db.transaction() as conn:
            conn.execute("INSERT INTO steam_meta VALUES('last_refresh','100')")
        with pytest.raises(httpx.HTTPStatusError) as failed:
            await service.tick()
    assert count == 3
    assert http_failure_details(failed.value) == {"http_status": 503, "endpoint": PATH}
    with db.transaction() as conn:
        assert conn.execute("SELECT value FROM steam_meta WHERE key='last_refresh'").fetchone()[0] == "100"


@pytest.mark.parametrize("status", [400, 401, 403, 404])
async def test_permanent_http_errors_are_not_retried(setup, status):
    settings, db = setup
    calls = []

    def response(request):
        calls.append(request)
        return httpx.Response(status)

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        service = SteamService(settings, db, client)
        with pytest.raises(httpx.HTTPStatusError):
            await service._request(client, "GET", PATH)
    assert len(calls) == 1


async def test_itad_cooldown_is_shared_and_does_not_block_steam_store_requests(setup):
    settings, db = setup
    requests = []

    def response(request):
        requests.append(request)
        if request.url.host == "api.isthereanydeal.com":
            return httpx.Response(429, headers={"Retry-After": "120"})
        assert "ITAD-API-Key" not in request.headers
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        first = SteamService(settings, db, client)
        with pytest.raises(httpx.HTTPStatusError):
            await first._request(client, "GET", PATH)
        second = SteamService(settings, Database(db.path), client)
        with pytest.raises(SteamRateLimitWait) as cooling:
            await second._request(client, "GET", PATH)
        assert len(requests) == 1
        assert http_failure_details(cooling.value)["http_status"] == 429
        assert await second.queries.catalog.request("https://store.steampowered.com/test") == {"ok": True}
        assert len(requests) == 2


async def test_monitor_request_slot_outlives_its_network_timeout(setup):
    settings, db = setup

    def response(request):
        lease = db.get_state("steam_query_lease", "http:0")
        assert lease["until"] - time.time() > 33
        assert request.extensions["timeout"]["read"] == 30
        return httpx.Response(200, json=[])

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        await SteamService(settings, db, client)._request(client, "GET", PATH)


async def test_intro_requests_also_record_shared_itad_cooldown(setup):
    settings, db = setup
    calls = []

    def response(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "90"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        service = SteamService(settings, db, client)
        with pytest.raises(httpx.HTTPStatusError):
            await service.intros._json(client, "https://api.isthereanydeal.com/games/info/v2",
                                       {"id": "test-game"}, authenticated=True)
        with pytest.raises(SteamRateLimitWait):
            await service._request(client, "GET", PATH)
    assert len(calls) == 1


@pytest.mark.parametrize("header,expected", [("0", 0), ("-2", 0), ("2.5", 2.5), ("NaN", 1), ("bad", 1)])
def test_retry_after_numeric_and_invalid_values(header, expected):
    response = httpx.Response(429, headers={"Retry-After": header})
    assert retry_after_seconds(response) == expected


def test_retry_after_http_date():
    now = datetime(2026, 11, 8, 12, tzinfo=UTC)
    response = httpx.Response(429, headers={"Retry-After": format_datetime(now + timedelta(seconds=45), usegmt=True)})
    assert retry_after_seconds(response, now=now.timestamp()) == 45


@pytest.mark.parametrize("status,words", [(401, "认证失败"), (403, "拒绝访问"), (429, "限流"), (503, "上游服务")])
def test_failure_messages_identify_the_kind_of_http_failure_without_credentials(status, words):
    request = httpx.Request("GET", "https://api.isthereanydeal.com" + PATH + "?key=must-not-appear")
    error = httpx.HTTPStatusError("private response text", request=request, response=httpx.Response(status, request=request))
    details = http_failure_details(error)
    message = failure_notice("steam", type(error).__name__, details)
    assert words in message and str(status) in message and PATH in message
    assert "must-not-appear" not in message and "private response text" not in message


def test_untrusted_or_sensitive_endpoint_paths_are_not_copied_to_logs():
    request = httpx.Request("GET", "https://other.example/token-secret-value")
    error = httpx.HTTPStatusError("secret", request=request, response=httpx.Response(503, request=request))
    assert http_failure_details(error) == {"http_status": 503}


async def test_worker_records_http_details_and_clears_them_after_recovery(setup, monkeypatch):
    settings, db = setup
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "add_signal_handler", lambda *args: None)
    count = 0
    request = httpx.Request("GET", "https://api.isthereanydeal.com" + PATH)

    async def tick():
        nonlocal count
        count += 1
        if count <= 3:
            raise httpx.HTTPStatusError("not logged", request=request, response=httpx.Response(503, request=request))
        if count == 4:
            return "ok"
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_worker("steam", tick, 0, settings, db)
    assert db.get_state("health", "steam")["status"] == "ok"
    assert "http_status" not in db.get_state("health", "steam")
    with db.transaction() as conn:
        notices = conn.execute("SELECT body FROM outbox WHERE dedupe_key LIKE 'health:steam:%'").fetchall()
    assert len(notices) == 1 and "HTTP 503" in notices[0][0]
