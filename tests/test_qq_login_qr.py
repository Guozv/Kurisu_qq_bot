"""QR email images must encode the fresh, authenticated local login payload."""
import hashlib
import json

import httpx
import png
import pytest
import qrcode

from packages.core.config import Settings
from packages.core.db import Database
from services.qq_supervisor.login_qr import LoginQRProvider
from services.qq_supervisor.mail import QrUnavailable

OLD = "https://txz.qq.com/p?k=synthetic-old-session&f=1600001603"
NEW = "https://txz.qq.com/p?k=synthetic-new-session&f=1600001603"
OTHER = "https://txz.qq.com/p?k=synthetic-next-session&f=1600001603"
SECRET = "synthetic-webui-secret"


def offline(url=OLD, **overrides):
    return {"isLogin": False, "isOffline": False, "loginPhase": "waiting_qrcode", "coreReady": False,
            "qrcodeurl": url, **overrides}


class Backend:
    def __init__(self, *, states=None, refreshed=NEW, refresh_error=False, expired_once=False, always_unauthorized=False,
                 account="800", auth_failure=False):
        self.states = states or [offline(), offline(NEW), offline(NEW)]
        self.refreshed, self.refresh_error = refreshed, refresh_error
        self.expired_once, self.always_unauthorized, self.auth_failure = expired_once, always_unauthorized, auth_failure
        self.account = account
        self.auth_calls = self.state_calls = self.refresh_calls = 0
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        assert request.url.host == "127.0.0.1" and request.url.port == 16099
        if request.url.path == "/api/auth/login":
            self.auth_calls += 1
            assert json.loads(request.content)["hash"] == hashlib.sha256((SECRET + ".napcat").encode()).hexdigest()
            if self.auth_failure:
                return httpx.Response(401, json={"code": -1, "message": "Unauthorized"})
            return httpx.Response(200, json={"code": 0, "data": {"Credential": "synthetic-credential"}})
        assert request.headers["Authorization"] == "Bearer synthetic-credential"
        if request.url.path == "/api/QQLogin/CheckLoginStatus":
            if self.expired_once or self.always_unauthorized:
                self.expired_once = False
                return httpx.Response(200, json={"code": -1, "message": "Unauthorized"})
            state = self.states[min(self.state_calls, len(self.states) - 1)]
            self.state_calls += 1
            return httpx.Response(200, json={"code": 0, "data": state})
        if request.url.path == "/api/QQLogin/GetQQLoginInfo":
            return httpx.Response(200, json={"code": 0, "data": {"uin": self.account}})
        if request.url.path == "/api/QQLogin/RefreshQRcode":
            self.refresh_calls += 1
            if self.refresh_error:
                return httpx.Response(200, json={"code": -1, "message": "Sensitive login response " + SECRET})
            return httpx.Response(200, json={"code": 0, "data": {"qrcodeurl": self.refreshed}})
        raise AssertionError("Unexpected endpoint")


def make_provider(tmp_path, backend, **kwargs):
    (tmp_path / ".env").write_text("NAPCAT_WEBUI_TOKEN=" + SECRET + "\n")
    settings = Settings(_env_file=None, bot_qq=800, data_dir=tmp_path)
    db = Database(settings.database_path)

    async def no_commands(*args, **kw):
        raise AssertionError("Capturing a login QR must not execute Docker or shell commands")

    return LoginQRProvider(tmp_path, db, settings, runner=no_commands, transport=httpx.MockTransport(backend),
                           clock=lambda: 1000.0, **kwargs)


async def test_real_png_encodes_exact_fresh_payload_without_cache_or_external_requests(tmp_path, monkeypatch):
    backend = Backend()
    provider = make_provider(tmp_path, backend)
    before = set(tmp_path.iterdir())
    encoded = []
    original = qrcode.QRCode.add_data

    def observe(self, data, *args, **kwargs):
        encoded.append(data)
        return original(self, data, *args, **kwargs)

    monkeypatch.setattr(qrcode.QRCode, "add_data", observe)
    result = await provider()
    assert encoded == [NEW]
    width, height, rows, metadata = png.Reader(bytes=result.png).read()
    assert width == height and 200 <= width <= 2048
    assert 24 < len(result.png) < 512 * 1024
    assert result.generated_at == 1000.0
    assert set(tmp_path.iterdir()) == before
    assert len(list(rows)) == height
    assert backend.refresh_calls == 1 and backend.state_calls == 3
    assert SECRET not in repr(result) and NEW not in repr(result)


@pytest.mark.parametrize("url", [
    "http://txz.qq.com/p?k=synthetic", "https://evil.example/p?k=synthetic",
    "https://txz.qq.com.evil.example/p?k=synthetic", "https://user:pass@txz.qq.com/p?k=synthetic",
    "https://txz.qq.com:8443/p?k=synthetic", "https://txz.qq.com/p?k=synthetic#fragment",
    "javascript:alert(1)", "https://txz.qq.com/p?k=synthetic\n", "", None,
])
async def test_untrusted_or_invalid_payload_never_becomes_a_login_image(tmp_path, url):
    provider = make_provider(tmp_path, Backend(refreshed=url))
    with pytest.raises(QrUnavailable) as error:
        await provider()
    assert error.value.reason == "qr_refresh_failed"
    assert SECRET not in str(error.value)


