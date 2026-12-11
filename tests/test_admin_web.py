"""Public management access must remain separate from QQ and bot credentials."""
import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException

from packages.core.config import Settings
from packages.core.db import Database
from services.admin_web.auth import (
    SESSION_SECONDS,
    BrowserSessions,
    LoginBudget,
    password_hash,
    valid_password_hash,
    verify_password,
)
from services.admin_web.server import COOKIE_NAME, AdminBackend, AdminConfig, create_app, load_config
from services.qq_supervisor.controller import SCHEMA
from services.qq_supervisor.mail import LoginQR, QrUnavailable
from services.qq_supervisor.models import Probe

PASSWORD = "synthetic-admin-password-for-tests"
ENCODED = password_hash(PASSWORD)
ORIGIN = "https://admin.example"
PNG = b"\x89PNG\r\n\x1a\n" + bytes(32)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeBackend:
    def __init__(self):
        self.status_calls = self.qr_calls = 0

    async def status(self):
        self.status_calls += 1
        return {"status": "reauth_required", "ready": False, "bot_qq": 800}

    async def refresh_qr(self):
        self.qr_calls += 1
        return {"ok": True, "generated_at": 1000, "expires_at": 1120}

    def qr_image(self):
        return PNG


@pytest.fixture
def web(tmp_path):
    clock, backend = Clock(), FakeBackend()
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800)
    app = create_app(tmp_path, AdminConfig(ORIGIN, ENCODED), settings=settings, backend=backend, clock=clock)
    return app, backend, clock


def client_for(app, *, origin=ORIGIN):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin)


async def login(client):
    response = await client.post("/api/login", json={"password": PASSWORD}, headers={"Origin": ORIGIN})
    assert response.status_code == 200
    return response.json()["csrf_token"]


def test_independent_salted_password_hashes_and_safe_representation():
    other = password_hash(PASSWORD)
    assert ENCODED != other
    assert valid_password_hash(ENCODED)
    assert verify_password(PASSWORD, ENCODED)
    assert not verify_password("synthetic-wrong-password", ENCODED)
    assert PASSWORD not in ENCODED
    assert ENCODED not in repr(AdminConfig(ORIGIN, ENCODED))


@pytest.mark.parametrize("value", ["", None, "sha256$600000$00$00", "pbkdf2_sha256$1$00$00", "invalid"])
def test_malformed_password_hashes_fail_closed(value):
    assert not valid_password_hash(value)
    assert not verify_password(PASSWORD, value)


@pytest.mark.parametrize("url", [
    "http://admin.example", "https://user:pass@admin.example", "https://admin.example/path",
    "https://admin.example/?token=synthetic", "https://admin.example/#fragment", "https://",
])
def test_admin_configuration_requires_https_origin_without_embedded_credentials(url):
    with pytest.raises(ValueError):
        AdminConfig(url, ENCODED)


def write_config(path):
    path.write_text(f"ADMIN_PUBLIC_URL={ORIGIN}\nADMIN_PASSWORD_HASH='{ENCODED}'\nADMIN_PORT=16100\n")
    path.chmod(0o600)


def test_config_loads_only_private_regular_file_and_preserves_dollar_hash(tmp_path):
    path = tmp_path / "admin.env"
    write_config(path)
    config = load_config(path)
    assert config.public_url == ORIGIN and config.password_hash == ENCODED
    path.chmod(0o640)
    with pytest.raises(ValueError):
        load_config(path)


def test_config_rejects_symlink_file_and_parent(tmp_path):
    path = tmp_path / "admin.env"
    write_config(path)
    linked = tmp_path / "linked.env"
    linked.symlink_to(path)
    with pytest.raises(ValueError):
        load_config(linked)
    parent = tmp_path / "linked-directory"
    parent.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        load_config(parent / path.name)


async def test_unauthenticated_status_qr_and_mutations_are_inaccessible(web):
    app, backend, _ = web
    async with client_for(app) as client:
        assert (await client.get("/api/session")).json() == {"authenticated": False}
        for path in ("/api/status", "/api/login-qr.png"):
            assert (await client.get(path)).status_code == 401
        for path in ("/api/login-qr", "/api/logout"):
            assert (await client.post(path, headers={"Origin": ORIGIN})).status_code == 401
    assert backend.status_calls == backend.qr_calls == 0


