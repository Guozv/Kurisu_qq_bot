import asyncio
import json
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest

from apps.qqbot.router import Request, Router
from packages.core.chat import ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from services.steam_notifier import SteamService
from services.steam_notifier.catalog import QueryCache, SteamCatalog, SteamDataError, release_date, review_summary
from services.steam_notifier.queries import (
    SteamQueries, SteamQuery, parse_query, recommendation_score, selector_appid, wilson,
)

NOW = datetime(2026, 11, 5, 8, tzinfo=UTC).timestamp()
PRIVATE = ConversationScope(800, "private", 900)
GROUP = ConversationScope(800, "group", 100)


def detail(appid, **updates):
    return {"steam_appid": appid, "type": "game", "name": f"测试游戏{appid}",
            "short_description": "探索地图、体验剧情的角色扮演游戏。", "is_free": False,
            "price_overview": {"currency": "CNY", "initial": 2000, "final": 1000, "discount_percent": 50},
            "genres": [{"id": "3", "description": "角色扮演"}],
            "categories": [{"id": 2, "description": "单人"}, {"id": 38, "description": "在线合作"}],
            "supported_languages": "简体中文<strong>*</strong>、英语",
            "release_date": {"coming_soon": False, "date": "2026 年 10 月 28 日"}, **updates}


class StoreAPI:
    def __init__(self):
        self.games = {101: detail(101), 102: detail(102), 103: detail(103, type="dlc")}
        self.reviews = {101: (900, 1000), 102: (800, 1000), 103: (900, 1000)}
        self.lows = {101: 1000, 102: 500}
        self.low_at = "2026-10-01T08:00:00Z"
        self.candidates = [101, 102, 103]
        self.unmapped = set()
        self.low_currency = "CNY"
        self.low_shop = 61
        self.calls = []
        self.error = None

    def __call__(self, request):
        self.calls.append(request)
        if self.error:
            return httpx.Response(self.error, json={})
        if request.url.host == "store.steampowered.com":
            assert "itad-api-key" not in request.headers and "authorization" not in request.headers
            if request.url.path == "/api/appdetails":
                appid = int(request.url.params["appids"])
                return httpx.Response(200, json={str(appid): {"success": appid in self.games, "data": self.games.get(appid)}})
            if request.url.path.startswith("/appreviews/"):
                appid = int(request.url.path.rsplit("/", 1)[-1])
                positive, total = self.reviews.get(appid, (0, 0))
                return httpx.Response(200, json={"success": 1, "query_summary": {
                    "total_positive": positive, "total_reviews": total}})
            if request.url.path == "/api/storesearch/":
                return httpx.Response(200, json={"items": [
                    {"id": appid, "type": "app", "name": f"Game {appid}" if request.url.params["l"] == "english" else game["name"]}
                    for appid, game in self.games.items()]})
            if request.url.path == "/search/results/":
                start = int(request.url.params["start"])
                # Deliberately return a different count than the requested page size.
                ids = self.candidates[start:start + 2]
                html = "".join(f'<a class="search_result_row" data-ds-appid="{appid}"><span class="title">游戏</span></a>' for appid in ids)
                return httpx.Response(200, json={"success": 1, "results_html": html,
                                                "total_count": len(self.candidates), "start": start})
            raise AssertionError(request.url.path)
        assert request.headers["itad-api-key"] == "test-key"
        if request.url.path == "/games/lookup/v1":
            appid = int(request.url.params["appid"])
            if appid in self.unmapped:
                return httpx.Response(200, json={"found": False, "game": None})
            return httpx.Response(200, json={"found": True, "game": {"id": f"game-{appid}", "type": "game"}})
        if request.url.path == "/games/info/v2":
            identifier = request.url.params["id"]
            appid = int(identifier.rsplit("-", 1)[-1])
            return httpx.Response(200, json={"id": identifier, "appid": appid, "type": "game",
                                            "title": f"Game {appid}", "reviews": [],
                                            "urls": {"game": f"https://isthereanydeal.com/game/game-{appid}/info/"}})
        if request.url.path == "/games/storelow/v2":
            assert request.method == "POST" and request.url.params["country"] == "CN" and request.url.params["shops"] == "61"
            rows = []
            for identifier in json.loads(request.content):
                appid = int(identifier.rsplit("-", 1)[-1])
                amount = self.lows.get(appid)
                lows = [] if amount is None else [{"shop": {"id": self.low_shop},
                                                  "price": {"amountInt": amount, "amount": amount / 100, "currency": self.low_currency},
                                                  "timestamp": self.low_at}]
                rows.append({"id": identifier, "lows": lows})
            return httpx.Response(200, json=rows)
        raise AssertionError(request.url.path)


