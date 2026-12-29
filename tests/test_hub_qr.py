"""Nothing in this fixture reaches the school's network or a real account."""

import base64
from contextlib import asynccontextmanager
from io import BytesIO
import json
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from PIL import Image
from playwright.async_api import async_playwright
import pytest

from packages.core import patrol, site_reader as site
from packages.core.personal_delivery import put
from services.site_reader import __main__ as runtime, hub, qr
from test_admin_management import client, env as env, login
from test_agent_engine import agent as agent
from test_site_reader import ACCOUNT, ENDPOINT, SCOPE, TARGET, grant

QR_URL = "https://pass.hust.edu.cn/cas/login?service=https%3A%2F%2Fhubs.hust.edu.cn%2Fcas%2Flogin"
TARGETS = list(site.TARGETS)
START = dict(action="start", scope=SCOPE, session="admin", flow="c" * 32, targets=TARGETS, approved=True)


def fixture_image():
    b = BytesIO()
    Image.new("RGB", (192, 192), "navy").save(b, format="PNG")
    return base64.b64encode(b.getvalue()).decode()


def fixture_table(target):
    key, rest = hub.LABELS[target]
    col = next(iter(sorted(hub.FIELD[target]))) if target in hub.FIELD else rest[0]
    return f"<table><tr><th>{key[0]}</th><th>{col}</th></tr><tr><td>测试课程</td><td>93</td></tr></table>"


async def test_official_qr_only_five_reads_and_safe_renewal(tmp_path, monkeypatch):
    student = "U23456781"
    term = "2026年秋"
    encoded = fixture_image()

    @asynccontextmanager
    async def fake_browser(pw, *, saved=None):
        bot = await pw.chromium.launch(headless=True)
        try:
            ctx = await bot.new_context()
            seen = set()
            page = await ctx.new_page()
            await ctx.add_cookies([dict(name="SID", value="test", url=hub.HOME)])

            async def mock(route):
                url = route.request.url
                seen.add(url)
                if url == hub.HOME + "login":
                    body = f"""<button onclick="location.href='{QR_URL}'">登录</button>"""
                elif url == QR_URL:
                    body = (
                        '<p>HUB系统 企业微信</p><div id="qrcode"><img src="data:image/png;base64,'
                        + encoded
                        + '"></div>'
                    )
                elif url == hub.HOME + "home":
                    body = f"<header>学号：{student}</header>" + "".join(
                        f'<a href="/list/{t}">{qr.LINKS[t][0]}</a>' for t in TARGETS
                    )
                else:
                    assert url.startswith(hub.HOME + "list/")
                    body = f"<select><option>{term}</option></select>" + fixture_table(
                        urlsplit(url).path.split("/")[-1]
                    )
                await route.fulfill(body='<meta charset="utf-8">' + body, content_type="text/html")

            await ctx.route("**/*", mock)
            yield ctx, page, seen, set()
        finally:
            await bot.close()

    monkeypatch.setattr(runtime, "browser", fake_browser)

    async def replay(pw, record):
        assert record["allowed"] and record["url"] in record["allowed"]
        assert all(urlsplit(u).hostname in hub.APP for u in record["allowed"])
        target = record["target"]
        key, rest = hub.LABELS[target]
        col = next(iter(sorted(hub.FIELD[target]))) if target in hub.FIELD else rest[0]
        return hub.table_data(target, [[[key[0], col], ["测试课程", "93"]]], bytes.fromhex(record["salt"]))

    monkeypatch.setattr(runtime, "replay", replay)
    vault = runtime.Vault(tmp_path, Fernet.generate_key())
    async with async_playwright() as pw:
        srv = runtime.Service(pw, vault, "test")

        async def begin():
            assert await srv.handle(START, True) == dict(phase="waiting", qr=encoded)
            await srv.page.goto(hub.HOME + "home")
            assert await srv.handle(dict(START, action="poll"), True) == dict(phase="verified")

        async def check(target, aid, candidates=()):
            return await srv.handle(
                dict(START, action="verify", account=aid, target=target, candidates=candidates), True
            )

        async def stop():
            await srv.handle(dict(START, action="close"), True)

        try:
            await begin()
            for i, target in enumerate(TARGETS):
                grant_id = f"{i:032x}"
                result = await check(target, grant_id)
                assert result == {"count": 1, "renew": ""}
                assert student not in str(vault.get(SCOPE, grant_id))
            await stop()
            previous = f"{3:032x}"
            await begin()
            assert (await check("grade", ACCOUNT, [previous]))["renew"] == previous
            assert vault.get(SCOPE, previous)["salt"] == vault.get(SCOPE, ACCOUNT)["salt"]
            await stop()
            for i, change in enumerate(
                [("U23456782", "2026年秋"), ("U23456781", "2027年春"), ("", "2026年秋")]
            ):
                student, term = change
                await begin()
                result = await check("grade", f"{i + 6:032x}", [previous])
                assert not result["renew"]
                await stop()
        finally:
            await srv.close()