async def test_oauth_information_is_public_without_opening_admin_or_source_files(web):
    app, backend, _ = web
    async with client_for(app) as client:
        for path, marker in (("/app/", "在 QQ 私聊中接收 Gmail 提醒"),
                             ("/app/privacy.html", "第三方模型摘要"),
                             ("/app/terms.html", "Gmail 集成使用条款")):
            response = await client.get(path)
            assert response.status_code == 200 and marker in response.text
            assert "text/html" in response.headers["content-type"]
            assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
            assert COOKIE_NAME not in response.cookies
        assert (await client.get("/app/style.css")).status_code == 200
        for path in ("/app/server.py", "/app/%2e%2e/server.py", "/app/secrets/qq-admin.env"):
            assert (await client.get(path)).status_code == 404
        assert (await client.get("/api/status")).status_code == 401
        assert (await client.get("/api/login-qr.png")).status_code == 401
    assert backend.status_calls == backend.qr_calls == 0


@pytest.mark.parametrize("origin", [None, "https://attacker.example", "null", "http://admin.example"])
async def test_login_rejects_missing_or_foreign_origin(web, origin):
    app, _, _ = web
    async with client_for(app) as client:
        headers = {} if origin is None else {"Origin": origin}
        response = await client.post("/api/login", json={"password": PASSWORD}, headers=headers)
        assert response.status_code == 403
        assert COOKIE_NAME not in client.cookies


async def test_tunnel_http_redirects_to_configured_https_origin_before_showing_login(web):
    app, backend, _ = web
    async with client_for(app) as client:
        response = await client.get("/?from=phone", headers={"X-Forwarded-Proto": "http"})
        assert response.status_code == 308
        assert response.headers["location"] == ORIGIN + "/?from=phone"
        assert response.headers["cache-control"] == "no-store"
        assert COOKIE_NAME not in response.cookies
        assert (await client.get("/", headers={"X-Forwarded-Proto": "https"})).status_code == 200
    assert backend.status_calls == backend.qr_calls == 0


async def test_login_cookie_security_csrf_and_authenticated_endpoints(web):
    app, backend, _ = web
    async with client_for(app) as client:
        csrf = await login(client)
        cookie = client.cookies.get(COOKIE_NAME)
        assert cookie and COOKIE_NAME.startswith("__Host-")
        response = await client.get("/api/session")
        assert response.json() == {"authenticated": True, "csrf_token": csrf}
        assert (await client.get("/api/status")).json()["bot_qq"] == 800
        qr = await client.post("/api/login-qr", headers={"Origin": ORIGIN, "X-CSRF-Token": csrf})
        assert qr.status_code == 200 and qr.json()["expires_at"] == 1120
        image = await client.get("/api/login-qr.png")
        assert image.content == PNG and image.headers["content-type"] == "image/png"
        assert image.headers["cache-control"] == "no-store"
        assert image.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in image.headers["content-security-policy"]
    assert backend.status_calls == backend.qr_calls == 1


async def test_cookie_attributes_protect_session_and_http_cannot_use_it(web):
    app, _, _ = web
    async with client_for(app) as client:
        response = await client.post("/api/login", json={"password": PASSWORD}, headers={"Origin": ORIGIN})
        cookie_header = response.headers["set-cookie"].lower()
        assert "secure" in cookie_header and "httponly" in cookie_header and "samesite=strict" in cookie_header
        assert "path=/" in cookie_header and "domain=" not in cookie_header
        response = await client.get("http://admin.example/api/status")
        assert response.status_code == 401


@pytest.mark.parametrize("csrf", [None, "synthetic-wrong-csrf"])
async def test_authenticated_mutations_require_session_bound_csrf(web, csrf):
    app, backend, _ = web
    async with client_for(app) as client:
        await login(client)
        headers = {"Origin": ORIGIN}
        if csrf:
            headers["X-CSRF-Token"] = csrf
        for path in ("/api/logout", "/api/login-qr"):
            assert (await client.post(path, headers=headers)).status_code == 403
        assert (await client.get("/api/session")).json()["authenticated"]
    assert backend.qr_calls == 0


async def test_logout_revokes_server_session_and_old_cookie_cannot_be_replayed(web):
    app, _, _ = web
    async with client_for(app) as client:
        csrf = await login(client)
        old_cookie = client.cookies.get(COOKIE_NAME)
        response = await client.post("/api/logout", headers={"Origin": ORIGIN, "X-CSRF-Token": csrf})
        assert response.status_code == 200
        assert (await client.get("/api/session")).json() == {"authenticated": False}
        client.cookies.set(COOKIE_NAME, old_cookie, domain="admin.example", path="/")
        assert (await client.get("/api/status")).status_code == 401