@pytest.fixture
def world(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
                        allowed_groups="100,200", itad_api_key="test-key")
    database = Database(settings.database_path)
    api = StoreAPI()
    client = httpx.AsyncClient(transport=httpx.MockTransport(api), headers={"Authorization": "must-not-leak"})
    service = SteamService(settings, database, client)
    clock = [NOW]
    service.queries = SteamQueries(settings, database, service.intros, client, clock=lambda: clock[0])
    service.intros.request_gate = service.queries.catalog.http_slot
    return settings, database, api, service, clock


@pytest.mark.parametrize("argument,mode,selector", [
    ("", "deals", ""), ("查询", "deals", ""), ("优惠", "deals", ""), ("新游", "new", ""),
    ("史低", "low", ""), ("史低 101", "lookup", "101"), ("测试游戏101", "lookup", "测试游戏101"),
    ("查询 游戏 名", "lookup", "游戏 名"), ("https://store.steampowered.com/app/101/", "lookup", "https://store.steampowered.com/app/101/"),
])
def test_command_modes_and_legacy_aliases(argument, mode, selector):
    query = parse_query(PRIVATE, 900, argument)
    assert (query.mode, query.selector) == (mode, selector)


def test_filters_are_explicit_and_scoped():
    query = parse_query(GROUP, 901, "优惠 预算100.50 类型RPG 单人 联机 中文 页2")
    assert query.scope == GROUP and query.user_id == 901 and query.page == 2
    assert query.filters.budget == 10050 and query.filters.genre == "3"
    assert query.filters.single and query.filters.online and query.filters.chinese


@pytest.mark.parametrize("argument", ["优惠 预算-1", "新游 页0", "优惠 页21", "优惠 类型不存在", "优惠 随便推荐"])
def test_invalid_filters_are_reported(argument):
    with pytest.raises(ValueError):
        parse_query(PRIVATE, 900, argument)


@pytest.mark.parametrize("value,expected", [("101", 101), ("https://store.steampowered.com/app/101/name/?a=1", 101),
                                           ("https://store.steampowered.com/agecheck/app/101/", 101), ("游戏", None)])
def test_appid_and_store_urls(value, expected):
    assert selector_appid(value) == expected


@pytest.mark.parametrize("value", ["0", "-1", "12345678901234", "https://evil.test/app/101", "https://store.steampowered.com/bundle/101/",
                                    "https://user@store.steampowered.com/app/101/", "https://store.steampowered.com:5700/app/101/"])
def test_invalid_and_non_store_selectors_never_get_fetched(value):
    with pytest.raises(ValueError):
        selector_appid(value)


@pytest.mark.parametrize("selector", ["101", "测试游戏101", "Game 101", "https://store.steampowered.com/app/101/"])
async def test_full_price_lookup_ignores_popular_pool_and_discount_gate(world, selector):
    _, db, api, service, _ = world
    api.games[101]["price_overview"].update(final=2000, discount_percent=0)
    with db.transaction() as conn:
        conn.execute("INSERT INTO steam_prices VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     ("unrelated", "旧缓存", "old", 1, "CN", "CNY", 500, 1000, 50, 500, "historical_low",
                      "https://store.steampowered.com/app/999/", None, NOW, 1))
        conn.execute("INSERT INTO steam_meta VALUES('last_refresh','unchanged')")
    result = await service.queries.query(parse_query(PRIVATE, 900, selector))
    assert result.games[0]["price"] == 2000 and result.games[0]["discount"] == 0
    assert "未打折" in result.text() and "¥10.00" in result.text() and "距史低 ¥10.00" in result.text()
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM steam_prices WHERE active=1").fetchone()[0] == 1
        assert conn.execute("SELECT value FROM steam_meta WHERE key='last_refresh'").fetchone()[0] == "unchanged"
        assert conn.execute("SELECT count(*) FROM steam_alerts").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0


