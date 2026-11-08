import asyncio
import base64
import json
import time

import httpx
import pytest

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.hustrun import HustStore
from services.hustrun.records import RecordsError, RecordsService, project, record_status
from services.hustrun.server import create_app
from hustrun.models import AuthConfig


@pytest.fixture
def setup(tmp_path, monkeypatch):
    class Signer:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def sign(self, secret, target):
            return "1234567890", "synthetic-signature"

    monkeypatch.setattr("services.hustrun.records.PythonSigner", Signer)
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900)
    db = Database(settings.database_path)
    store = HustStore(settings, db)
    store.profile(900, "测试", "track", 2050)
    store.login_saved(900, 1, "synthetic-account", "U***01", time.time() + 3600)
    payload = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + 3600}).encode()).decode().rstrip("=")
    auth = AuthConfig(
        token="x." + payload + ".synthetic",
        secret="1234567890abcdef",
        sign="",
        timestamp="",
        web_view_time="",
        xh="USYNTHETIC",
        name="测试",
        imei="synthetic-device",
        user_agent="synthetic-app",
    )
    clock = [1794139200.0]  # 2026-11-08 12:00 UTC, inside the fixture semester.
    return settings, db, store, auth, clock


def row(i=1, **kw):
    return {
        "xh": "USYNTHETIC",
        "beginTime": f"2026-11-{i:02d} 18:00:00",
        "endTime": f"2026-11-{i:02d} 18:20:00",
        "odometer": "2.05",
        "validOdometer": "2.00",
        "activeTime": "00:20:00",
        "isValid": "1",
        "checkStatus": "1",
        "considerStatus": "0",
        "coordinate": [{"private": "gps"}],
        "name": "private-name",
        "clientInfo": "private-device",
        **kw,
    }


def handler(request):
    assert request.method == "GET"
    if request.url.path.endswith("/termlist"):
        return httpx.Response(
            200,
            json={
                "code": 200,
                "data": [
                    {
                        "name": "2026-2027学年秋冬学期",
                        "isCurrentTerm": True,
                        "stadate": "2026-07-08 00:00:00",
                        "enddate": "2027-01-17 23:59:59",
                    }
                ],
            },
        )
    assert request.url.params["xh"] == "USYNTHETIC"
    assert request.headers["Host"] == "petzjk.hust.edu.cn"
    assert request.headers["cgAuthorization"]
    assert "authorization" not in request.headers and "cookie" not in request.headers
    if request.url.path.endswith("/sportlist"):
        assert request.url.params["type"] == "1"
        return httpx.Response(200, json={"code": 200, "data": [row(i) for i in range(1, 26)]})
    assert request.url.path.endswith("/termSportTotal")
    return httpx.Response(
        200,
        json={
            "code": 200,
            "data": {
                "datas": [{"des": "评分次数", "value": "24", "unit": "次"}],
                "tips": "本学期锻炼数据统计",
            },
        },
    )


async def test_current_records_are_sorted_paginated_projected_and_signed_for_api_path(setup, monkeypatch):
    import services.hustrun.records as module

    _, _, store, auth, clock = setup
    signing = []
    original = module.build_headers

    def headers(auth, path, signer, **kw):
        signing.append(kw["signing_target"])
        return original(auth, path, signer, **kw)

    monkeypatch.setattr(module, "build_headers", headers)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        headers={"Authorization": "synthetic-other-provider-key", "Cookie": "synthetic-cookie"},
    ) as client:
        service = RecordsService(store, client=client, clock=lambda: clock[0], auth_loader=lambda _: auth)
        first = await service.query(900)
        second = await service.query(900, 2)
    assert first["total"] == 25 and first["pages"] == 2 and len(first["records"]) == 20
    assert first["records"][0]["begin_time"] == "2026-11-25 18:00:00"
    assert len(second["records"]) == 5 and second["cached"]
    assert first["summary"]["metrics"][0]["value"] == "24"
    assert signing == [
        "/api/l/v6/termlist",
        "/api/l/v7/sportlist?xh=USYNTHETIC&type=1",
        "/api/l/v6/termSportTotal?xh=USYNTHETIC",
    ]
    encoded = json.dumps(first)
    for private in ("USYNTHETIC", "private-name", "private-device", "coordinate", "gps", auth.token):
        assert private not in encoded


async def test_concurrent_queries_share_cache_and_refresh_is_bounded(setup):
    _, _, store, auth, clock = setup
    count = []

    async def response(request):
        count.append(request)
        await asyncio.sleep(0.01)
        return handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        service = RecordsService(store, client=client, clock=lambda: clock[0], auth_loader=lambda _: auth)
        await asyncio.gather(*(service.query(900) for _ in range(5)))
        assert len(count) == 3
        assert (await service.query(900, refresh=True))["cached"]
        clock[0] += 6
        assert not (await service.query(900, refresh=True))["cached"]
        assert len(count) == 6


@pytest.mark.parametrize("code,expected", [(2001, "auth"), (500, "source")])
async def test_school_errors_are_not_misreported_as_no_records(setup, code, expected):
    _, db, store, auth, clock = setup
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"code": code, "message": "private upstream detail"})
        )
    ) as client:
        service = RecordsService(store, client=client, auth_loader=lambda _: auth)
        with pytest.raises(RecordsError) as failed:
            await service.query(900)
    assert failed.value.code == expected
    if code == 2001:
        assert store.user(900)["token_exp"] == 0