async def test_foreign_cas_application_never_exposes_qr():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        page = await browser.new_page()
        img = fixture_image()
        await page.route(
            "**/*",
            lambda route: route.fulfill(
                body=f'<meta charset=utf-8>HUB 企业微信<div id=qrcode><img src="data:image/png;base64,{img}"></div>',
                content_type="text/html",
            ),
        )
        await page.goto(QR_URL.replace("hubs.", "other."))
        assert await qr.status(page) == {"phase": "challenge"}
        await page.goto(QR_URL)
        await page.evaluate("document.body.append('二维码已失效')")
        assert await qr.status(page) == {"phase": "expired"}
        await browser.close()


async def test_binding_refresh_and_cleanup_on_timeout(tmp_path, monkeypatch):
    service = runtime.Service(None, runtime.Vault(tmp_path, Fernet.generate_key()), "test")
    seen = []

    @asynccontextmanager
    async def fake_browser(pw):
        try:
            page = AsyncMock()
            page.is_closed = lambda: False
            yield None, page, set(), set()
        finally:
            seen.append("closed")

    monkeypatch.setattr(runtime, "browser", fake_browser)
    monkeypatch.setattr(qr, "open_page", AsyncMock())
    monkeypatch.setattr(qr, "status", AsyncMock(return_value={"phase": "waiting", "qr": fixture_image()}))
    await service.handle(START, True)
    wrong = dict(START, action="poll", flow="e" * 32)
    with pytest.raises(hub.Rejected, match="closed"):
        await service.handle(wrong, True)
    await service.handle(dict(START, action="refresh", next_flow=wrong["flow"]), True)
    with pytest.raises(hub.Rejected, match="closed"):
        await service.handle(dict(START, action="poll"), True)
    assert (await service.handle(wrong, True))["phase"] == "waiting"
    service.until = 0
    with pytest.raises(hub.Rejected, match="closed"):
        await service.handle(wrong, True)
    assert seen == ["closed", "closed"] and not list(tmp_path.iterdir())


def park(agent, reason):
    args = dict(title="教学巡查", mode="watch", sources=[TARGET], schedule={"minutes": 30})
    identifier = patrol.save(agent.store, args, "test_job_" + reason).split("#")[1][:10]
    agent.store.control(identifier, "approve", 1)
    with agent.db.transaction() as c:
        c.execute(
            "UPDATE agent_jobs SET state='paused', reason=?, baseline=? WHERE id=?",
            (reason, json.dumps({"records": {"0": {"previous": "old"}}}), identifier),
        )
    return dict(agent.store.get(identifier))


@pytest.mark.parametrize("match", [True, False])
async def test_renew_identity_guard_preserves_checkpoint_and_no_manual_resume(
    agent, env, tmp_path, monkeypatch, match
):
    grant(agent, tmp_path)
    automatic = park(agent, "hub_expired")
    manual = park(agent, "")
    with agent.db.transaction() as c:
        put(
            c,
            site.NS,
            SCOPE,
            {ACCOUNT: dict(account=ACCOUNT, targets=["grade"], status="expired", last_read=0)},
        )
    calls = []

    async def rpc(sock, d):
        calls.append(d)
        if d["action"] == "revoke":
            return {}
        assert d["candidates"] == [ACCOUNT]
        return dict(count=1, renew=ACCOUNT if match else "", private="test-secret")

    monkeypatch.setattr(site, "rpc", rpc)
    async with client(env) as c:
        body = dict(action="verify", flow="c" * 32, prior=ACCOUNT, target="grade")
        res = await c.post(ENDPOINT, json=body, headers=await login(c))
        assert res.status_code == 200
        assert res.json() == dict(count=1, renewed=match, resumed=int(match), needs_review=not match)
        assert calls[0]["account"] != ACCOUNT and site.valid(agent.settings, agent.db, TARGET) == match
        now = agent.store.get(automatic["id"])
        assert now["state"] == ("queued" if match else "paused")
        assert all(now[k] == automatic[k] for k in ("version", "spec", "baseline", "run"))
        assert agent.store.get(manual["id"])["state"] == "paused"
        if match:
            assert calls[-1]["action"] == "revoke" and calls[-1]["account"] == ACCOUNT
            assert calls[0]["account"] not in (await c.get(ENDPOINT)).text