async def test_ambiguous_names_offer_canonical_appid_choices(world):
    _, _, _, service, _ = world
    result = await service.queries.query(parse_query(PRIVATE, 900, "游戏"))
    assert not result.games and "#steam 史低 101" in result.message and "#steam 史低 102" in result.message
    assert "103" not in result.message


async def test_unmapped_game_still_has_steam_current_price(world):
    _, _, api, service, _ = world
    api.unmapped.add(101)
    result = await service.queries.query(parse_query(PRIVATE, 900, "101"))
    assert result.games[0]["price"] == 1000 and result.games[0]["historical_low"] is None
    assert "历史数据不足" in result.text()


async def test_bootstrap_then_new_low_and_restored_baseline(world):
    settings, db, api, service, clock = world
    first = await service.queries.query(parse_query(PRIVATE, 900, "101"))
    assert first.games[0]["status"] == "historical_low"
    clock[0] += 301
    api.games[101]["price_overview"]["final"] = 800
    api.lows[101] = 800
    api.low_at = datetime.fromtimestamp(clock[0], UTC).isoformat()
    restarted = SteamService(settings, db, service.client)
    restarted.queries = SteamQueries(settings, db, restarted.intros, service.client, clock=lambda: clock[0])
    second = await restarted.queries.query(parse_query(PRIVATE, 900, "101"))
    assert second.games[0]["status"] == "new_low" and second.games[0]["historical_low"] == 800
    assert second.games[0]["historical_low_at"] == api.low_at


async def test_revised_older_history_is_not_mistaken_for_a_new_record(world):
    _, _, api, service, clock = world
    await service.queries.query(parse_query(PRIVATE, 900, "101"))
    clock[0] += 301
    api.games[101]["price_overview"]["final"] = 800
    api.lows[101] = 800
    result = await service.queries.query(parse_query(PRIVATE, 900, "101"))
    assert result.games[0]["status"] == "historical_low"


@pytest.mark.parametrize("currency,shop", [("USD", 61), ("CNY", 35)])
async def test_history_from_wrong_currency_or_shop_is_rejected(world, currency, shop):
    _, _, api, service, _ = world
    api.low_currency, api.low_shop = currency, shop
    result = await service.queries.query(parse_query(PRIVATE, 900, "101"))
    assert result.games[0]["historical_low"] is None


async def test_wrong_current_currency_is_not_converted_or_recommended(world):
    _, _, api, service, _ = world
    api.games[101]["price_overview"]["currency"] = "USD"
    result = await service.queries.query(parse_query(PRIVATE, 900, "101"))
    assert result.games[0]["price"] is None and "暂无" in result.text()
    recommended = await service.queries.query(parse_query(PRIVATE, 900, "优惠"))
    assert all(game["appid"] != 101 for game in recommended.games)


async def test_permanent_free_game_and_zero_price_offer(world):
    _, _, api, service, clock = world
    api.games[101]["is_free"] = True
    api.games[101].pop("price_overview")
    free = await service.queries.query(parse_query(PRIVATE, 900, "101"))
    assert free.games[0]["status"] == "free" and "当前免费" in free.text()
    clock[0] += 301
    api.games[101]["is_free"] = False
    api.games[101]["price_overview"] = {"currency": "CNY", "initial": 2000, "final": 0, "discount_percent": 100}
    offer = await service.queries.query(parse_query(PRIVATE, 900, "101"))
    assert offer.games[0]["price"] == 0 and "¥0.00" in offer.text()


