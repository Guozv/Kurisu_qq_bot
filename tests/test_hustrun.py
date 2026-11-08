import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.hustrun import HustStore, HustError
from services.admin_web.server import AdminConfig, create_app
from services.admin_web.auth import password_hash


@pytest.fixture
def setup(tmp_path):
    s = Settings(_env_file=None, data_dir=tmp_path, owner_qq=900, bot_qq=800)
    db = Database(s.database_path)
    now = [time.time()]
    store = HustStore(s, db, lambda: now[0])
    return s, db, store, now


def ready(store, qq, account):
    store.profile(qq, "测试用户", "track", 2050)
    user = store.require(qq)
    store.login_saved(qq, user["revision"], account, "U***01", store.clock() + 3600)


def test_invite_single_use_and_owner_only(setup):
    _, _, st, _ = setup
    with pytest.raises(HustError):
        st.invite(1, "x")
    token = st.invite(900, "friend")
    st.bind(901, token)
    assert st.user(901)["auto"] == 0
    with pytest.raises(HustError):
        st.bind(902, token)


def test_caps_are_scoped_single_use_expiring_and_revocable(setup):
    _, _, st, now = setup
    st.bind(901, st.invite(900, ""))
    token = st.capability("web", 901)
    session = st.exchange(token)
    assert st.session(session)["qq"] == 901
    with pytest.raises(HustError):
        st.exchange(token)
    st.revoke(901)
    with pytest.raises(HustError):
        st.session(session)
    token = st.capability("web", 900)
    now[0] += 601
    with pytest.raises(HustError):
        st.exchange(token)


def test_shared_day_lock_and_definite_failure_retry(setup):
    _, db, st, _ = setup
    ready(st, 900, "account")
    j = st.enqueue(900)
    with pytest.raises(HustError):
        st.enqueue(900, "scheduled")
    with db.transaction() as c:
        c.execute("UPDATE hust_jobs SET state='running' WHERE id=?", (j,))
    st.finish({"id": j, "qq": 900}, "uncertain")
    with pytest.raises(HustError):
        st.enqueue(900)
    with db.transaction() as c:
        c.execute("UPDATE hust_jobs SET state='failed' WHERE id=?", (j,))
    assert st.enqueue(900) > j


def test_concurrent_manual_and_scheduled_claim_once(setup):
    _, _, st, _ = setup
    ready(st, 900, "a")

    def claim(i):
        try:
            return st.enqueue(900, "scheduled" if i else "manual")
        except HustError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert len([x for x in pool.map(claim, range(2)) if x]) == 1


def test_duplicate_campus_account_rejected_and_ledger_survives_rebinding(setup):
    _, _, st, _ = setup
    ready(st, 900, "same")
    job = st.enqueue(900)
    with st.db.transaction() as c:
        c.execute("UPDATE hust_jobs SET state='accepted' WHERE id=?", (job,))
    st.bind(901, st.invite(900, ""))
    st.profile(901, "朋友", "track", 2050)
    with pytest.raises(HustError):
        ready(st, 901, "same")
    st.revoke(900)
    ready(st, 901, "same")
    with pytest.raises(HustError):
        st.enqueue(901)


def test_confirmation_bound_to_user_and_parameters(setup):
    _, _, st, _ = setup
    ready(st, 900, "a")
    token = st.command(900, "上传").split()[-1]
    st.bind(901, st.invite(900, ""))
    ready(st, 901, "b")
    with pytest.raises(HustError):
        st.command(901, "确认 " + token)
    st.profile(900, "改名", "track", 2050)
    with pytest.raises(HustError):
        st.command(900, "确认 " + token)