async def test_already_online_cancels_refresh_before_new_login_is_requested(tmp_path):
    backend = Backend(states=[offline(isLogin=True)])
    with pytest.raises(QrUnavailable) as error:
        await make_provider(tmp_path, backend)()
    assert error.value.reason == "already_online"
    assert backend.refresh_calls == 0


async def test_wrong_online_account_is_not_treated_as_expected_bot(tmp_path):
    backend = Backend(states=[offline(isLogin=True)], account="801")
    with pytest.raises(QrUnavailable) as error:
        await make_provider(tmp_path, backend)()
    assert error.value.reason == "qr_wrong_account"
    assert backend.refresh_calls == 0


async def test_unidentified_online_account_cannot_cancel_expected_bot_incident(tmp_path):
    backend = Backend(states=[offline(isLogin=True)], account=None)
    with pytest.raises(QrUnavailable) as error:
        await make_provider(tmp_path, backend)()
    assert error.value.reason == "qr_unavailable"
    assert backend.refresh_calls == 0


@pytest.mark.parametrize("phase", ["qrcode_scanned", "initializing", "reconnecting"])
async def test_login_confirmation_in_progress_is_not_replaced_by_another_qr(tmp_path, phase):
    backend = Backend(states=[offline(loginPhase=phase)])
    with pytest.raises(QrUnavailable) as error:
        await make_provider(tmp_path, backend)()
    assert error.value.reason == "qr_unavailable"
    assert backend.refresh_calls == 0


async def test_refresh_must_change_previous_payload(tmp_path):
    backend = Backend(refreshed=OLD)
    with pytest.raises(QrUnavailable) as error:
        await make_provider(tmp_path, backend)()
    assert error.value.reason == "qr_stale"
    assert backend.state_calls == 1


@pytest.mark.parametrize("states", [
    [offline(), offline(OTHER)],
    [offline(), offline(NEW), offline(OTHER)],
])
async def test_session_change_before_or_after_render_discards_the_image(tmp_path, states):
    with pytest.raises(QrUnavailable) as error:
        await make_provider(tmp_path, Backend(states=states))()
    assert error.value.reason == "qr_stale"


async def test_account_logging_in_during_capture_discards_unneeded_image(tmp_path):
    backend = Backend(states=[offline(), offline(NEW), offline(NEW, isLogin=True)])
    with pytest.raises(QrUnavailable) as error:
        await make_provider(tmp_path, backend)()
    assert error.value.reason == "already_online"


async def test_http_200_expired_webui_token_is_reauthenticated_once(tmp_path):
    backend = Backend(expired_once=True)
    result = await make_provider(tmp_path, backend)()
    assert result.png.startswith(b"\x89PNG\r\n\x1a\n")
    assert backend.auth_calls == 2 and backend.refresh_calls == 1


async def test_persistent_auth_rejection_does_not_loop_or_request_qr(tmp_path):
    backend = Backend(always_unauthorized=True)
    with pytest.raises(QrUnavailable) as error:
        await make_provider(tmp_path, backend)()
    assert error.value.reason == "qr_unauthorized"
    assert backend.auth_calls == 2 and backend.refresh_calls == 0


async def test_bad_webui_login_is_safe_and_never_refreshes(tmp_path):
    backend = Backend(auth_failure=True)
    with pytest.raises(QrUnavailable) as error:
        await make_provider(tmp_path, backend)()
    assert error.value.reason == "qr_unauthorized"
    assert backend.auth_calls == 1 and backend.refresh_calls == 0


async def test_refresh_failure_does_not_leak_sensitive_response(tmp_path):
    with pytest.raises(QrUnavailable) as error:
        await make_provider(tmp_path, Backend(refresh_error=True))()
    assert error.value.reason == "qr_refresh_failed"
    assert SECRET not in str(error.value)


async def test_timeout_discards_private_error_text(tmp_path):
    backend = Backend()
    provider = make_provider(tmp_path, backend)

    def unavailable(request):
        raise httpx.ReadTimeout("private details " + SECRET, request=request)

    provider.transport = httpx.MockTransport(unavailable)
    with pytest.raises(QrUnavailable) as error:
        await provider()
    assert error.value.reason == "qr_timeout"
    assert SECRET not in str(error.value)


async def test_native_refresh_waits_longer_than_its_ten_second_generation_window(tmp_path):
    backend = Backend()
    result = await make_provider(tmp_path, backend)()
    assert result.png.startswith(b'\x89PNG')
    refresh = next(r for r in backend.requests if r.url.path.endswith('/RefreshQRcode'))
    assert refresh.extensions['timeout']['read'] > 10
    reads = [r for r in backend.requests if r.url.path.endswith('/CheckLoginStatus')]
    assert all(r.extensions['timeout']['read'] == 3 for r in reads)


async def test_generating_phase_reports_specific_state_without_invalidating_pending_qr(tmp_path):
    backend = Backend(states=[offline(loginPhase='generating_qrcode')])
    with pytest.raises(QrUnavailable) as error:
        await make_provider(tmp_path, backend)()
    assert error.value.reason == 'qr_generating'
    assert backend.refresh_calls == 0
