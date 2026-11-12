"""Independent browser identity, owner grants, and shared submission invariants."""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.hustrun import HustStore, HustError
from packages.core.hustrun_web import SportsWebAuth, WebAuthError, SESSION_SECONDS
from packages.core.passwords import verify_password
from services.admin_web.server import AdminConfig, create_app
from services.admin_web.auth import password_hash

ORIGIN = "https://admin.example"
PASSWORD = "synthetic-personal-password"
ADMIN_PASSWORD = "synthetic-admin-password"
ADMIN_HASH = password_hash(ADMIN_PASSWORD)


def token(link):
    return parse_qs(urlsplit(link["url"]).fragment)["setup"][0]


def make(tmp_path, *, clock=None):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900, hustrun_public_url=ORIGIN)
    db = Database(settings.database_path)
    store = HustStore(settings, db, clock=clock or time.time)
    return settings, db, store, SportsWebAuth(store)


def establish(store, qq):
    store.profile(qq, "用户" + str(qq), "track", 2050)
    store.login_saved(qq, store.user(qq)["revision"], "account-" + str(qq), "U***" + str(qq), store.clock() + 86400)


def test_initial_setup_hash_and_session_do_not_change_campus_data(tmp_path):
    now = [1_800_000_000.0]
    _, db, store, auth = make(tmp_path, clock=lambda: now[0])
    establish(store, 900)
    store.configure_auto(900, "on 18:00-20:00")
    before = store.user(900)
    link = auth.setup_link(900)
    assert urlsplit(link["url"]).query == "" and link["expires_at"] == now[0] + 86400
    assert auth.setup_info(token(link))["qq"] == 900
    session = auth.setup_password(token(link), PASSWORD)
    row = store.session(session)
    assert row["expires"] == now[0] + SESSION_SECONDS
    assert store.user(900) == before
    with db.transaction() as c:
        credential = auth.credential(900, c)
    assert credential["password_hash"] != PASSWORD and verify_password(PASSWORD, credential["password_hash"])
    with pytest.raises(HustError):
        auth.setup_password(token(link), PASSWORD)
    assert store.session(auth.login(900, PASSWORD))["qq"] == 900


def test_reset_locks_old_password_and_sessions_but_preserves_school_and_schedule(tmp_path):
    _, _, store, auth = make(tmp_path)
    establish(store, 900)
    store.configure_auto(900, "on 10:00")
    session = auth.setup_password(token(auth.setup_link(900)), PASSWORD)
    before = store.user(900)
    reset = auth.setup_link(900, reset=True)
    with pytest.raises(HustError):
        store.session(session)
    with pytest.raises(WebAuthError):
        auth.login(900, PASSWORD)
    fresh = auth.setup_password(token(reset), PASSWORD + "-new")
    assert store.session(fresh)["qq"] == 900 and store.user(900) == before
    with pytest.raises(WebAuthError):
        auth.login(900, PASSWORD)


def test_legacy_qq_link_can_set_first_password_and_old_login_stays_compatible(tmp_path):
    _, _, store, auth = make(tmp_path)
    legacy = store.exchange(store.capability("web", 900))
    auth.change_password(legacy, None, PASSWORD)
    with pytest.raises(HustError):
        store.session(legacy)
    session = auth.login(900, PASSWORD)
    with pytest.raises(WebAuthError):
        auth.change_password(session, "wrong", PASSWORD + "-new")
    auth.change_password(session, PASSWORD, PASSWORD + "-new")
    with pytest.raises(HustError):
        store.session(session)
    assert store.session(auth.login(900, PASSWORD + "-new"))["qq"] == 900


def test_revoke_and_rebind_never_revive_old_password(tmp_path):
    _, _, store, auth = make(tmp_path)
    session = auth.setup_password(token(auth.setup_link(901, "好友")), PASSWORD)
    store.revoke(901)
    store.bind(901, store.invite(900, "重新邀请"))
    with pytest.raises(HustError):
        store.session(session)
    with pytest.raises(WebAuthError):
        auth.login(901, PASSWORD)
    assert auth.setup_password(token(auth.setup_link(901)), PASSWORD + "-new")