async def test_foreign_account_record_is_blocked(setup):
    _, _, store, auth, _ = setup
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: (
                handler(r)
                if r.url.path.endswith("/termlist")
                else httpx.Response(200, json={"code": 200, "data": [row(xh="OTHER")]})
            )
        )
    ) as client:
        service = RecordsService(store, client=client, auth_loader=lambda _: auth)
        with pytest.raises(RecordsError, match="不一致"):
            await service.query(900)


async def test_empty_school_list_is_valid_and_summary_failure_is_partial(setup):
    _, _, store, auth, _ = setup

    def response(r):
        if r.url.path.endswith("/termlist"):
            return handler(r)
        return (
            httpx.Response(200, json={"code": 200, "data": []})
            if r.url.path.endswith("/sportlist")
            else httpx.Response(503)
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        result = await RecordsService(store, client=client, auth_loader=lambda _: auth).query(900)
    assert result["total"] == 0 and result["records"] == [] and result["summary"] is None
    assert result["notices"]


@pytest.mark.parametrize(
    "valid,check,consider,label",
    [
        ("-1", "1", "0", "无效"),
        ("1", "0", "0", "待审"),
        ("1", "1", "0", "有效"),
        ("1", "1", "1", "有效"),
        ("1", "0", "1", "待审"),
        ("1", "-2", "0", "无效"),
        ("-1", "-2", "1", "复议中"),
        ("1", "99", "0", "状态待确认"),
    ],
)
def test_school_status_mapping_preserves_pending_and_appeals(valid, check, consider, label):
    assert record_status({"isValid": valid, "checkStatus": check, "considerStatus": consider})[1] == label


def test_malformed_numbers_are_not_fabricated_as_zero():
    assert project(row(odometer="NaN"))["distance_km"] is None
    assert project(row(odometer="-3"))["distance_km"] is None


async def test_internal_records_route_binds_to_session_and_rechecks_revocation(setup, tmp_path, monkeypatch):
    settings, db, store, _, _ = setup
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "secrets/hustrun/service-token"
    path.parent.mkdir(parents=True)
    path.write_text("synthetic-api-key")
    store.bind(901, store.invite(900, ""))
    session = store.exchange(store.capability("web", 901))
    seen = []

    class Queries:
        async def query(self, qq, page, refresh):
            seen.append(qq)
            return {"ok": True, "records": []}

    app = create_app(settings, db, records=Queries())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://internal"
    ) as client:
        header = {"Authorization": "Bearer synthetic-api-key"}
        assert (await client.post("/records", json={"session": session}, headers=header)).status_code == 200
        assert seen == [901]
        assert (
            await client.post("/records", json={"session": session, "xh": "OTHER"}, headers=header)
        ).status_code == 400
        assert (await client.post("/records", json={"session": session})).status_code == 401
        store.revoke(901)
        assert (await client.post("/records", json={"session": session}, headers=header)).status_code == 401


async def test_failure_from_old_token_does_not_invalidate_a_new_login(setup):
    from dataclasses import replace

    _, _, store, auth, _ = setup
    current = [auth]
    new_exp = time.time() + 7200

    def response(request):
        store.login_saved(900, 1, "synthetic-account", "U***01", new_exp)
        current[0] = replace(auth, token=auth.token + "-renewed")
        return httpx.Response(200, json={"code": 2001})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        service = RecordsService(store, client=client, auth_loader=lambda _: current[0])
        with pytest.raises(RecordsError):
            await service.query(900)
    assert store.user(900)["token_exp"] == new_exp


async def test_current_term_filters_previous_semester_and_includes_official_boundaries(setup):
    _, _, store, auth, clock = setup

    def response(request):
        if request.url.path.endswith("/sportlist"):
            assert request.url.params["type"] == "1"
            return httpx.Response(
                200,
                json={
                    "code": 200,
                    "data": [
                        row(beginTime="2026-04-14 18:00:00"),
                        row(beginTime="2026-07-07 23:59:59"),
                        row(beginTime="2026-07-08 00:00:00"),
                        row(beginTime="2026-11-08 18:00:00"),
                        row(beginTime="2027-01-17 23:59:59"),
                        row(beginTime="2027-01-18 00:00:00"),
                        row(beginTime="bad-date"),
                    ],
                },
            )
        return handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        result = await RecordsService(
            store, client=client, clock=lambda: clock[0], auth_loader=lambda _: auth
        ).query(900)
    assert result["total"] == 3
    assert result["term"]["name"] == "2026-2027学年秋冬学期"
    assert result["records"][0]["begin_time"] == "2027-01-17 23:59:59"
    assert result["notices"]


@pytest.mark.parametrize(
    "terms",
    [
        [],
        [{"name": "历史学期", "isCurrentTerm": False, "stadate": "2026-01-26", "enddate": "2026-07-08"}],
        [{"name": "坏数据", "isCurrentTerm": True, "stadate": "bad", "enddate": "2027-01-17"}],
    ],
)
async def test_no_current_term_never_falls_back_to_history(setup, terms):
    _, _, store, auth, _ = setup
    seen = []

    def response(request):
        seen.append(request.url.path)
        assert request.url.path.endswith("/termlist")
        return httpx.Response(200, json={"code": 200, "data": terms})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        with pytest.raises(RecordsError) as failed:
            await RecordsService(store, client=client, auth_loader=lambda _: auth).query(900)
    assert failed.value.code == "term" and len(seen) == 1