async def test_stale_inflight_read_does_not_expire_a_renewed_grant(agent, tmp_path, monkeypatch):
    grant(agent, tmp_path)

    async def expire(sock, d):
        with agent.db.transaction() as c:
            put(
                c,
                site.NS,
                SCOPE,
                {
                    ACCOUNT: dict(
                        account=ACCOUNT, credential="e" * 32, targets=["grade"], status="active", last_read=0
                    )
                },
            )
        raise site.SiteExpired

    monkeypatch.setattr(site, "rpc", expire)
    with pytest.raises(site.SiteExpired):
        await site.collect(agent.settings, agent.db, TARGET, allowed=lambda: True)
    assert site.valid(agent.settings, agent.db, TARGET)


async def test_actual_login_expiry_pauses_only_the_affected_patrol(agent, tmp_path, monkeypatch):
    grant(agent, tmp_path)
    args = dict(title="教学巡查", mode="watch", sources=[TARGET], schedule={"minutes": 30})
    key = patrol.save(agent.store, args, "real-pause-test").split("#")[1][:10]
    agent.store.control(key, "approve", 1)
    mock = AsyncMock(side_effect=site.SiteExpired("expired"))
    monkeypatch.setattr(site, "rpc", mock)
    await agent.run(agent.store.claim())
    row = agent.store.get(key)
    assert row["state"] == "paused" and row["reason"] == "hub_expired"
    assert not site.valid(agent.settings, agent.db, TARGET)
    assert not agent.router.chat.gpt_llm.complete_message.called


async def test_verify_loses_authorization_midflight(agent, env, monkeypatch):
    requests = []

    async def rpc(sock, d):
        requests.append(d["action"])
        if d["action"] == "verify":
            agent.db.set_state("features", "personal_agent", False)
            return {"count": 1, "renew": ""}
        return {}

    monkeypatch.setattr(site, "rpc", rpc)
    async with client(env) as c:
        resp = await c.post(
            ENDPOINT,
            json=dict(action="verify", flow="e" * 32, target="exam", prior=None),
            headers=await login(c),
        )
        assert resp.status_code == 403 and not site.accounts(agent.settings, agent.db)
        assert requests == ["verify", "revoke"]


async def test_unapproved_target_unreachable_by_control(tmp_path, monkeypatch):
    service = runtime.Service(None, runtime.Vault(tmp_path, Fernet.generate_key()), "test")
    for body in (dict(START, approved=False), dict(START, targets=["grade"]), dict(START, flow="invalid")):
        with pytest.raises(hub.Rejected, match="blocked"):
            await service.handle(body, True)
    assert not service.login and not list(tmp_path.iterdir())


async def test_hidden_menu_and_exact_eligible_destination():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        ctx = await browser.new_context()
        page = await ctx.new_page()
        links = (
            '<ul><li class="el-submenu"><span class="el-submenu__title" onclick="this.nextElementSibling.hidden=false">查询</span>'
            '<div hidden><a href="/grade/list">成绩查询</a></div></li></ul>'
        )

        async def mock(route):
            await route.fulfill(content_type="text/html", body="<meta charset=UTF-8>" + links)

        await page.route("**/*", mock)
        await page.context.route("**/*", mock)
        await page.goto(hub.HOME + "home")
        chosen = await qr.destination(page.context, page, "grade")
        assert chosen.url == hub.HOME + "grade/list"
        for dest in ("//outside.example.org/score/list", "/grade/delete", "/grade/list?token=secret"):
            await page.locator("a").evaluate("(n,s)=>n.href=s", dest)
            with pytest.raises(hub.Rejected):
                await qr.destination(page.context, page, "grade")
        await browser.close()