async def test_sessions_expire_and_password_relogin_rotates_session(web):
    app, _, clock = web
    async with client_for(app) as client:
        await login(client)
        old_cookie = client.cookies.get(COOKIE_NAME)
        await login(client)
        assert client.cookies.get(COOKIE_NAME) != old_cookie
        assert app.state.sessions.get(old_cookie) is None
        clock.now += SESSION_SECONDS + 1
        assert (await client.get("/api/status")).status_code == 401


async def test_bad_password_and_global_rate_limit_do_not_trust_forwarded_addresses(web):
    app, _, _ = web
    async with client_for(app) as client:
        for attempt in range(8):
            response = await client.post("/api/login", json={"password": "synthetic-wrong-password"},
                                         headers={"Origin": ORIGIN, "X-Forwarded-For": f"192.0.2.{attempt}"})
            assert response.status_code == 401
        response = await client.post("/api/login", json={"password": PASSWORD}, headers={"Origin": ORIGIN})
        assert response.status_code == 429


async def test_large_login_body_and_unknown_host_are_rejected(web):
    app, _, _ = web
    async with client_for(app) as client:
        response = await client.post("/api/login", content=b"x" * 5000,
                                     headers={"Origin": ORIGIN, "Content-Type": "application/json"})
        assert response.status_code == 413
        assert (await client.get("/healthz", headers={"Host": "attacker.example"})).status_code == 400


async def test_malformed_declared_body_length_returns_safe_client_error(web):
    app, _, _ = web
    async with client_for(app) as client:
        response = await client.post("/api/login", content=b"{}",
                                     headers={"Origin": ORIGIN, "Content-Length": "invalid"})
        assert response.status_code == 400


async def test_chunked_body_enforces_size_limit_without_content_length(web):
    app, _, _ = web

    async def chunks():
        for _ in range(3):
            yield b"x" * 2000

    async with client_for(app) as client:
        response = await client.post("/api/login", content=chunks(), headers={"Origin": ORIGIN})
        assert response.status_code == 413


@pytest.mark.parametrize("body", [
    {"password": "synthetic-sensitive-password" * 12},
    {"password": PASSWORD, "extra": "synthetic-sensitive-extra"},
    {"password": {"value": "synthetic-sensitive-password"}},
])
async def test_invalid_login_payload_does_not_echo_input_in_validation_response(web, body):
    app, _, _ = web
    async with client_for(app) as client:
        response = await client.post("/api/login", json=body, headers={"Origin": ORIGIN})
        assert response.status_code == 422
        assert "synthetic" not in response.text


async def test_non_ascii_csrf_header_is_rejected_without_server_error(web):
    app, _, _ = web
    async with client_for(app) as client:
        await login(client)
        response = await client.post("/api/login-qr", headers=[(b"Origin", ORIGIN.encode()),
                                                              (b"X-CSRF-Token", b"\xff")])
        assert response.status_code == 403


def test_session_storage_is_hashed_bounded_and_expiring():
    clock = Clock()
    sessions = BrowserSessions(clock=clock)
    tokens = [sessions.create()[0] for _ in range(20)]
    assert len(sessions.entries) == 16
    assert tokens[-1] not in sessions.entries
    assert sessions.get(tokens[-1]) is not None
    assert sessions.get(tokens[0]) is None
    clock.now += SESSION_SECONDS + 1
    assert sessions.get(tokens[-1]) is None
    sessions.create()
    assert len(sessions.entries) == 1


def test_login_budget_recovers_after_window():
    clock = Clock()
    budget = LoginBudget(clock=clock)
    assert all(budget.take() for _ in range(8))
    assert not budget.take()
    clock.now += 61
    assert budget.take()


class FakeProbe:
    def __init__(self, kind="reauth_required", reason="session_invalidated"):
        self.kind, self.reason, self.calls = kind, reason, 0

    async def sample(self):
        self.calls += 1
        return Probe(self.kind, self.reason, details={"heartbeat_age_seconds": 34.5,
                                                    "private_message": "synthetic-private-chat"})


def make_backend(tmp_path, *, probe=None, qr_provider=None):
    clock = Clock()
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, speech_enabled=False)
    db = Database(settings.database_path)
    return AdminBackend(tmp_path, settings, db, probe=probe or FakeProbe(), qr_provider=qr_provider,
                        clock=clock), db, clock


