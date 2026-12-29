"""Use a real Chromium navigation failure. Nothing leaves the fixture routes."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from playwright.async_api import async_playwright, Error

from services.site_reader import callback, hub, qr
from services.site_reader.__main__ import Service


async def test_recover_interrupted_callback_once_after_confirmation():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            requests = []

            async def mock(route):
                req = route.request
                requests.append((req.method, req.url))
                if req.url == hub.HOME:
                    return await route.fulfill(content_type="text/html", body="<a>HUB</a>")
                await route.abort("connectionclosed")

            await page.route("**/*", mock)
            step = callback.ReturnToHub()
            step.observe(page)
            with pytest.raises(Error):
                await page.goto(qr.EXPECTED_SERVICE + "?ticket=synthetic")
            await page.wait_for_timeout(100)
            assert step.failed == "hub"
            assert await step.poll(page) == {"phase": "confirm"}
            step.waiting_since -= 15
            assert await step.poll(page) == {"phase": "confirm"}
            assert await step.poll(page) == {"phase": "verified"}
            assert requests == [("GET", qr.EXPECTED_SERVICE + "?ticket=synthetic"), ("GET", hub.HOME)]
        finally:
            await browser.close()


async def test_cas_transient_never_becomes_portal():
    step = callback.ReturnToHub()
    p = SimpleNamespace(url=hub.HOME + "home?ticket=synthetic", goto=AsyncMock())
    assert await step.poll(p) == {"phase": "confirm"}
    p.url = hub.HOME + "main"
    assert await step.poll(p) == {"phase": "verified"}
    p.goto.assert_not_called()


@pytest.mark.parametrize("reason", ["outside", "cas", "insecure", "hub"])
async def test_no_arbitrary_redirect_or_second_recovery(reason):
    step = callback.ReturnToHub()
    step.failed = reason
    p = SimpleNamespace(
        url="chrome-error://chromewebdata/", is_closed=lambda: False, goto=AsyncMock(side_effect=TimeoutError)
    )
    if reason == "outside":
        with pytest.raises(hub.Rejected, match="destination"):
            await step.poll(p)
        p.goto.assert_not_called()
        return
    assert await step.poll(p) == {"phase": "confirm"}
    for _ in range(2):
        step.waiting_since = -100
        with pytest.raises(hub.Rejected, match="return"):
            await step.poll(p)
    p.goto.assert_awaited_once_with(hub.HOME, wait_until="domcontentloaded", timeout=9000)


async def test_diagnostics_no_user_data_or_browser_access():
    srv = Service(None, None, "test")
    assert await srv.handle({"action": "diagnosis"}, True) == {
        "stage": "waiting",
        "failure": "",
        "recovery": False,
        "open": False,
    }
    with pytest.raises(hub.Rejected):
        await srv.handle({"action": "diagnosis", "scope": "owner"}, False)
    p = SimpleNamespace(url="https://example.org/path?ticket=synthetic", is_closed=lambda: False)
    with pytest.raises(hub.Rejected, match="destination"):
        await srv.callback.poll(p)
    assert (await srv.handle({"action": "diagnosis"}, True))["stage"] == "outside"
