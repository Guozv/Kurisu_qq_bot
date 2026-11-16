"""Capture fresh QQ login state and render its QR locally, without public URLs."""
from __future__ import annotations

import asyncio
import hashlib
import io
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values

from .mail import LoginQR, QrUnavailable, QR_CAPTURE_TIMEOUT_SECONDS

LOGIN_HOSTS = {"txz.qq.com", "ptlogin2.qq.com", "ssl.ptlogin2.qq.com", "xui.ptlogin2.qq.com"}
BUSY_PHASES = {"reconnecting", "quick_login", "quick_logging_in", "logging_in", "initializing",
               "qrcode_scanned", "generating_qrcode"}


def _valid_url(value):
    if not isinstance(value, str) or not 12 <= len(value) <= 2048:
        return False
    try:
        url = urlsplit(value)
        return (url.scheme == "https" and url.hostname in LOGIN_HOSTS and url.port in {None, 443}
                and not url.username and not url.password and not url.fragment
                and not any(ord(c) < 33 or ord(c) > 126 for c in value))
    except ValueError:
        return False


def _render_png(url):
    # Pure-Python encoder; the short-lived URL never leaves this process.
    import qrcode
    from qrcode.image.pure import PyPNGImage

    code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=4)
    code.add_data(url)
    code.make(fit=True)
    output = io.BytesIO()
    code.make_image(image_factory=PyPNGImage).save(output)
    return output.getvalue()


class LoginQRProvider:
    def __init__(self, root: Path, db, settings, *, runner=None, transport=None, clock=time.time):
        self.root = Path(root).resolve()
        self.db, self.settings, self.clock = db, settings, clock
        self.transport = transport
        # Kept in the constructor contract; no Docker or subprocess is needed.
        self.runner = runner
        self._credential = None

    @staticmethod
    def _authentication_failed(response, body):
        return (response.status_code in {401, 403} or
                (isinstance(body, dict) and body.get("code") == -1 and body.get("message") in {
                    "Unauthorized", "Authorization Failed", "Token has been revoked",
                }))

    async def _request(self, client, endpoint):
        for attempt in range(2):
            if not self._credential:
                secret = dotenv_values(self.root / ".env").get("NAPCAT_WEBUI_TOKEN")
                if not secret:
                    raise QrUnavailable("qr_unauthorized")
                response = await client.post("/api/auth/login", json={
                    "hash": hashlib.sha256((secret + ".napcat").encode()).hexdigest(),
                })
                try:
                    body = response.json()
                except ValueError:
                    raise QrUnavailable("qr_unauthorized") from None
                if (response.status_code != 200 or not isinstance(body, dict) or body.get("code") != 0
                        or not isinstance(body.get("data"), dict)
                        or not isinstance(body["data"].get("Credential"), str)
                        or not body["data"]["Credential"]):
                    raise QrUnavailable("qr_unauthorized")
                self._credential = body["data"]["Credential"]
            response = await client.post(endpoint, json={},
                                         headers={"Authorization": "Bearer " + self._credential},
                                         timeout=15 if endpoint.endswith("RefreshQRcode") else 3)
            try:
                body = response.json()
            except ValueError:
                raise QrUnavailable("qr_unavailable") from None
            if self._authentication_failed(response, body):
                self._credential = None
                if attempt == 0:
                    continue
                raise QrUnavailable("qr_unauthorized")
            if response.status_code != 200 or not isinstance(body, dict) or body.get("code") != 0:
                reason = "qr_refresh_failed" if endpoint.endswith("RefreshQRcode") else "qr_unavailable"
                raise QrUnavailable(reason)
            return body.get("data")
        raise QrUnavailable("qr_unauthorized")

    async def _state(self, client):
        state = await self._request(client, "/api/QQLogin/CheckLoginStatus")
        if not isinstance(state, dict):
            raise QrUnavailable("qr_unavailable")
        if state.get("isLogin") is True:
            try:
                info = await self._request(client, "/api/QQLogin/GetQQLoginInfo")
            except QrUnavailable:
                info = None
            if isinstance(info, dict):
                account = info.get("uin")
                if not isinstance(account, bool) and str(account or "").isdigit() and int(account) > 0:
                    if int(account) != self.settings.bot_qq:
                        raise QrUnavailable("qr_wrong_account")
                    raise QrUnavailable("already_online")
            # An unidentified logged-in account cannot close the expected bot's incident.
            raise QrUnavailable("qr_unavailable")
        if state.get("qrLoginAccepted") is True:
            raise QrUnavailable("qr_unavailable")
        if state.get("loginPhase") == "generating_qrcode":
            raise QrUnavailable("qr_generating")
        if state.get("loginPhase") in BUSY_PHASES:
            raise QrUnavailable("qr_unavailable")
        return state

    async def _capture(self):
        if not self.settings.bot_qq:
            raise QrUnavailable("qr_wrong_account")
        async with httpx.AsyncClient(base_url="http://127.0.0.1:16099", transport=self.transport,
                                     timeout=3, trust_env=False) as client:
            before = await self._state(client)
            previous_url = before.get("qrcodeurl")
            refreshed = await self._request(client, "/api/QQLogin/RefreshQRcode")
            url = refreshed.get("qrcodeurl") if isinstance(refreshed, dict) else None
            if not _valid_url(url):
                raise QrUnavailable("qr_refresh_failed")
            if url == previous_url:
                raise QrUnavailable("qr_stale")
            generated_at = self.clock()
            state = await self._state(client)
            if state.get("qrcodeurl") != url:
                raise QrUnavailable("qr_stale")
            try:
                png = await asyncio.to_thread(_render_png, url)
                result = LoginQR(png=png, generated_at=generated_at)
            except Exception:
                raise QrUnavailable("qr_invalid") from None
            # Do not send a QR whose session changed or completed during encoding.
            after = await self._state(client)
            if after.get("qrcodeurl") != url:
                raise QrUnavailable("qr_stale")
            return result

    async def __call__(self):
        try:
            async with asyncio.timeout(QR_CAPTURE_TIMEOUT_SECONDS):
                return await self._capture()
        except QrUnavailable:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise QrUnavailable("qr_timeout") from None
        except (httpx.HTTPError, OSError, ValueError, TypeError):
            raise QrUnavailable("qr_unavailable") from None