async def test_status_contains_only_selected_diagnostics_and_caches_concurrent_polls(tmp_path):
    probe = FakeProbe()
    backend, db, clock = make_backend(tmp_path, probe=probe)
    db.execute_script(SCHEMA)
    db.set_state("qq_supervisor", "status", {"status": "reauth_required", "reason": "session_invalidated",
                                            "at": clock.now, "credential": "synthetic-private-token"})
    db.set_state("private", "chat", "synthetic-private-chat")
    db.set_state("features", "websearch", False)
    with db.transaction() as conn:
        conn.execute("INSERT INTO qq_incidents VALUES(?,?,?,?,?,?,?)",
                     ("synthetic-incident", 900, 920, 930, None, "reauth_required", "session_invalidated"))
    before = db.path.read_bytes()
    results = await asyncio.gather(*(backend.status() for _ in range(6)))
    assert probe.calls == 1
    result = results[0]
    assert result["bot_qq"] == 800 and not result["ready"]
    assert result["features"] == {"vision": True, "websearch": False, "speech": False}
    assert result["heartbeat_age_seconds"] == 34.5
    assert result["incidents"][0]["started_at"] == 900
    serialized = json.dumps(result)
    assert "synthetic-private-token" not in serialized and "synthetic-private-chat" not in serialized
    assert db.path.read_bytes() == before
    clock.now += 6
    await backend.status()
    assert probe.calls == 2


async def test_status_handles_missing_incident_table_and_stale_supervisor(tmp_path):
    backend, _, _ = make_backend(tmp_path)
    result = await backend.status()
    assert result["incidents"] == []
    assert result["supervisor"]["status"] == "stale"


async def test_qr_refresh_is_serialized_limited_and_expires(tmp_path):
    calls = 0

    async def provider():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return LoginQR(PNG, clock.now)

    backend, _, clock = make_backend(tmp_path, qr_provider=provider)
    with pytest.raises(HTTPException) as error:
        backend.qr_image()
    assert error.value.status_code == 404
    results = await asyncio.gather(backend.refresh_qr(), backend.refresh_qr(), return_exceptions=True)
    assert calls == 1
    assert sum(isinstance(result, HTTPException) and result.status_code == 429 for result in results) == 1
    assert backend.qr_image() == PNG
    clock.now += 120
    with pytest.raises(HTTPException) as error:
        backend.qr_image()
    assert error.value.status_code == 404 and backend.qr is None


@pytest.mark.parametrize("reason", ["already_online", "qr_wrong_account", "qr_stale", "qr_unauthorized",
                                   "qr_refresh_failed", "qr_timeout", "qr_generating"])
async def test_qr_failure_produces_safe_actionable_error_and_clears_previous_image(tmp_path, reason):
    async def provider():
        raise QrUnavailable(reason)

    backend, _, clock = make_backend(tmp_path, qr_provider=provider)
    backend.qr = LoginQR(PNG, clock.now)
    with pytest.raises(HTTPException) as error:
        await backend.refresh_qr()
    assert error.value.status_code == 409
    assert backend.qr is None
    assert "synthetic" not in error.value.detail


async def test_online_status_clears_qr_before_further_image_requests(tmp_path):
    backend, _, clock = make_backend(tmp_path, probe=FakeProbe("online", "qq_online"))
    backend.qr = LoginQR(PNG, clock.now)
    assert (await backend.status())["ready"]
    with pytest.raises(HTTPException) as error:
        backend.qr_image()
    assert error.value.status_code == 404


@pytest.mark.parametrize("phase,expected", [("waiting_qrcode", "waiting_qrcode"),
                                          ("generating_qrcode", "generating_qrcode"),
                                          ("synthetic-private-value", "unknown")])
async def test_status_exposes_only_known_login_phases(tmp_path, phase, expected):
    class PhaseProbe:
        async def sample(self):
            return Probe("reconnecting", "native_recovery_in_progress", details={"login_phase": phase})
    backend, _, _ = make_backend(tmp_path, probe=PhaseProbe())
    result = await backend.status()
    assert result["login_phase"] == expected
    assert "synthetic-private-value" not in json.dumps(result)


