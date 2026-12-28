"""Entirely offline OAuth checks, including real signatures and a loopback redirect."""

import base64
import hashlib
import json
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from packages.core.chatgpt_login import API, AUTH, PLAN, SCOPES, TOKEN, ChatGPTLogin, LoginError
from scripts.connect_search import handler


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class Issuer:
    def __init__(self, key):
        self.key = key
        self.requests = []
        self.parameters = {}
        self.scopes = SCOPES
        self.fail_keys = False
        self.fail_revoke = False
        self.nonce = ""
        self.claims = {}

    def __call__(self, request):
        url = str(request.url)
        self.requests.append(url)
        if url == AUTH + "/.well-known/jwks.json":
            if self.fail_keys:
                raise httpx.ConnectError("do not return errors containing private data")
            return httpx.Response(
                200,
                json={
                    "keys": [
                        dict(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True), kid="k")
                    ]
                },
            )
        if url == TOKEN:
            fields = parse_qs(request.content.decode())
            self.parameters = fields
            assert fields["resource"] == [API] and fields["client_id"] == ["app-one"]
            assert "client_secret" not in fields
            refresh = fields["grant_type"] == ["refresh_token"]
            claims = dict(iss=AUTH, aud="app-one", sub="person", nonce=self.nonce, exp=time.time() + 600)
            token = jwt.encode({**claims, **self.claims}, self.key, algorithm="RS256", headers={"kid": "k"})
            return httpx.Response(
                200,
                json={
                    "access_token": "fresh" if refresh else "first",
                    "refresh_token": "replacement" if refresh else "first-refresh",
                    "expires_in": 3600,
                    "scope": self.scopes,
                    "id_token": token,
                },
            )
        if url == API + "/models":
            assert request.headers["authorization"].startswith("Bearer ")
            return httpx.Response(
                200,
                json={
                    "models": [{"visibility": "list", "slug": x} for x in ("a", "b")]
                    + [{"visibility": "hide", "slug": "other"}]
                },
            )
        if url == AUTH + "/.well-known/openid-configuration":
            return httpx.Response(200, json={"revocation_endpoint": AUTH + "/revoke"})
        if url == AUTH + "/revoke":
            assert "refresh_token" in request.content.decode()
            return httpx.Response(500 if self.fail_revoke else 200)
        raise AssertionError(url)


@pytest.fixture
def setup(tmp_path, signing_key):
    server = Issuer(signing_key)
    login = ChatGPTLogin(tmp_path / "auth", transport=httpx.MockTransport(server))
    auth, url = login.begin(16456)
    server.nonce = auth.nonce
    params = {"code": "xyz", "state": auth.state, "client_id": "app-one"}
    return login, server, auth, url, params


def test_register_and_reauthorize_uses_own_client_and_stable_host(setup):
    account, issuer, auth, url, params = setup
    fields = parse_qs(urlsplit(url).query)
    assert fields["agent_name_hint"] == ["Kurisu QQ Bot"]
    assert fields["client_id"] == ["dynamic_agent_client"]
    host = fields["ext_agent_host_id"][0]
    assert host.startswith("urn:uuid:") and uuid.UUID(host).version == 4
    assert fields["code_challenge"] == [
        base64.urlsafe_b64encode(hashlib.sha256(auth.verifier.encode()).digest()).decode().rstrip("=")
    ]
    account.finish(auth, params)
    assert issuer.parameters["redirect_uri"] == ["http://127.0.0.1:16456/auth/callback"]
    assert issuer.parameters["code_verifier"] == [auth.verifier]
    assert account.access().token == "first" and account.access().model == "a"
    assert "first" not in repr(account.access()) and "first" not in str(account.status())
    assert (account.root.stat().st_mode & 0o777) == 0o700 and (account.file.stat().st_mode & 0o777) == 0o600
    rev = account.access().revision
    account.select("b")
    assert not account.current(rev) and account.access().model == "b"
    with pytest.raises(LoginError):
        account.select("other")
    with pytest.raises(LoginError, match="state"):
        account.finish(auth, params)
    assert account.logout() and not account.status()["connected"]
    newer, redirect = account.begin(16456)
    assert newer.client_id == "app-one" and newer.state != auth.state
    assert parse_qs(urlsplit(redirect).query)["ext_agent_host_id"] == fields["ext_agent_host_id"]
    assert "agent_name_hint" not in redirect
    with pytest.raises(LoginError, match="client"):
        account.finish(newer, dict(params, state=newer.state, client_id="another"))


