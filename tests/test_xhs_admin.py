"""Offline admin access, flow isolation, preview gate and responsive browser regressions."""

import asyncio
import base64
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from packages.core import xhs_reader as reader
from packages.core.personal_delivery import install
from packages.core.private_hybrid import private_scope
from services.admin_web.xhs import BASE, PROOFS
from test_admin_management import ORIGIN, PASSWORD, client, login, env as env
from test_admin_workspace import directory

HANDLE = "a" * 32
SECRET = "hidden-synthetic-session"
NOTE = "https://www.xiaohongshu.com/explore/" + "0" * 24 + "?xsec_token=" + SECRET
ANSWER = "<img src=x onerror=alert(1)>模拟短评"
PREVIEW = dict(
    ok=True,
    status="验证成功",
    answer=ANSWER,
    title="测试标题",
    comments=3,
    images=1,
    chars=24,
    truncated=False,
    verified=True,
    cookie=SECRET,
)


@pytest.fixture
def service(env, monkeypatch):
    directory(env)
    install(env.s, env.db)
    buf = BytesIO()
    Image.new("RGB", (200, 200), "navy").save(buf, format="PNG")
    code = base64.b64encode(buf.getvalue()).decode()

    async def rpc(payload):
        if payload["op"] in ("start", "refresh"):
            assert set(payload) == {"op", "flow", "approved"}
            return dict(phase="waiting", qr=code, frame=SECRET)
        if payload["op"] == "poll":
            return dict(phase="verified", credential=HANDLE, token=SECRET)
        return dict(ok=True, cookie=SECRET)

    mock = AsyncMock(side_effect=rpc)
    monkeypatch.setattr(reader, "rpc_admin", mock)
    monkeypatch.setattr(reader, "preview", AsyncMock(return_value=PREVIEW))
    return mock


async def run(c, h, op, **data):
    if "nonce" not in data and op not in ("accept", "close"):
        data["nonce"] = (await c.get(BASE)).json()["nonce"]
    result = await c.post(BASE, json=dict(action=op, **data), headers=h)
    assert SECRET not in result.text and HANDLE not in result.text
    return result


async def test_qr_access_and_replay(env, service):
    async with client(env) as c, client(env) as other:
        assert (await c.get(BASE)).status_code == 401
        h = await login(c)
        b = await login(other)
        nonce = (await c.get(BASE)).json()["nonce"]
        body = dict(action="start", approved=True, nonce=nonce)
        for bad in ({"Origin": ORIGIN}, {**h, "Origin": "https://elsewhere.example"}):
            assert (await c.post(BASE, json=body, headers=bad)).status_code == 403
        for extra in (
            dict(approved=1),
            dict(url=NOTE),
            dict(action="click"),
            dict(action="type"),
            dict(action="screen"),
            dict(cookie=SECRET),
            dict(action=[]),
        ):
            assert (await c.post(BASE, json={**body, **extra}, headers=h)).status_code == 422
        service.assert_not_awaited()
        r = await run(c, h, "start", approved=True, nonce=nonce)
        assert r.headers["cache-control"] == "no-store"
        assert set(r.json()) == {"phase", "flow", "nonce", "qr"}
        flow = r.json()["flow"]
        assert (await run(c, h, "start", approved=True, nonce=nonce)).status_code == 409
        step = dict(flow=flow, nonce=r.json()["nonce"])
        assert (await run(other, b, "poll", **step)).status_code == 409
        assert (await run(other, b, "close", flow=flow)).status_code == 409
        refreshed = await run(c, h, "refresh", approved=True, **step)
        assert refreshed.json()["flow"] == flow
        assert (await run(c, h, "poll", **step)).status_code == 409
        step["nonce"] = refreshed.json()["nonce"]
        assert (await run(c, h, "poll", **step)).json() == {"phase": "verified"}
        assert (await run(c, h, "poll", **step)).status_code == 409
        assert (await run(c, h, "check")).json() == {"ok": True}
        assert HANDLE not in (await c.get(BASE)).text
        assert not reader.grant(env.s, env.db, 101)
        service.side_effect = reader.Expired()
        assert (await run(c, h, "check")).status_code == 409
        assert (await c.get(BASE)).json()["expired"]
        assert (await run(c, h, "revoke", confirmed=True)).is_success
        assert not reader.credential(env.s, env.db)
        assert (await c.get(BASE)).json()["pending"]
        service.side_effect = None
        service.return_value = {"ok": True}
        assert (await run(c, h, "cleanup")).is_success
        assert not (await c.get(BASE)).json()["pending"]


