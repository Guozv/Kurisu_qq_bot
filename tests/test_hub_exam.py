"""Exam-specific consent and mobile CAS. Never contacts a school or a real student."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptography.fernet import Fernet
import pytest

from packages.core import site_reader
from services.site_reader import __main__ as runtime, academic, hub, qr
from test_hub_qr import START, fixture_image
from test_admin_management import env as env, client, login
from test_agent_engine import agent as agent
from test_site_reader import ENDPOINT


def test_mobile_cas_cannot_be_used_by_saved_reader():
    def allowed(url, manual=True, method="GET"):
        return hub.admitted(SimpleNamespace(method=method, url=url, resource_type="document"), manual)

    assert allowed(academic.EXAM_LOGIN)
    assert not allowed(academic.EXAM_LOGIN, False)
    assert not allowed(academic.EXAM_LOGIN, True, "POST")
    assert not allowed(academic.EXAM_LOGIN + "?service=external")
    assert not allowed(academic.EXAM_LOGIN + "/other")
    assert allowed(academic.EXAM_PAGE, False)


@pytest.mark.parametrize(
    "landing",
    [
        "http://mhub.hust.edu.cn/",
        "https://mhub.hust.edu.cn/",
        "chrome-error://chromewebdata/",
        "https://pass.hust.edu.cn/cas/login",
        "https://example.org/",
    ],
)
async def test_only_two_fixed_https_navigations(landing):
    seen = []
    page = SimpleNamespace(url="about:blank")

    async def goto(url, **kwargs):
        seen.append(url)
        page.url = landing if len(seen) == 1 else url
        if page.url.startswith("chrome-error"):
            raise TimeoutError
        return SimpleNamespace(ok=page.url.startswith("https:"))

    page.goto = goto
    if "example.org" in landing or "pass.hust" in landing:
        with pytest.raises(hub.Rejected):
            await qr.open_exam(page)
        assert seen == [academic.EXAM_LOGIN]
    else:
        assert await qr.open_exam(page) is page
        assert seen == [academic.EXAM_LOGIN, academic.EXAM_PAGE]


async def test_exam_only_grant_not_widened_by_refresh_or_verify(tmp_path, monkeypatch):
    srv = runtime.Service(None, runtime.Vault(tmp_path, Fernet.generate_key()), "test")

    @asynccontextmanager
    async def fake_browser(pw):
        yield None, SimpleNamespace(is_closed=lambda: False), set(), set()

    monkeypatch.setattr(runtime, "browser", fake_browser)
    monkeypatch.setattr(qr, "open_page", AsyncMock())
    monkeypatch.setattr(qr, "status", AsyncMock(return_value={"phase": "waiting", "qr": fixture_image()}))
    body = dict(START, targets=["exam"])
    await srv.handle(body, True)
    try:
        srv.portal = hub.HOME
        with pytest.raises(hub.Rejected):
            await srv.handle(dict(START, action="refresh", next_flow="e" * 32), True)
        for target in ("credit", "timetable", "grade", "notice"):
            with pytest.raises(hub.Rejected):
                await srv.handle(dict(body, action="verify", target=target, account="e" * 32), True)
        assert not list(tmp_path.iterdir())
    finally:
        await srv.close()


async def test_admin_approval_bound_to_exam_only(agent, env, monkeypatch):
    rpc = AsyncMock(return_value={"phase": "waiting", "qr": fixture_image()})
    monkeypatch.setattr(site_reader, "rpc", rpc)
    async with client(env) as c:
        headers = await login(c)
        body = dict(action="start", targets=["exam"], approved=True)
        ok = await c.post(ENDPOINT, json=body, headers=headers)
        assert ok.status_code == 200 and rpc.await_args.args[1]["targets"] == ["exam"]
        for attempt in (dict(body, approved=False), dict(body, targets=["exam", "grade"])):
            assert (await c.post(ENDPOINT, json=attempt, headers=headers)).status_code == 422