@pytest.mark.parametrize(
    "claims", [{"aud": "other"}, {"iss": "other"}, {"exp": 1}, {"nonce": "other"}, {"azp": "other"}]
)
def test_untrusted_id(setup, claims):
    account, issuer, auth, _, params = setup
    issuer.claims = claims
    with pytest.raises(LoginError, match="identity"):
        account.finish(auth, params)
    assert not account.status()["connected"]


def test_refresh_once_and_keep_rotated_token_when_keys_down(setup):
    account, issuer, auth, _, params = setup
    account.finish(auth, params)
    account._save(dict(account._read(), expires_at=0))
    issuer.fail_keys = True
    with pytest.raises(LoginError):
        account.access()
    assert "pending" in account._read()
    assert not account.current(account._read()["revision"])
    assert "first-refresh" not in account.file.read_text()
    issuer.fail_keys = False
    with ThreadPoolExecutor(max_workers=5) as pool:
        assert list(pool.map(lambda _: account.access().token, range(5))) == ["fresh"] * 5
    assert account._read()["refresh_token"] == "replacement"
    assert issuer.requests.count(TOKEN) == 2
    assert issuer.parameters["refresh_token"] == ["first-refresh"]
    assert "scope" not in issuer.parameters


def test_identity_only_and_invalid_callback_do_not_authorize_inference(setup):
    account, issuer, auth, _, params = setup
    for record in (
        dict(params, state="bad"),
        dict(params, error="access_denied"),
        dict(params, client_id=""),
    ):
        with pytest.raises(LoginError):
            account.finish(auth, record)
    with pytest.raises(LoginError):
        account.finish(replace(auth, until=0), params)
    assert not issuer.requests
    issuer.scopes = SCOPES.replace(PLAN, "")
    account.finish(auth, params)
    assert account.status()["connected"] and not account.status()["plan"]
    with pytest.raises(LoginError):
        account.access()
    assert API + "/models" not in issuer.requests


def test_ui_protects_login_and_strips_callback(setup, capsys):
    account, issuer, _, _, params = setup
    with ThreadingHTTPServer(("127.0.0.1", 0), handler(account)) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with httpx.Client(base_url=base, trust_env=False) as client:
                page = client.get("/")
                assert "连接 ChatGPT" in page.text and page.headers["cache-control"] == "no-store"
                csrf = page.text.split('name="csrf" value="')[1].split('"')[0]
                data = {"csrf": csrf}
                assert client.post("/connect", data=data).status_code == 403
                assert (
                    client.post("/connect", data=data, headers={"Origin": "http://other.local"}).status_code
                    == 403
                )
                assert client.get("/", headers={"Host": "other.local"}).status_code == 403
                response = client.post("/connect", data=data, headers={"Origin": base})
                fields = parse_qs(urlsplit(response.headers["location"]).query)
                issuer.nonce = fields["nonce"][0]
                resp = client.get("/auth/callback", params=dict(params, state=fields["state"][0]))
                assert resp.headers["location"] == "/"
                result = client.get("/").text
                assert "已连接" in result and "first-refresh" not in result
                assert "code=xyz" not in str(capsys.readouterr())
        finally:
            server.shutdown()
    assert json.loads(account.file.read_text())["client_id"] == "app-one"