@pytest.mark.parametrize("password", ["short", "x" * 129, " " * 12, "abcdefghijkl\n"])
def test_password_format(password, tmp_path):
    _, _, _, auth = make(tmp_path)
    with pytest.raises(WebAuthError):
        auth.setup_password(token(auth.setup_link(900)), password)


def test_setup_and_sessions_expire_and_login_lockout_is_per_account(tmp_path):
    now = [1_800_000_000.0]
    _, _, store, auth = make(tmp_path, clock=lambda: now[0])
    link = auth.setup_link(900)
    now[0] += 86401
    with pytest.raises(HustError):
        auth.setup_info(token(link))
    auth.setup_password(token(auth.setup_link(900)), PASSWORD)
    friend = auth.setup_password(token(auth.setup_link(901)), PASSWORD)
    for _ in range(5):
        with pytest.raises(WebAuthError):
            auth.login(900, "wrong")
    with pytest.raises(WebAuthError):
        auth.login(900, PASSWORD)
    assert auth.login(901, PASSWORD)
    now[0] += 901
    session = auth.login(900, PASSWORD)
    now[0] += SESSION_SECONDS + 1
    for value in (session, friend):
        with pytest.raises(HustError):
            store.session(value)


def test_same_second_new_login_cookie_is_kept_when_old_sessions_are_pruned(tmp_path):
    _, db, store, auth = make(tmp_path, clock=lambda: 1_800_000_000.0)
    auth.setup_password(token(auth.setup_link(900)), PASSWORD)
    for _ in range(10):
        assert store.session(auth.login(900, PASSWORD))["qq"] == 900
    with db.transaction() as c:
        assert c.execute("SELECT count(*) FROM hust_caps WHERE kind='session'").fetchone()[0] == 8


def test_preview_is_bound_to_browser_and_day_and_shares_manual_schedule_quota(tmp_path):
    _, _, store, auth = make(tmp_path)
    establish(store, 900)
    first = auth.setup_password(token(auth.setup_link(900)), PASSWORD)
    second = auth.login(900, PASSWORD)
    draft = store.preview_upload(900, session=first)
    with pytest.raises(HustError):
        store.confirm_upload(900, draft["confirmation"], session=second)
    job = store.confirm_upload(900, draft["confirmation"], session=first)
    with pytest.raises(HustError):
        store.confirm_upload(900, draft["confirmation"], session=first)
    with pytest.raises(HustError):
        store.enqueue(900, "scheduled")
    assert store.job(900, job)["state"] == "queued"


def test_parallel_browser_confirmation_enqueues_once(tmp_path):
    _, db, store, auth = make(tmp_path)
    establish(store, 900)
    session = auth.setup_password(token(auth.setup_link(900)), PASSWORD)
    draft = store.preview_upload(900, session=session)
    def confirm(_):
        try:
            return store.confirm_upload(900, draft["confirmation"], session=session)
        except HustError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert len([r for r in pool.map(confirm, range(2)) if r]) == 1
    with db.transaction() as c:
        assert c.execute("SELECT count(*) FROM hust_jobs").fetchone()[0] == 1


@pytest.mark.parametrize("change", ["profile", "day", "logout"])
def test_stale_previews_cannot_submit(tmp_path, change):
    now = [1_800_000_000.0]
    _, _, store, auth = make(tmp_path, clock=lambda: now[0])
    establish(store, 900)
    session = auth.setup_password(token(auth.setup_link(900)), PASSWORD)
    draft = store.preview_upload(900, session=session)
    if change == "profile":
        store.profile(900, "已修改", "stadium", 2200)
    elif change == "day":
        now[0] += 86400
    else:
        auth.logout(session)
    with pytest.raises(HustError):
        store.confirm_upload(900, draft["confirmation"], session=session)


async def admin_login(client):
    r = await client.post("/api/login", json={"password": ADMIN_PASSWORD}, headers={"Origin": ORIGIN})
    assert r.status_code == 200
    return {"Origin": ORIGIN, "X-CSRF-Token": r.json()["csrf_token"]}