def test_prepare_credentials_are_private_idempotent_and_resettable(tmp_path):
    from scripts.admin_web import prepare

    access_path = prepare(tmp_path, ORIGIN)
    config_path = tmp_path / "secrets/qq-admin.env"
    access = json.loads(access_path.read_text())
    original_hash = load_config(config_path).password_hash
    assert access["url"] == ORIGIN and verify_password(access["password"], original_hash)
    assert access_path.stat().st_mode & 0o777 == 0o600
    assert config_path.stat().st_mode & 0o777 == 0o600
    assert access_path.parent.stat().st_mode & 0o777 == 0o700
    prepare(tmp_path, "https://other.example")
    changed = json.loads(access_path.read_text())
    assert changed["password"] == access["password"] and changed["url"] == "https://other.example"
    assert load_config(config_path).password_hash == original_hash
    prepare(tmp_path, ORIGIN, reset_password=True)
    reset = json.loads(access_path.read_text())
    assert reset["password"] != access["password"]
    assert verify_password(reset["password"], load_config(config_path).password_hash)


def test_prepare_rejects_symlink_credential_directory(tmp_path):
    from scripts.admin_web import prepare

    destination = tmp_path / "other"
    destination.mkdir()
    (tmp_path / "secrets").symlink_to(destination, target_is_directory=True)
    with pytest.raises(ValueError):
        prepare(tmp_path, ORIGIN)


async def test_native_online_flag_does_not_claim_business_readiness_when_qr_is_rejected(tmp_path):
    async def provider():
        raise QrUnavailable('already_online')
    backend, _, _ = make_backend(tmp_path, probe=FakeProbe('core_unhealthy', 'qq_network_timeout'), qr_provider=provider)
    with pytest.raises(HTTPException) as failure:
        await backend.refresh_qr()
    assert failure.value.status_code == 409
    assert '实际消息连接未就绪' in failure.value.detail
    assert '正在更新连接状态' not in failure.value.detail


async def test_pending_probe_settles_into_recovery_without_advertising_qr(tmp_path):
    class PendingProbe:
        samples = iter([
            Probe("unknown", "qq_network_check_pending", details={"qq_native_login": True, "login_phase": "ready"}),
            Probe("core_unhealthy", "qq_network_timeout", details={"qq_native_login": True, "login_phase": "ready"}),
        ])

        async def sample(self):
            return next(self.samples)

    backend, _, _ = make_backend(tmp_path, probe=PendingProbe())
    result = await backend.status()
    assert result["status"] == "core_unhealthy" and not result["ready"]
    assert result["recovery_available"] and not result["qr_available"]


@pytest.mark.parametrize("kind,reason,phase,hint", [
    ("unknown", "qq_network_unverified", "ready", "等待页面确认"),
    ("transport_down", "heartbeat_stale", "ready", "消息连接暂未就绪"),
    ("core_unhealthy", "qq_network_timeout", "qrcode_scanned", "手机登录确认正在进行"),
])
async def test_qr_conflict_only_advertises_an_available_action(tmp_path, kind, reason, phase, hint):
    class NativeProbe:
        async def sample(self):
            return Probe(kind, reason, details={"qq_native_login": True, "login_phase": phase})

    async def provider():
        raise QrUnavailable("already_online")

    backend, _, _ = make_backend(tmp_path, probe=NativeProbe(), qr_provider=provider)
    result = await backend.status()
    assert not result["recovery_available"] and not result["qr_available"]
    with pytest.raises(HTTPException) as error:
        await backend.refresh_qr()
    assert error.value.status_code == 409 and hint in error.value.detail
    assert "可点击" not in error.value.detail


async def test_manual_recovery_route_requires_admin_origin_and_csrf(web):
    from types import SimpleNamespace
    app, backend, _ = web
    calls=[]
    async def begin():
        calls.append('explicit')
        return {'ok':True,'status':'running'}
    backend.recovery=SimpleNamespace(begin=begin)
    async with client_for(app) as client:
        assert (await client.post('/api/recover-qq',headers={'Origin':ORIGIN})).status_code==401
        csrf=await login(client)
        assert (await client.post('/api/recover-qq',headers={'Origin':ORIGIN})).status_code==403
        assert (await client.post('/api/recover-qq',headers={'Origin':'https://evil.example','X-CSRF-Token':csrf})).status_code==403
        response=await client.post('/api/recover-qq',headers={'Origin':ORIGIN,'X-CSRF-Token':csrf})
        assert response.status_code==200 and response.json()['status']=='running'
    assert calls==['explicit']