async def test_discount_and_new_release_filters_are_distinct(world):
    _, _, api, service, _ = world
    api.games[101]["price_overview"].update(final=1900, discount_percent=5)
    api.games[102]["release_date"]["date"] = "2026 年 10 月 1 日"
    deals = await service.queries.query(parse_query(PRIVATE, 900, "优惠"))
    new = await service.queries.query(parse_query(PRIVATE, 900, "新游"))
    assert [game["appid"] for game in deals.games] == [102]
    assert [game["appid"] for game in new.games] == [101]
    assert not any(game["appid"] == 103 for game in deals.games + new.games)


@pytest.mark.parametrize("days,eligible", [(0, True), (29, True), (30, False), (-1, False)])
async def test_release_date_boundary_and_future_titles(world, days, eligible):
    _, _, api, service, _ = world
    api.candidates = [101]
    release = datetime.fromtimestamp(NOW, UTC).date() - timedelta(days=days)
    api.games[101]["release_date"]["date"] = release.isoformat()
    result = await service.queries.query(parse_query(PRIVATE, 900, "新游"))
    assert bool(result.games) is eligible


async def test_small_review_samples_and_coming_soon_are_excluded(world):
    _, _, api, service, _ = world
    api.reviews[101] = (19, 19)
    api.games[102]["release_date"]["coming_soon"] = True
    result = await service.queries.query(parse_query(PRIVATE, 900, "新游"))
    assert result.games == [] and "暂无符合" in result.message


async def test_recommendation_filters_and_actual_page_offsets(world):
    _, _, api, service, _ = world
    api.games[102]["supported_languages"] = "英语"
    result = await service.queries.query(parse_query(PRIVATE, 900, "优惠 预算15 类型RPG 单人 联机 中文"))
    assert [game["appid"] for game in result.games] == [101]
    starts = [int(req.url.params["start"]) for req in api.calls if req.url.path == "/search/results/"]
    assert starts == [0, 2]


async def test_pagination_and_early_access_labels(world):
    _, _, api, service, _ = world
    api.candidates = list(range(200, 212))
    for appid in api.candidates:
        api.games[appid] = detail(appid)
        api.reviews[appid] = (900, 1000)
        api.lows[appid] = 1000
    api.games[200]["genres"].append({"id": "70", "description": "抢先体验"})
    first = await service.queries.query(parse_query(PRIVATE, 900, "优惠"))
    second = await service.queries.query(parse_query(PRIVATE, 900, "优惠 页2"))
    assert first.pages == second.pages == 2 and len(first.games) == 10 and len(second.games) == 2
    assert "抢先体验" in first.text()
    assert not {game["appid"] for game in first.games}.intersection(game["appid"] for game in second.games)