async def test_qr_logout_during_poll_discards_credential(env, service):
    async with client(env) as c:
        h = await login(c)
        r = (await run(c, h, "start", approved=True)).json()
        before = service.side_effect

        async def revoke(payload):
            if payload["op"] == "poll":
                assert (await c.post("/api/logout", headers=h)).is_success
            return await before(payload)

        service.side_effect = revoke
        assert (await run(c, h, "poll", nonce=r["nonce"], flow=r["flow"])).status_code == 401
        await asyncio.sleep(0)
        assert not reader.credential(env.s, env.db)
        assert {"revoke", "close"} <= {x.args[0]["op"] for x in service.await_args_list}


async def test_acl_snapshot_preview_and_switch(env, service):
    reader.bind(env.s, env.db, HANDLE, 0)
    async with client(env) as c, client(env) as other:
        h, b = await login(c), await login(other)
        assert (await run(c, h, "group", group="101", enabled=True)).status_code == 403
        assert (await run(c, h, "accept", proof="b" * 32, confirmed=True)).status_code == 409
        for url in (
            "https://127.0.0.1/",
            "http://xhslink.com/xxxx",
            "https://xhslink.com/../admin",
            NOTE + "\\bad",
        ):
            assert (await run(c, h, "preview", url=url, backend="gpt")).status_code == 422
        reader.preview.assert_not_called()
        for update in (dict(verified=False), dict(ok=False), dict(answer=" ")):
            reader.preview.return_value = {**PREVIEW, **update}
            assert "proof" not in (await run(c, h, "preview", url=NOTE, backend="deepseek")).json()
        reader.preview.return_value = PREVIEW

        async def verify():
            result = (await run(c, h, "preview", url="", backend="gpt")).json()
            assert result["answer"] == ANSWER
            proofs = str(env.db.get_state(PROOFS, private_scope(env.s), {}))
            for value in (SECRET, ANSWER, result["proof"], h["X-CSRF-Token"]):
                assert value not in proofs
            return dict(proof=result["proof"], confirmed=True)

        consent = await verify()
        assert (await run(other, b, "accept", **consent)).status_code == 409
        env.db.set_state("access", "groups", [101])
        assert (await run(c, h, "accept", **consent)).status_code == 409
        assert not reader.status(env.s, env.db)["accepted"]
        env.db.set_state("access", "groups", [101, 102])
        consent = await verify()
        assert (await run(c, h, "accept", **consent)).is_success
        assert (await run(c, h, "accept", **consent)).status_code == 409
        env.db.set_state("access", "groups", [101, 102, 103])
        assert (await c.get(BASE)).json()["groups"] == ["101", "102"]
        assert (await run(c, h, "group", group="101", enabled=False)).is_success
        assert (await run(c, h, "group", group="999", enabled=True)).status_code == 403
        assert (await run(c, h, "group", group="103", enabled=True)).is_success
        assert (await c.get(BASE)).json()["groups"] == ["102", "103"]
        env.db.set_state("personal_delivery", "active", {"bot": 800, "owner": 901})
        assert (await c.get(BASE)).status_code == 403