class _NeroNetQR:
    def __init__(self):
        self.is_waiting = True
        self.expired = False
        self.failed = False
        self.wait_calls = 0
        self.actions = []

    async def waiting(self):
        self.wait_calls += 1
        return self.is_waiting

    async def capture(self, *, refresh=False):
        self.actions.append(refresh)
        if not self.is_waiting:
            raise QrUnavailable("qr_stale")
        if self.failed:
            raise QrUnavailable("qr_timeout")
        if self.expired:
            if not refresh:
                raise QrUnavailable("qr_generating")
            self.expired = False
            return PNG + b"new"
        return PNG


def _neronet_web(tmp_path, kind):
    clock, qr, probe = Clock(), _NeroNetQR(), FakeProbe()
    probe.kind = kind
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, qq_protocol_backend="neronet")
    db = Database(settings.database_path)
    backend = AdminBackend(tmp_path, settings, db, probe=probe, neronet_qr=qr, clock=clock)
    app = create_app(tmp_path, AdminConfig(ORIGIN, ENCODED), settings=settings, backend=backend, clock=clock)
    return app, qr, probe, clock


@pytest.mark.parametrize("kind", ["online", "wrong_account", "unknown"])
async def test_neronet_online_or_unconfirmed_does_not_capture(tmp_path, kind):
    app, qr, _, _ = _neronet_web(tmp_path, kind)
    qr.is_waiting = False
    async with client_for(app) as client:
        csrf = await login(client)
        headers = {"Origin": ORIGIN, "X-CSRF-Token": csrf}
        status = (await client.get("/api/status")).json()
        assert status["ready"] == (kind == "online")
        assert not status["qr_available"] and status["login_phase"] == "unknown"
        assert (await client.get("/api/login-qr.png")).status_code == 404
        assert (await client.post("/api/login-qr", headers=headers)).status_code == 409
        assert (await client.post("/api/recover-qq", headers=headers)).status_code == 409
    assert not qr.actions and qr.wait_calls == int(kind == "unknown")


async def test_neronet_waiting_expiration_rate_limit_and_online_transition(tmp_path):
    app, qr, probe, clock = _neronet_web(tmp_path, "unknown")
    async with client_for(app) as client:
        assert (await client.get("/api/login-qr.png")).status_code == 401
        assert (await client.post("/api/login-qr", headers={"Origin": ORIGIN})).status_code == 401
        csrf = await login(client)
        assert (await client.post("/api/login-qr", headers={"Origin": ORIGIN})).status_code == 403
        assert (await client.post("/api/login-qr", headers={"Origin": "https://wrong.test",
                                                            "X-CSRF-Token": csrf})).status_code == 403
        assert qr.actions == [] and qr.wait_calls == 0
        headers = {"Origin": ORIGIN, "X-CSRF-Token": csrf}
        assert (await client.get("/api/status")).json()["qr_available"]
        image = await client.get("/api/login-qr.png")
        assert image.content == PNG and image.headers["cache-control"] == "no-store"
        qr.expired = True
        assert (await client.get("/api/login-qr.png")).status_code == 404
        assert qr.expired
        new = await client.post("/api/login-qr", headers=headers)
        assert new.content == PNG + b"new" and new.headers["cache-control"] == "no-store"
        assert new.headers["content-type"] == "image/png"
        assert (await client.post("/api/login-qr", headers=headers)).status_code == 429
        probe.kind = "online"
        clock.now += 6
        assert not (await client.get("/api/status")).json()["qr_available"]
        assert (await client.get("/api/login-qr.png")).status_code == 404
    assert qr.actions == [False, False, True]


async def test_neronet_failed_capture_and_live_state_race_are_safe(tmp_path):
    app, qr, _, clock = _neronet_web(tmp_path, "unknown")
    async with client_for(app) as client:
        csrf = await login(client)
        headers = {"Origin": ORIGIN, "X-CSRF-Token": csrf}
        assert (await client.get("/api/status")).json()["qr_available"]
        qr.failed = True
        failure = await client.post("/api/login-qr", headers=headers)
        assert failure.status_code == 409 and "SSH" in failure.json()["detail"]
        qr.is_waiting = False
        raced = await client.get("/api/login-qr.png")
        assert raced.status_code == 404 and "暂停取码" in raced.json()["detail"]
        clock.now += 6
        assert not (await client.get("/api/status")).json()["qr_available"]