async def test_unauthorized_after_slow_body_does_not_create_hub_flow(agent, env, monkeypatch):
    import asyncio
    from services.admin_web import site_reader as api

    ready = asyncio.Event()
    resume = asyncio.Event()
    original = api.read_body

    async def hold(*args):
        ready.set()
        await resume.wait()
        return await original(*args)

    monkeypatch.setattr(api, "read_body", hold)
    rpc = AsyncMock(return_value=dict(phase="waiting", qr=fixture_image()))
    monkeypatch.setattr(site, "rpc", rpc)
    async with client(env) as c:
        headers = await login(c)
        task = asyncio.create_task(
            c.post(ENDPOINT, json=dict(action="start", approved=True, targets=TARGETS), headers=headers)
        )
        await ready.wait()
        assert (await c.post("/api/logout", headers=headers)).status_code == 200
        resume.set()
        assert (await task).status_code == 401
        rpc.assert_not_awaited()


async def test_only_own_session_drop_closes_hub_flow(agent, env, monkeypatch):
    import asyncio
    from hashlib import sha256

    closed = asyncio.Event()
    requests = []

    async def rpc(sock, d):
        requests.append(d)
        if d["action"] == "close":
            closed.set()
            return {}
        return dict(phase="waiting", qr=fixture_image())

    monkeypatch.setattr(site, "rpc", rpc)
    async with client(env) as a, client(env) as b:
        h1 = await login(a)
        h2 = await login(b)
        first = await a.post(ENDPOINT, json=dict(action="start", approved=True, targets=TARGETS), headers=h1)
        assert first.status_code == 200
        assert (await b.post("/api/logout", headers=h2)).status_code == 200
        assert len(requests) == 1
        assert (await a.post("/api/logout", headers=h1)).status_code == 200
        await asyncio.wait_for(closed.wait(), 2)
        assert len(requests) == 2 and requests[-1]["flow"] == first.json()["flow"]
        assert requests[-1]["session"] == sha256(h1["X-CSRF-Token"].encode()).hexdigest()


async def test_admin_restart_replaces_orphan_qr_but_not_another_session(tmp_path, monkeypatch):
    service = runtime.Service(None, runtime.Vault(tmp_path, Fernet.generate_key()), "test")

    @asynccontextmanager
    async def fake_browser(pw):
        yield None, None, set(), set()

    monkeypatch.setattr(runtime, "browser", fake_browser)
    monkeypatch.setattr(qr, "open_page", AsyncMock())
    monkeypatch.setattr(qr, "status", AsyncMock(return_value={"phase": "waiting", "qr": fixture_image()}))
    d = dict(START, instance="a" * 32)
    await service.handle(d, True)
    with pytest.raises(hub.Rejected, match="busy"):
        await service.handle(dict(d, session="other"), True)
    await service.handle(dict(d, session="other", instance="b" * 32), True)
    with pytest.raises(hub.Rejected, match="closed"):
        await service.handle(dict(d, action="close"), True)
    await service.close()


@pytest.mark.parametrize("mode", ["initial_timeout", "both_time_out", "blocked", "after_open"])
async def test_one_safe_retry_only_before_any_qr_is_visible(tmp_path, monkeypatch, mode):
    service = runtime.Service(None, runtime.Vault(tmp_path, Fernet.generate_key()), "test")

    @asynccontextmanager
    async def fake_browser(pw):
        from types import SimpleNamespace
        yield None, SimpleNamespace(is_closed=lambda: False), set(), set()

    monkeypatch.setattr(runtime, "browser", fake_browser)
    failures = {
        "initial_timeout": [runtime.BrowserTimeout("fixture"), None],
        "both_time_out": [TimeoutError(), TimeoutError()],
        "blocked": [hub.Rejected("blocked")],
        "after_open": [None],
    }
    opening = AsyncMock(side_effect=failures[mode])
    monkeypatch.setattr(qr, "open_page", opening)
    read = AsyncMock(return_value={"phase": "waiting", "qr": fixture_image()})
    if mode == "after_open":
        read.side_effect = TimeoutError()
    monkeypatch.setattr(qr, "status", read)
    if mode == "initial_timeout":
        assert (await service.handle(START, True))["phase"] == "waiting"
        assert opening.await_count == 2
        assert (await service.handle(dict(START, action="poll"), True))["phase"] == "waiting"
        assert opening.await_count == 2
        await service.close()
    else:
        with pytest.raises((hub.Rejected, TimeoutError)):
            await service.handle(START, True)
        assert opening.await_count == (2 if mode == "both_time_out" else 1)
        assert service.login is None