async def personal(client, auth, qq):
    setup = token(auth.setup_link(qq))
    r = await client.post("/sports/api/auth/setup", json={"token": setup, "password": PASSWORD}, headers={"Origin": ORIGIN})
    assert r.status_code == 200
    assert "Max-Age=43200" in r.headers["set-cookie"]
    assert "HttpOnly" in r.headers["set-cookie"] and "Secure" in r.headers["set-cookie"]
    me = (await client.get("/sports/api/me")).json()
    return {"Origin": ORIGIN, "X-CSRF-Token": me["csrf"]}


async def test_admin_can_grant_without_qq_but_cannot_read_friend_data(tmp_path):
    settings, db, store, auth = make(tmp_path)
    app = create_app(tmp_path, AdminConfig(ORIGIN, ADMIN_HASH), settings=settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        assert (await client.get("/api/sports/users")).status_code == 401
        headers = await admin_login(client)
        link = await client.post("/api/sports/users/setup", json={"qq": 901, "label": "朋友"}, headers=headers)
        assert link.status_code == 200 and "#setup=" in link.json()["url"]
        establish(store, 901)
        rows = (await client.get("/api/sports/users")).json()["users"]
        assert all(set(row) == {"qq", "label", "active", "has_password", "is_owner"} for row in rows)
        assert "用户901" not in json.dumps(rows, ensure_ascii=False)
        assert (await client.get("/sports/api/me")).status_code == 401
        assert (await client.post("/api/sports/users/revoke", json={"qq": 900}, headers=headers)).status_code == 400
        assert (await client.post("/api/sports/users/setup", json={"qq": 902}, headers={"Origin": ORIGIN})).status_code == 403


async def test_three_personal_accounts_are_isolated_from_each_other_and_admin(tmp_path):
    settings, db, store, auth = make(tmp_path)
    app = create_app(tmp_path, AdminConfig(ORIGIN, ADMIN_HASH), settings=settings)
    clients = [httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) for _ in range(3)]
    try:
        for client, qq in zip(clients, (900, 901, 902), strict=True):
            headers = await personal(client, auth, qq)
            establish(store, qq)
            job = store.enqueue(qq)
            assert (await client.get("/sports/api/me")).json()["qq"] == qq
            assert (await client.get("/api/sports/users")).status_code == 401
            assert (await client.post("/sports/api/profile", json={"qq": 902, "name": "伪造", "route": "track", "distance": 2050}, headers=headers)).status_code == 400
            assert (await client.get("/sports/api/jobs/" + str(job))).status_code == 200
        assert (await clients[0].get("/sports/api/jobs/2")).status_code == 404
        assert (await clients[0].post("/sports/api/jobs/2/cancel", json={}, headers={"Origin": ORIGIN, "X-CSRF-Token": (await clients[0].get('/sports/api/me')).json()['csrf']})).status_code == 404
        assert (await clients[1].post("/sports/api/profile", json={"name": "test", "route": "track", "distance": 2050}, headers={"Origin": ORIGIN})).status_code == 403
        assert (await clients[2].post("/sports/api/auth/logout", json={}, headers={"Origin": "https://evil.example"})).status_code == 403
    finally:
        for client in clients:
            await client.aclose()