def test_own_jobs_only_cancel_and_notice_dedupe(setup):
    _, db, st, _ = setup
    ready(st, 900, "a")
    j = st.enqueue(900)
    st.bind(901, st.invite(900, ""))
    assert not st.jobs(901, j)
    assert "不存在" in st.cancel(901, j)
    with db.transaction() as c:
        c.execute("UPDATE hust_jobs SET state='running' WHERE id=?", (j,))
    job = {"id": j, "qq": 900}
    st.finish(job, "accepted")
    st.finish(job, "accepted")
    with db.transaction() as c:
        assert c.execute("SELECT count(*) FROM outbox WHERE dedupe_key LIKE 'hustrun:%'").fetchone()[0] == 1


def test_schedule_once_and_missed_window(setup):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    _, db, st, now = setup
    ready(st, 900, "a")
    st.command(900, "自动 on 10:00")
    now[0] = datetime(2026, 11, 8, 10, 10, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp()
    # Refresh the test token at the simulated time.
    ready(st, 900, "a")
    st.schedule()
    st.schedule()
    assert len(st.jobs(900)) == 1
    now[0] += 86400 + 3600
    ready(st, 900, "a")
    st.schedule()
    assert len(st.jobs(900)) == 1


async def test_friend_command_does_not_enter_llm_or_other_features(setup):
    from apps.qqbot.router import Router, Request

    s, db, _, _ = setup
    router = Router(s, db)
    assert not router._permitted(Request(800, 901, "private", 901, "/steam"))
    assert not router._permitted(Request(800, 901, "private", 901, "hello"))
    req = Request(800, 901, "private", 901, "/hustrun 登录")
    assert router._permitted(req)
    assert "绑定" in await router.handle(req)
    assert not db.get_state("conversations", "unused")


async def test_portal_exchange_csrf_and_private_scope(setup, tmp_path):
    s, db, st, _ = setup
    app = create_app(
        tmp_path, AdminConfig("https://admin.example", password_hash("test-password")), settings=s
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://admin.example"
    ) as client:
        token = st.capability("web", 900)
        r = await client.post(
            "/sports/api/exchange", json={"token": token}, headers={"Origin": "https://admin.example"}
        )
        assert r.status_code == 200
        me = (await client.get("/sports/api/me")).json()
        assert me["qq"] == 900
        assert (await client.get("/api/status")).status_code == 401
        assert (
            await client.post(
                "/sports/api/profile",
                json={"name": "测试", "route": "track", "distance": 2050},
                headers={"Origin": "https://admin.example"},
            )
        ).status_code == 403
        r = await client.post(
            "/sports/api/profile",
            json={"name": "测试", "route": "track", "distance": 2050},
            headers={"Origin": "https://admin.example", "X-CSRF-Token": me["csrf"]},
        )
        assert r.status_code == 200
        st.revoke(900)
        assert (await client.get("/sports/api/me")).status_code == 401


@pytest.mark.parametrize(
    "stage,expected",
    [
        ("queued", "failed"),
        ("preparing", "failed"),
        ("submitting", "uncertain"),
        ("main_accepted", "sensor_failed"),
        ("main_invalid", "invalid"),
    ],
)
async def test_interrupted_child_keeps_correct_submission_state(setup, monkeypatch, stage, expected):
    from services.hustrun.server import Worker

    s, db, st, _ = setup
    ready(st, 900, "a")
    jid = st.enqueue(900)
    with db.transaction() as c:
        c.execute("UPDATE hust_jobs SET state='running',stage=? WHERE id=?", (stage, jid))
        job = dict(c.execute("SELECT * FROM hust_jobs WHERE id=?", (jid,)).fetchone())

    class Process:
        returncode = 1

        async def wait(self):
            return 1

    async def spawn(*args, **kwargs):
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    await Worker(s, db).execute(job)
    assert st.jobs(900, jid)[0]["state"] == expected


@pytest.mark.parametrize("school_username", ["123456", "USYNTHETIC", "uSYNTHETIC"])
async def test_login_captcha_dynamic_and_user_scoping(setup, tmp_path, monkeypatch, school_username):
    from types import SimpleNamespace
    from services.hustrun.server import create_app as worker_app
    import services.hustrun.server as server
    import hustrun.cas_login as cas

    s, db, st, _ = setup
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "secrets/hustrun"
    path.mkdir(parents=True)
    (path / "service-token").write_text("synthetic-service-token")
    st.profile(900, "测试", "track", 2050)
    st.bind(901, st.invite(900, ""))
    session = st.exchange(st.capability("web", 900))
    other = st.exchange(st.capability("web", 901))

    def login(url, username, password, captcha_callback, dynamic_code_callback):
        assert username == school_username and password == "not-persisted"
        assert captcha_callback(b"png", "png") == "1234"
        assert dynamic_code_callback("challenge") == "5678"
        return SimpleNamespace(success=True)

    monkeypatch.setattr(cas, "cas_login", login)
    monkeypatch.setattr(server, "save_login", lambda *args: None)
    app = worker_app(s, db)
    headers = {"Authorization": "Bearer synthetic-service-token"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://internal"
    ) as client:
        assert (await client.post("/login", json={})).status_code == 401
        r = await client.post(
            "/login",
            json={"session": session, "username": school_username, "password": "not-persisted"},
            headers=headers,
        )
        assert r.status_code == 200
        lid = r.json()["id"]
        assert (
            await client.post("/login/state", json={"session": other, "id": lid}, headers=headers)
        ).status_code == 404
        for expected, answer in [("captcha", "1234"), ("dynamic", "5678"), ("ok", None)]:
            for _ in range(100):
                state = (
                    await client.post("/login/state", json={"session": session, "id": lid}, headers=headers)
                ).json()
                if state["status"] == expected:
                    break
                await asyncio.sleep(0.01)
            assert state["status"] == expected
            assert "not-persisted" not in json.dumps(state)
            if answer:
                await client.post(
                    "/login/state", json={"session": session, "id": lid, "answer": answer}, headers=headers
                )


@pytest.mark.parametrize(
    "ok,valid,sensor,status,code,expected",
    [
        (True, "1", True, 200, "200", "accepted"),
        (True, "0", False, 200, "200", "invalid"),
        (True, "1", False, 200, "200", "sensor_failed"),
        (False, "0", False, 200, "200", "uncertain"),
        (False, "0", False, 200, "0", "uncertain"),
        (False, "0", False, 503, "", "uncertain"),
        (False, "0", False, 0, "", "uncertain"),
        (False, "0", False, 401, "", "failed"),
        (False, "0", False, 200, "2001", "failed"),
    ],
)
def test_submission_results_distinguish_explicit_rejection_from_missing_receipts(
    ok, valid, sensor, status, code, expected
):
    from types import SimpleNamespace
    from services.hustrun.runner import submission_state

    assert (
        submission_state(
            SimpleNamespace(
                success=ok, is_valid=valid, sensor_zip_ok=sensor, http_status=status, api_code=code
            )
        )
        == expected
    )


async def test_readonly_check_explains_missing_steps_without_calling_campus(setup, tmp_path, monkeypatch):
    from services.hustrun.server import create_app as worker_app
    import hustrun.pipeline as pipeline

    s, db, st, _ = setup
    monkeypatch.chdir(tmp_path)
    key = tmp_path / "secrets/hustrun/service-token"
    key.parent.mkdir(parents=True)
    key.write_text("test-check-token")

    def forbidden(*args, **kwargs):
        pytest.fail("A missing-login check must not call the campus API")

    monkeypatch.setattr(pipeline, "check_session", forbidden)
    app = worker_app(s, db)
    session = st.exchange(st.capability("web", 900))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://internal"
    ) as client:

        async def check():
            return (
                await client.post(
                    "/check", json={"session": session}, headers={"Authorization": "Bearer test-check-token"}
                )
            ).json()

        result = await check()
        assert result["code"] == "profile_required" and not result["ok"]
        st.profile(900, "测试", "track", 2050)
        result = await check()
        assert result["code"] == "login_required" and not result["ok"]