@pytest.mark.skipif(os.environ.get("RUN_BROWSER_TESTS") != "1", reason="requires test Chromium")
def test_chromium_connect_and_return_without_contacting_auth_service(setup):
    browser_api = pytest.importorskip("playwright.sync_api")
    account, issuer, _, _, params = setup

    class Consent(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            fields = parse_qs(urlsplit(self.path).query)
            if "nonce" not in fields:
                self.send_error(404)
                return
            issuer.nonce = fields["nonce"][0]
            target = (
                fields["redirect_uri"][0] + "?state=" + fields["state"][0] + "&code=xyz&client_id=app-one"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(f'<a href="{target}">Agree</a>'.encode())

    original = account.begin
    with (
        ThreadingHTTPServer(("127.0.0.1", 0), handler(account)) as server,
        ThreadingHTTPServer(("127.0.0.1", 0), Consent) as identity,
    ):

        def offline(port):
            attempt, location = original(port)
            return attempt, location.replace(AUTH, f"http://localhost:{identity.server_port}")

        account.begin = offline
        for s in (server, identity):
            threading.Thread(target=s.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with browser_api.sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                tab = browser.new_page()
                tab.goto(base)
                tab.get_by_role("button", name="连接 ChatGPT").click(timeout=4000)
                tab.get_by_text("Agree").click(timeout=4000)
                tab.get_by_text("已连接", exact=True).wait_for(timeout=4000)
                assert tab.url == base + "/"
                assert not any(v in tab.content() for v in ("first-refresh", "code=xyz"))
                browser.close()
        finally:
            for s in (server, identity):
                s.shutdown()


def test_auth_region_denial_never_creates_a_connected_session(setup):
    account, issuer, auth, _, params = setup
    with pytest.raises(LoginError, match="region"):
        account.finish(auth, dict(params, error="unsupported_country_region_territory"))
    assert not issuer.requests and not account.status()["connected"]
    account.transport = httpx.MockTransport(
        lambda r: httpx.Response(
            403,
            json={
                "error": {"code": "unsupported_country_region_territory", "message": "service-message-hidden"}
            },
        )
    )
    with pytest.raises(LoginError, match="^region$"):
        account.finish(auth, params)
    assert not account.status()["connected"]


def test_repair_unregistered_bare_uuid_without_rotating_host(tmp_path):
    account = ChatGPTLogin(tmp_path / "auth")
    raw = uuid.uuid4()
    with account._guard():
        account._save({"host": str(raw)})
    for port in (16456, 16457):
        _, url = account.begin(port)
        assert parse_qs(urlsplit(url).query)["ext_agent_host_id"] == [raw.urn]
        assert account._read() == {"host": raw.urn}


def test_temporarily_unavailable_exchange_keeps_registration_without_token(setup):
    from scripts.connect_search import notice

    login, _, auth, _, params = setup
    login.transport = httpx.MockTransport(lambda req: httpx.Response(503, text="private response"))
    with pytest.raises(LoginError) as err:
        login.finish(auth, dict(params, client_id="oaiapp_newclient"))
    assert notice(err.value) == ("exchange_http_503", "授权码交换失败（HTTP 503）。")
    assert not login.status()["connected"]
    assert login.begin(16456)[0].client_id == "oaiapp_newclient"


def test_string_token_expiry_and_missing_offline_access_are_handled_safely(setup):
    login, issuer, auth, _, params = setup

    def post(req):
        reply = issuer(req)
        if str(req.url) == TOKEN:
            grant = reply.json()
            grant.pop("refresh_token")
            return httpx.Response(200, json=dict(grant, expires_in="3600"))
        return reply

    login.transport = httpx.MockTransport(post)
    login.finish(auth, params)
    assert login.access().model == "a"
    login._save(dict(login._read(), expires_at=0))
    with pytest.raises(LoginError, match="expired"):
        login.access()


def test_ui_does_not_disclose_arbitrary_errors():
    from scripts.connect_search import notice

    for error in (OSError("/secret/path"), ValueError("id_token"), LoginError("exchange_http_200\nraw")):
        assert all(x not in str(notice(error)) for x in ("secret", "id_token", "raw"))


@pytest.mark.parametrize("failure", [httpx.ReadTimeout, httpx.WriteError, httpx.ConnectError])
def test_refresh_lost_reply_after_write_is_never_replayed_even_after_restart(setup, failure):
    account, issuer, auth, _, params = setup
    account.finish(auth, params)
    revision = account.access().revision
    account._save(dict(account._read(), expires_at=0))
    attempts = []

    def lose_reply(request):
        attempts.append(request.url)
        assert not account._read()["refresh_token"]
        request.extensions["trace"]("http11.send_request_headers.started", {"request": request})
        raise failure("sensitive text")

    account.transport = httpx.MockTransport(lose_reply)
    with pytest.raises(LoginError, match="^refresh_uncertain$"):
        account.access()
    restarted = ChatGPTLogin(account.root, transport=account.transport)
    assert not restarted.current(revision) and not restarted.status()["connected"]
    for operation in (restarted.access, restarted.catalog):
        with pytest.raises(LoginError, match="^refresh_uncertain$"):
            operation()
    assert len(attempts) == 1
    assert "first-refresh" not in account.file.read_text()
    # An explicit new login starts a fresh session and clears the stale marker.
    restarted.transport = httpx.MockTransport(issuer)
    attempt, _ = restarted.begin(16456)
    issuer.nonce = attempt.nonce
    restarted.finish(attempt, dict(params, state=attempt.state))
    assert "pending" not in restarted._read() and restarted.access().revision != revision


def test_refresh_crash_after_rotation_cannot_leave_old_token_on_disk(setup, monkeypatch):
    account, issuer, auth, _, params = setup
    account.finish(auth, params)
    account._save(dict(account._read(), expires_at=0))
    save = account._save

    def interrupted(data):
        if "grant" in data.get("pending", {}):
            raise OSError("filesystem unavailable")
        save(data)

    monkeypatch.setattr(account, "_save", interrupted)
    with pytest.raises(OSError):
        account.access()
    restarted = ChatGPTLogin(account.root, transport=account.transport)
    with pytest.raises(LoginError, match="refresh_uncertain"):
        restarted.access()
    assert issuer.requests.count(TOKEN) == 2
    assert not restarted.logout()
    assert not restarted.status()["connected"]
    assert AUTH + "/revoke" not in issuer.requests


def test_refresh_preserves_grant_after_proven_unsent_error(setup, monkeypatch):
    account, issuer, auth, _, params = setup
    account.finish(auth, params)
    old = dict(account._read(), expires_at=0)
    account._save(old)
    attempts = []

    def unsent(request):
        attempts.append(request.url)
        raise httpx.ConnectError("down")

    monkeypatch.setattr("packages.core.chatgpt_login._CONNECT_BACKOFF", (0, 0))
    account.transport = httpx.MockTransport(unsent)
    with pytest.raises(LoginError, match="exchange_network"):
        account.access()
    assert len(attempts) == 3 and account._read() == old
    account.transport = httpx.MockTransport(issuer)
    assert account.access().token == "fresh"


def test_repeated_callback_after_lost_code_exchange_requires_new_attempt(setup):
    account, _, auth, _, params = setup
    attempts = []

    def lose_reply(request):
        attempts.append(request.url)
        raise httpx.ReadTimeout("lost")

    account.transport = httpx.MockTransport(lose_reply)
    with pytest.raises(LoginError, match="exchange_timeout"):
        account.finish(auth, params)
    with pytest.raises(LoginError, match="state"):
        account.finish(auth, params)
    assert not account.status()["connected"] and len(attempts) == 1


def test_logout_forgets_local_grant_even_if_revocation_reply_lost(setup):
    account, issuer, auth, _, params = setup
    account.finish(auth, params)
    revision = account.access().revision

    def lost(request):
        response = issuer(request)
        if str(request.url) == AUTH + "/revoke":
            raise httpx.ReadError("lost")
        return response

    account.transport = httpx.MockTransport(lost)
    assert not account.logout()
    assert not account.current(revision) and not account.status()["connected"]
    assert issuer.requests.count(AUTH + "/revoke") == 1