async def test_web_auth_does_not_require_qq_online_and_feature_off_still_allows_local_management(tmp_path):
    settings, db, store, auth = make(tmp_path)
    db.set_state("qq_supervisor", "status", {"status": "reauth_required"})
    app = create_app(tmp_path, AdminConfig(ORIGIN, ADMIN_HASH), settings=settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        headers = await personal(client, auth, 900)
        db.set_state("features", "hustrun", False)
        me = await client.get("/sports/api/me")
        assert me.status_code == 200 and me.json()["enabled"] is False
        assert (await client.get("/sports/api/jobs")).status_code == 200
        assert (await client.post("/sports/api/uploads/preview", json={}, headers=headers)).status_code == 403
        assert (await client.post("/sports/api/auth/logout", json={}, headers=headers)).status_code == 200
        assert (await client.get("/sports/api/me")).json()["code"] == "web_session_expired"
        assert (await client.post("/sports/api/auth/login", json={"qq": 900, "password": PASSWORD}, headers={"Origin": ORIGIN})).status_code == 200


async def test_upload_preview_confirm_pagination_cancel_and_campus_expiry(tmp_path):
    settings, db, store, auth = make(tmp_path)
    app = create_app(tmp_path, AdminConfig(ORIGIN, ADMIN_HASH), settings=settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        headers = await personal(client, auth, 900)
        assert (await client.post("/sports/api/uploads/preview", json={}, headers=headers)).json()["code"] == "profile_required"
        establish(store, 900)
        preview = await client.post("/sports/api/uploads/preview", json={}, headers=headers)
        assert preview.status_code == 200 and "account-900" not in preview.text
        payload = {"confirmation": preview.json()["confirmation"]}
        r = await client.post("/sports/api/uploads/confirm", json=payload, headers=headers)
        assert r.status_code == 200
        job_id = r.json()["job_id"]
        assert (await client.post("/sports/api/uploads/confirm", json=payload, headers=headers)).status_code == 409
        assert (await client.post("/sports/api/jobs/" + str(job_id) + "/cancel", json={}, headers=headers)).status_code == 200
        for _ in range(24):
            job = store.enqueue(900)
            with db.transaction() as c:
                c.execute("UPDATE hust_jobs SET state='failed' WHERE id=?", (job,))
        page = (await client.get("/sports/api/jobs?page=1")).json()
        assert len(page["jobs"]) == 20 and page["pages"] == 2
        assert (await client.get("/sports/api/jobs?page=2")).json()["jobs"]
        with db.transaction() as c:
            c.execute("UPDATE hust_users SET token_exp=0 WHERE qq=900")
        r = await client.post("/sports/api/uploads/preview", json={}, headers=headers)
        assert r.status_code == 409 and r.json()["code"] == "campus_login_required"
        assert (await client.get("/sports/api/me")).status_code == 200


async def test_global_login_limit_is_separate_from_campus_calls(tmp_path):
    settings, _, _, auth = make(tmp_path)
    app = create_app(tmp_path, AdminConfig(ORIGIN, ADMIN_HASH), settings=settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        for _ in range(30):
            r = await client.post("/sports/api/auth/login", json={"qq": "invalid", "password": "wrong"}, headers={"Origin": ORIGIN})
            assert r.status_code == 401
        assert (await client.post("/sports/api/auth/login", json={"qq": 900, "password": PASSWORD}, headers={"Origin": ORIGIN})).status_code == 429


async def test_deployment_hold_keeps_sessions_and_preferences_without_changing_feature_switch(tmp_path):
    settings, db, store, auth = make(tmp_path)
    app = create_app(tmp_path, AdminConfig(ORIGIN, ADMIN_HASH), settings=settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        personal_headers = await personal(client, auth, 900)
        admin_headers = await admin_login(client)
        original = store.user(900)
        db.set_state("deployment", "hustrun_web_hold", {"until": time.time() + 60, "owner": "test"})
        assert not store.enabled()
        assert (await client.get("/sports/api/me")).json()["maintenance"]
        assert (await client.post("/sports/api/profile", json={}, headers=personal_headers)).status_code == 503
        assert (await client.post("/api/sports/users/setup", json={"qq": 901}, headers=admin_headers)).status_code == 503
        db.set_state("deployment", "hustrun_web_hold", {})
        assert store.enabled() and store.user(900) == original
        assert (await client.get("/sports/api/me")).status_code == 200
        assert db.get_state("features", "hustrun") is None


async def test_campus_auth_failure_does_not_log_out_browser_and_forward_rechecks_revocation(tmp_path, monkeypatch):
    settings, db, store, auth = make(tmp_path)
    secret = tmp_path / "secrets/hustrun/service-token"
    secret.parent.mkdir(parents=True)
    secret.write_text("synthetic-service-token")
    app = create_app(tmp_path, AdminConfig(ORIGIN, ADMIN_HASH), settings=settings)
    original = httpx.AsyncClient
    revoke = [False]
    calls = []
    def backend(request):
        data = json.loads(request.content)
        assert store.session(data["session"])["qq"] == 900
        assert request.headers["authorization"] == "Bearer synthetic-service-token"
        calls.append(data)
        if revoke[0]:
            auth.setup_link(900, reset=True)
            return httpx.Response(200, json={"records": ["MUST-NOT-BE-RETURNED"]})
        return httpx.Response(409, json={"code": "campus_login_required", "detail": "请重新完成校园认证。"})
    def client(*args, **kwargs):
        if "transport" not in kwargs:
            kwargs["transport"] = httpx.MockTransport(backend)
        return original(*args, **kwargs)
    monkeypatch.setattr(httpx, "AsyncClient", client)
    async with original(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as browser:
        headers = await personal(browser, auth, 900)
        establish(store, 900)
        r = await browser.post("/sports/api/records", json={"page": 1}, headers=headers)
        assert r.status_code == 409 and r.json()["code"] == "campus_login_required"
        assert (await browser.get("/sports/api/me")).status_code == 200
        assert (await browser.post("/sports/api/records", json={"qq": 901}, headers=headers)).status_code == 400
        assert len(calls) == 1
        revoke[0] = True
        r = await browser.post("/sports/api/records", json={"page": 1}, headers=headers)
        assert r.status_code == 401 and r.json()["code"] == "web_session_expired"
        assert "MUST-NOT-BE-RETURNED" not in r.text


def test_revoked_browser_cannot_replace_existing_school_credentials(tmp_path, monkeypatch):
    import base64
    from pathlib import Path
    from services.hustrun.runtime import home, save_login
    import hustrun.cas_login as cas
    monkeypatch.chdir(tmp_path)
    settings, _, store, auth = make(tmp_path)
    establish(store, 900)
    session = auth.setup_password(token(auth.setup_link(900)), PASSWORD)
    folder = home(settings, 900, store.user(900)["revision"])
    header, userinfo = folder / "HEADER.xml", folder / "USERINFO.xml"
    header.write_bytes(b"PREVIOUS-HEADER")
    userinfo.write_bytes(b"PREVIOUS-USERINFO")
    service = Path("secrets/hustrun/service-token")
    service.write_text("synthetic-service-token")
    monkeypatch.setattr(cas, "update_header_xml", lambda path, result, backup: Path(path).write_text("NEW-TOKEN"))
    payload = base64.urlsafe_b64encode(json.dumps({"exp": time.time() + 86400}).encode()).decode().rstrip("=")
    result = SimpleNamespace(xh="USYNTHETIC", token="header." + payload + ".signature")
    auth.setup_link(900, reset=True)
    with pytest.raises(HustError):
        save_login(settings, store, 900, store.user(900)["revision"], result, "USYNTHETIC", session)
    assert header.read_bytes() == b"PREVIOUS-HEADER" and userinfo.read_bytes() == b"PREVIOUS-USERINFO"
    assert not list(folder.glob(".login-*")) and not list(folder.glob(".user-*"))


async def test_old_campus_challenge_cannot_be_claimed_by_a_different_browser(tmp_path, monkeypatch):
    from services.hustrun.server import Worker, Login, create_app as school_app
    import services.hustrun.server as backend
    monkeypatch.chdir(tmp_path)
    settings, db, store, auth = make(tmp_path)
    first = auth.setup_password(token(auth.setup_link(900)), PASSWORD)
    second = auth.login(900, PASSWORD)
    path = tmp_path / "secrets/hustrun/service-token"
    path.parent.mkdir(parents=True)
    path.write_text("synthetic-service-token")
    worker = Worker(settings, db)
    worker.logins["challenge"] = Login(900, store.user(900)["revision"], first)
    monkeypatch.setattr(backend, "Worker", lambda *args: worker)
    app = school_app(settings, db)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://internal") as client:
        r = await client.post("/login/state", json={"session": second, "id": "challenge"}, headers={"Authorization": "Bearer synthetic-service-token"})
        assert r.status_code == 404