@pytest.mark.parametrize("width", [375, 1360])
def test_browser(env, service, width):
    pw = pytest.importorskip("playwright.sync_api")
    errors = []
    with TestClient(env.app, base_url=ORIGIN) as local, pw.sync_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium unavailable")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 812})
        page.set_default_timeout(6000)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("dialog", lambda d: d.accept())

        def respond(route):
            req = route.request
            assert req.url.startswith(ORIGIN + "/")
            headers = {k: v for k, v in req.headers.items() if k not in ("host", "content-length")}
            r = local.request(req.method, req.url, headers=headers, content=req.post_data_buffer)
            route.fulfill(status=r.status_code, headers=dict(r.headers), body=r.content)

        page.route("**/*", respond)
        page.goto(ORIGIN + "/#global/connections")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        page.get_by_role("link", name="登录与验证").click()

        def button(name):
            return page.get_by_role("button", name=name, exact=True)

        def fit():
            assert page.evaluate(
                "document.documentElement.scrollWidth<=innerWidth && [...document.querySelectorAll('.xhs-panel')].every(el=>el.scrollWidth<=el.clientWidth+1)"
            )

            contrast = page.locator(".xhs-panel :is(.button,.switch-button)").evaluate_all(
                r"""buttons => {
                    const luminance=color=>{
                        const [r,g,b]=color.match(/\d+/g).map(Number).map(x=>x/255)
                            .map(x=>x<=0.04045 ? x/12.92 : ((x+0.055)/1.055)**2.4);
                        return .2126*r+.7152*g+.0722*b;
                    };
                    return buttons.map(b=>{
                        const css=getComputedStyle(b);
                        const [light,dark]=[css.color,css.backgroundColor].map(luminance).sort((a,b)=>b-a);
                        return (light+.05)/(dark+.05);
                    });
                }"""
            )
            assert min(contrast) >= 4.5

        original = service.side_effect
        challenged = False

        async def simulate(payload):
            nonlocal challenged
            if payload["op"] == "refresh" and not challenged:
                challenged = True
                return {"phase": "challenge"}
            if payload["op"] == "check":
                raise reader.Expired()
            return await original(payload)

        service.side_effect = simulate
        button("扫码登录").click()
        page.get_by_alt_text("小红书登录二维码").wait_for()
        fit()
        button("刷新二维码").click()
        page.get_by_text("群里可补发原帖截图", exact=False).wait_for()
        pw.expect(page.get_by_alt_text("小红书登录二维码")).to_have_count(0)
        fit()
        button("刷新二维码").click()
        button("完成").click()
        button("验证原群分享").click()
        pw.expect(page.locator(".xhs-answer")).to_have_text(ANSWER)
        assert "data:image/png" not in page.locator("dialog").inner_html()
        fit()
        button("确认并为当前授权群启用登录态").click()
        page.get_by_text("已开启 2 / 2", exact=False).wait_for()
        fit()
        reader.record(env.s, env.db, 101, "timeout", 0.4)
        page.get_by_role("link", name="本群设置与统计").first.click()
        toggle = page.get_by_role("switch", name="本群允许使用小红书登录态")
        pw.expect(toggle).to_have_attribute("aria-checked", "true")
        toggle.click()
        pw.expect(toggle).to_have_attribute("aria-checked", "false")
        page.get_by_text("关闭后仍可读取无需登录的公开资料", exact=False).wait_for()
        page.get_by_text("本群读取统计", exact=False).click()
        page.get_by_text("超时 1", exact=True).wait_for()
        fit()
        page.get_by_role("link", name="管理小红书连接").click()
        button("检查登录").click()
        page.get_by_role("heading", name="登录已过期", exact=True).wait_for()
        pw.expect(button("重新扫码")).to_be_enabled()
        pw.expect(button("验证原群分享")).to_be_disabled()
        fit()
        button("撤销授权").click()
        button("扫码登录").wait_for()
        assert not errors
        assert HANDLE not in page.content() and SECRET not in page.content()
        browser.close()


async def test_untrusted_errors_and_partial_qr_states(env, service):
    async with client(env) as c:
        h = await login(c)
        service.side_effect = ValueError(SECRET)
        assert (await run(c, h, "start", approved=True)).status_code == 409
        service.side_effect = None
        service.return_value = dict(phase="waiting", qr="data:text/html;base64," + SECRET)
        assert (await run(c, h, "start", approved=True)).status_code == 409
        service.return_value = dict(phase="confirm", qr=SECRET, token=SECRET)
        result = (await run(c, h, "start", approved=True)).json()
        assert set(result) == {"phase", "flow", "nonce"}
        service.return_value = dict(phase="challenge", token=SECRET, frame=SECRET)
        outcome = (await run(c, h, "poll", flow=result["flow"], nonce=result["nonce"])).json()
        assert outcome["phase"] == "challenge" and set(outcome) == set(result)
        assert (await run(c, h, "close", flow=result["flow"])).is_success
        assert (await run(c, h, "close", flow=result["flow"])).status_code == 409


async def test_preview_checks_session_again_after_answer(env, service):
    reader.bind(env.s, env.db, HANDLE, 0)
    async with client(env) as c:
        h = await login(c)

        async def expire(*args):
            env.app.state.sessions.clock = lambda: 10**12
            return PREVIEW

        reader.preview.side_effect = expire
        response = await run(c, h, "preview", url="", backend="gpt")
        assert response.status_code == 401 and ANSWER not in response.text
        assert not env.db.get_state(PROOFS, private_scope(env.s), {})


@pytest.mark.parametrize("disconnect", [False, True])
async def test_pending_preview_withdraws_ticket(env, monkeypatch, disconnect):
    from fastapi import Request
    from packages.core import post_preview

    install(env.s, env.db)
    reader.bind(env.s, env.db, HANDLE, 0)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def wait_for_bot(*args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def is_disconnected(request):
        return disconnect and started.is_set()

    monkeypatch.setattr(reader, "_rpc", wait_for_bot)
    monkeypatch.setattr(Request, "is_disconnected", is_disconnected)
    async with client(env) as c, asyncio.timeout(4):
        h = await login(c)
        task = asyncio.create_task(run(c, h, "preview", url="", backend="gpt"))
        await started.wait()
        assert env.db.get_state(post_preview.TICKET, private_scope(env.s), {})
        if not disconnect:
            assert (await c.post("/api/logout", headers=h)).is_success
        response = await task
        assert response.status_code == (409 if disconnect else 401)
        assert cancelled.is_set()
        assert not env.db.get_state(post_preview.TICKET, private_scope(env.s), {})
        assert not env.db.get_state(PROOFS, private_scope(env.s), {})