async def test_partial_query_returns_verified_games_and_releases_cancelled_work(world):
    settings, db, api, service, clock = world

    async def respond(request):
        if request.url.path == "/api/appdetails" and request.url.params["appids"] == "102":
            await asyncio.sleep(5)
        return api(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        queries = SteamQueries(settings.model_copy(update={"steam_query_timeout": 0.7}), db,
                               service.intros, client, clock=lambda: clock[0])
        result = await queries.query(parse_query(PRIVATE, 900, "优惠"))
    assert [game["appid"] for game in result.games] == [101]
    assert result.notices
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM state WHERE namespace='steam_query_lease'").fetchone()[0] == 0


async def test_recommendation_refresh_is_shared_between_private_and_group_queries(world):
    _, _, api, service, _ = world
    private, group = await asyncio.gather(
        service.queries.query(parse_query(PRIVATE, 900, "优惠")),
        service.queries.query(parse_query(GROUP, 901, "优惠")),
    )
    assert private.games == group.games
    assert sum(request.url.path == "/search/results/" for request in api.calls) == 2


async def test_steam_rate_limit_retry_is_bounded_and_does_not_leak_auth(world):
    settings, db, api, service, clock = world
    attempts = 0

    def respond(request):
        nonlocal attempts
        if request.url.path == "/api/appdetails":
            attempts += 1
            assert "itad-api-key" not in request.headers
            if attempts < 3:
                return httpx.Response(429, json={}, headers={"Retry-After": "0"})
        return api(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        queries = SteamQueries(settings, db, service.intros, client, clock=lambda: clock[0])
        result = await queries.query(parse_query(PRIVATE, 900, "101"))
    assert result.games and attempts == 3


async def test_queries_use_official_intro_without_waiting_for_the_model(world):
    _, _, _, service, _ = world

    async def unavailable(*args, **kwargs):
        raise AssertionError("A model call must not delay a Steam query")

    service.intros.llm.complete = unavailable
    result = await service.queries.query(parse_query(PRIVATE, 900, "101"))
    assert "探索地图" in result.text()


async def test_background_warm_reuses_store_caches_and_defers_itad(world):
    _, db, api, service, _ = world
    assert await service.queries.warm() == "ok"
    assert db.get_state("health", "steam_catalog")["status"] == "ok"
    assert api.calls and all(req.url.host == "store.steampowered.com" for req in api.calls)
    before = len(api.calls)
    result = await service.queries.query(parse_query(PRIVATE, 900, "优惠"))
    assert result.games and len(api.calls) > before
    assert any(req.url.host == "api.isthereanydeal.com" for req in api.calls[before:])
    assert all(req.url.path != "/api/appdetails" for req in api.calls[before:])
    assert not service.intros.attach(result.games)[0]["intro"]
    await service.intros.ensure(result.games, client=service.client)
    assert service.intros.attach(result.games)[0]["intro"]


async def test_new_low_flag_clears_when_provider_corrects_history_below_the_offer(world):
    _, _, api, service, clock = world
    await service.queries.query(parse_query(PRIVATE, 900, "101"))
    clock[0] += 301
    api.games[101]["price_overview"]["final"] = api.lows[101] = 800
    api.low_at = datetime.fromtimestamp(clock[0], UTC).isoformat()
    record = await service.queries.query(parse_query(PRIVATE, 900, "101"))
    assert record.games[0]["status"] == "new_low"
    clock[0] += 301
    api.lows[101] = 500
    corrected = await service.queries.query(parse_query(PRIVATE, 900, "101"))
    assert corrected.games[0]["status"] == "discount" and corrected.games[0]["historical_low"] == 500


def test_wilson_and_ranking_reward_evidence_and_current_value(world):
    settings, _, _, _, _ = world
    assert wilson(100, 100) < wilson(9900, 10000)
    game = {"positive": 900, "review_count": 1000, "price": 1000, "historical_low": 1000, "discount": 50}
    first = recommendation_score(game, 1, 100, "deals", date(2026, 11, 5), settings)
    last = recommendation_score(game, 100, 100, "deals", date(2026, 11, 5), settings)
    expensive = recommendation_score({**game, "price": 2000, "discount": 0}, 1, 100, "deals", date(2026, 11, 5), settings)
    assert first > last and first > expensive


async def test_same_query_concurrency_and_cache_survive_restart(world):
    settings, db, api, service, clock = world
    query = parse_query(PRIVATE, 900, "101")
    first, second = await asyncio.gather(service.queries.query(query), service.queries.query(query))
    assert first.games == second.games
    before = len(api.calls)
    restarted = SteamService(settings, Database(db.path), service.client)
    restarted.queries = SteamQueries(settings, db, restarted.intros, service.client, clock=lambda: clock[0])
    await restarted.queries.query(query)
    assert len(api.calls) == before
    assert sum(req.url.path == "/api/appdetails" for req in api.calls) == 1


async def test_recommendation_cache_expires_with_its_oldest_price(world):
    _, _, api, service, clock = world
    await service.queries.query(parse_query(PRIVATE, 900, "101"))
    clock[0] += 200
    await service.queries.query(parse_query(PRIVATE, 900, "优惠"))
    api.games[101]["price_overview"]["final"] = 800
    clock[0] += 101
    result = await service.queries.query(parse_query(PRIVATE, 900, "优惠"))
    assert next(game for game in result.games if game["appid"] == 101)["price"] == 800


async def test_failed_requests_do_not_turn_into_successful_empty_results(world):
    _, _, api, service, _ = world
    api.error = 403
    with pytest.raises(SteamDataError):
        await service.queries.query(parse_query(PRIVATE, 900, "优惠"))


async def test_request_slots_are_shared_by_independent_catalog_instances(world):
    settings, db, _, _, _ = world
    active = 0
    maximum = 0
    entered, release = asyncio.Event(), asyncio.Event()

    async def respond(request):
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        if active == 3:
            entered.set()
        try:
            await release.wait()
            return httpx.Response(200, json={"ok": True})
        finally:
            active -= 1

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        catalogs = [SteamCatalog(settings, db, client), SteamCatalog(settings, Database(db.path), client)]
        tasks = [asyncio.create_task(catalogs[number % 2].request("https://store.steampowered.com/test")) for number in range(8)]
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert maximum == 3
            release.set()
            await asyncio.gather(*tasks)
            assert maximum == 3
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)


def test_expired_refresh_owner_cannot_overwrite_a_new_cache_entry(world):
    _, db, _, _, clock = world
    cache = QueryCache(db, lambda: clock[0])
    assert cache.claim("key", "old", 1)
    clock[0] += 2
    assert cache.claim("key", "new", 10)
    assert cache.publish("key", "new", "new-value", 100)
    assert not cache.publish("key", "old", "old-value", 100)
    assert cache.fresh("key")["data"] == "new-value"


@pytest.mark.parametrize("text,expected", [("2026 年 11 月 5 日", "2026-11-05"), ("2026-11-05", "2026-11-05"),
                                         ("Nov 5, 2026", "2026-11-05"), ("Coming soon", None)])
def test_store_release_date_formats(text, expected):
    assert release_date(text) == expected


@pytest.mark.parametrize("text,total,percentage", [
    ("特别好评<br>此游戏的 65,301 篇用户评测中有 93% 为好评。", 65301, 93),
    ("97% of the 4,965 user reviews for this game are positive.", 4965, 97),
])
def test_public_store_review_summaries(text, total, percentage):
    summary = review_summary(text)
    assert summary["total"] == total and summary["positive"] / total * 100 == pytest.approx(percentage)


async def test_public_search_reviews_work_when_review_endpoint_redirects(world):
    _, _, api, service, _ = world
    original = api.__call__

    def respond(request):
        if request.url.path.startswith("/appreviews/"):
            return httpx.Response(302, headers={"Location": "https://store.steampowered.com/"})
        response = original(request)
        if request.url.path == "/search/results/":
            data = response.json()
            data["results_html"] = data["results_html"].replace(
                '<span class="title">',
                '<span class="search_review_summary" data-tooltip-html="此游戏的 1,000 篇用户评测中有 90% 为好评。"></span><span class="title">',
            )
            return httpx.Response(200, json=data)
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        service.queries.catalog.client = client
        result = await service.queries.query(parse_query(PRIVATE, 900, "优惠"))
    assert result.games and all(game["review_source"] == "Steam商店摘要" for game in result.games)
    assert not any(request.url.path.startswith("/appreviews/") for request in api.calls)


async def test_real_router_entrypoints_group_forward_private_text_and_blacklist(world):
    settings, db, _, service, _ = world
    router = Router(settings, db)
    router.steam = service
    req = Request(800, 901, "group", 100, "#steam 史低 101", addressed=False, message_id=33)
    assert await router.handle(req) is None
    assert await router.handle(req) is None
    with db.transaction() as conn:
        rows = conn.execute("SELECT * FROM outbox WHERE dedupe_key LIKE 'steam:query:%'").fetchall()
    assert len(rows) == 1 and rows[0]["message_format"] == "forward"
    assert "¥10.00" in json.loads(rows[0]["body"])["nodes"][0]
    answer = await router.handle(Request(800, 900, "private", 900, "#steam 查询 101"))
    assert "史低" in answer and "¥10.00" in answer


@pytest.mark.parametrize("scope,user_id", [(ConversationScope(801, "private", 900), 900),
                                          (ConversationScope(800, "private", 901), 901),
                                          (ConversationScope(800, "group", 999), 901)])
async def test_queries_enforce_scope_before_network_access(world, scope, user_id):
    _, _, api, service, _ = world
    with pytest.raises(ValueError):
        await service.queries.query(SteamQuery(scope, user_id, "lookup", "101"))
    assert api.calls == []
