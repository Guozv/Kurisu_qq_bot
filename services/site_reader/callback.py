"""Return from WeCom/CAS to HUB without refreshing or replaying a user's login."""

from __future__ import annotations

import time
from urllib.parse import urlsplit

from . import qr
from .hub import APP, HOME, SSO, Rejected

PENDING = {"phase": "confirm"}
ERROR_PAGES = {"about:blank", "chrome-error://chromewebdata/", "chrome-error://chromewebdata"}


class ReturnToHub:
    def __init__(self):
        self.waiting_since = None
        self.recovered = False
        self.failed = ""
        self.stage = "waiting"

    def observe(self, page):
        # Record only a category. Never retain a request, ticket, account or URL.
        def failed(request):
            if request.resource_type != "document" or request.frame != page.main_frame:
                return
            u = urlsplit(request.url)
            if u.netloc in APP and u.scheme in {"https", "http"}:
                self.failed = "hub" if u.scheme == "https" else "insecure"
            elif u.netloc in SSO and u.scheme == "https":
                self.failed = "cas"
            else:
                self.failed = "outside"

        page.on("requestfailed", failed)

    async def poll(self, page):
        url = getattr(page, "url", "")
        now = time.monotonic()
        try:
            result = await qr.status(page)
        except Exception as exc:
            if page.is_closed():
                raise Rejected("closed") from None
            if page.url != url:
                # The previous document detached between reading the URL and the DOM.
                self.stage = "navigating"
                return PENDING
            u = urlsplit(url)
            if url not in ERROR_PAGES and not (u.scheme == "http" and u.netloc in APP):
                if isinstance(exc, Rejected) and exc.args == ("blocked",):
                    self.stage = "outside"
                    raise Rejected("destination") from None
                raise
            if self.failed == "outside":
                self.stage = "outside"
                raise Rejected("destination") from None
            self.stage = self.failed or "interrupted"
            return await self.resume(page, now)

        phase = result["phase"]
        if phase == "verified":
            # Do not capture a transient callback URL as the permanent portal.
            try:
                qr.eligible_url(page.url)
            except Rejected:
                self.stage = "callback"
                return await self.resume(page, now, delay=12)
        if phase == "confirm":
            u = urlsplit(page.url)
            if u.netloc in APP:
                self.stage = "callback"
                return await self.resume(page, now, delay=12)
        if phase == "waiting" and self.recovered:
            # A clean visit that returned to CAS is a NEW sign-in. Never swap
            # in another QR while the user still expects the first to finish.
            raise Rejected("return")
        self.stage = phase
        self.waiting_since = None
        return result

    async def resume(self, page, now, delay=2):
        if self.waiting_since is None:
            self.waiting_since = now
        if now - self.waiting_since < delay:
            return PENDING
        if self.recovered:
            raise Rejected("return")
        self.recovered = True
        self.waiting_since = None
        # The original HTTPS context still holds any completed school sign-in.
        # Never reload a failed POST, repeat a ticket, trust a Location, or use HTTP.
        try:
            response = await page.goto(HOME, wait_until="domcontentloaded", timeout=9000)
            if not response or not response.ok:
                raise Rejected("return")
            u = qr.address(page.url)
            if u.netloc in APP and u.path == "/login":
                response = await page.goto(qr.EXPECTED_SERVICE, wait_until="domcontentloaded", timeout=9000)
                if not response or not response.ok:
                    raise Rejected("return")
                qr.address(page.url)
        except Exception:
            raise Rejected("return") from None
        return PENDING
