"""Admin session recovery uses disposable accounts and an application restart."""

import pytest
from services.admin_web.server import create_app, AdminConfig, COOKIE_NAME
from services.admin_web.devices import DEVICE_COOKIE, LIFETIME
from services.admin_web.auth import password_hash, SESSION_SECONDS
from packages.core.config import Settings
from test_admin_web import Clock, FakeBackend, ENCODED, PASSWORD, ORIGIN, client_for

PATH = "/api/workspace/devices"
ORIGIN_HEADERS = {"Origin": ORIGIN}


@pytest.fixture
def site(tmp_path):
    now = Clock()

    def boot(encoded=ENCODED):
        return create_app(
            tmp_path,
            AdminConfig(ORIGIN, encoded),
            settings=Settings(_env_file=None, bot_qq=800, data_dir=tmp_path, owner_qq=900),
            backend=FakeBackend(),
            clock=now,
        )

    return boot, now


async def sign(c, remember=True):
    r = await c.post("/api/login", json={"password": PASSWORD, "remember": remember}, headers=ORIGIN_HEADERS)
    assert r.status_code == 200
    if remember:
        assert len(r.headers.get_list("set-cookie")) == 2
        assert all(
            "secure" in h.lower() and "httponly" in h.lower() and "samesite=strict" in h.lower()
            for h in r.headers.get_list("set-cookie")
        )
    return dict(ORIGIN_HEADERS, **{"X-CSRF-Token": r.json()["csrf_token"]})


async def restore(c):
    session = (await c.get("/api/session")).json()
    assert not session["authenticated"]
    response = await c.post(
        "/api/session/restore", headers={"Origin": ORIGIN, "X-CSRF-Token": session.get("restore", "")}
    )
    return response.json()


async def test_restore_rotates_rejects_replay_and_has_absolute_expiry(site, tmp_path):
    boot, clock = site
    async with client_for(boot()) as c:
        await sign(c)
        key = c.cookies.get(DEVICE_COOKIE)
        first = c.cookies.get(COOKIE_NAME)
        listing = (await c.get(PATH)).json()
        assert listing["remembered"] and listing["devices"][0]["current"]
        assert key not in str(listing)
    assert key.encode() not in (tmp_path / "secrets/kurisu-console/devices.sqlite").read_bytes()
    clock.now += SESSION_SECONDS + 1
    app = boot()
    async with client_for(app) as c:
        c.cookies.set(DEVICE_COOKIE, key, domain="admin.example")
        assert (await c.post("/api/session/restore")).status_code == 403
        assert not (await c.post("/api/session/restore", headers=ORIGIN_HEADERS)).json()["authenticated"]
        res = await restore(c)
        assert (
            res["authenticated"]
            and c.cookies.get(DEVICE_COOKIE) != key
            and c.cookies.get(COOKIE_NAME) != first
        )
        assert (await c.get("/api/status")).status_code == 200
        async with client_for(app) as replay:
            replay.cookies.set(DEVICE_COOKIE, key, domain="admin.example")
            assert not (await restore(replay))["authenticated"]
        clock.now = 1000 + LIFETIME + 1
        assert (await c.get("/api/status")).status_code == 401
        assert not (await restore(c))["authenticated"]


async def test_device_revoke_and_logout_all_include_live_sessions(site):
    boot, clock = site
    app = boot()
    async with client_for(app) as a, client_for(app) as b, client_for(app) as c:
        h = await sign(a)
        await sign(b)
        await sign(c, False)
        items = (await a.get(PATH)).json()["devices"]
        assert len(items) == 2
        other = next(r for r in items if not r["current"])
        body = dict(device=other["id"], confirmed=True)
        assert (await a.post(PATH + "/revoke", json=body, headers=ORIGIN_HEADERS)).status_code == 403
        assert (await a.post(PATH + "/revoke", json=body, headers=h)).status_code == 200
        assert (await b.get("/api/status")).status_code == 401
        assert not (await restore(b))["authenticated"]
        assert (await a.get("/api/status")).status_code == 200
        assert (await a.post(PATH + "/revoke", json=dict(device="all", confirmed=True), headers=h)).json()[
            "signed_out"
        ]
        assert (await c.get("/api/status")).status_code == 401
        assert (await a.get("/api/status")).status_code == 401


async def test_password_change_and_logout_forget_device(site):
    boot, _ = site
    async with client_for(boot()) as a:
        h = await sign(a)
        old = a.cookies.get(DEVICE_COOKIE)
        assert (await a.post("/api/logout", headers=h)).status_code == 200
        a.cookies.set(DEVICE_COOKIE, old, domain="admin.example")
        assert not (await restore(a))["authenticated"]
        await sign(a)
        key = a.cookies.get(DEVICE_COOKIE)
    async with client_for(boot(password_hash("new-password-for-tests"))) as b:
        b.cookies.set(DEVICE_COOKIE, key, domain="admin.example")
        assert not (await restore(b))["authenticated"]
