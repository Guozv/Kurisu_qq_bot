"""Offline HUB session, document scope and privacy regression checks."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cryptography.fernet import Fernet
import httpx
from playwright.async_api import async_playwright
import pytest

from packages.core import site_reader as site
from packages.core.personal_delivery import put
from packages.core.private_hybrid import private_scope
from services.site_reader import hub
from services.site_reader.__main__ import Service, Vault
from test_agent_engine import agent as agent
from test_admin_management import client, env as env, login

ACCOUNT = "b" * 32
TARGET = {"account": ACCOUNT, "target": "grade", "kind": "site"}
ENDPOINT = "/api/workspace/agent/sites"
SCOPE = "800:private:900"
URL = hub.HOME + "study/grade/list"
SALT = b"synthetic salt"
TABLE = [["课程名称", "学期", "学号", "成绩"], ["微积分", "秋", "U1234567", "93"]]
COOKIE = "synthetic-session-secret"


def grant(agent, tmp_path):
    agent.settings.chatgpt_search_dir = tmp_path
    (tmp_path / ".site-reader-client").write_text("test-only")
    assert private_scope(agent.settings) == SCOPE
    with agent.db.transaction() as c:
        put(
            c,
            site.NS,
            SCOPE,
            {ACCOUNT: dict(account=ACCOUNT, targets=["grade"], status="active", last_read=0)},
        )


def test_encryption_binding_and_deletion(tmp_path):
    v = Vault(tmp_path, Fernet.generate_key())
    v.save(dict(scope=SCOPE, account=ACCOUNT, cookie=COOKIE))
    assert COOKIE.encode() not in (tmp_path / ACCOUNT).read_bytes()
    with pytest.raises(hub.Rejected):
        v.get(SCOPE + "1", ACCOUNT)
    with pytest.raises(hub.Rejected):
        v.get(SCOPE, "../escape")
    assert v.get(SCOPE, ACCOUNT)["cookie"] == COOKIE
    v.revoke(SCOPE, ACCOUNT)
    assert not (tmp_path / ACCOUNT).exists()


def test_score_change_without_raw_grade_or_identity():
    output = hub.table_data("grade", [TABLE], SALT)
    assert output[0]["title"] == "微积分"
    assert "成绩 93" not in str(output) and "U1234567" not in str(output)
    changed = hub.table_data("grade", [[TABLE[0], ["微积分", "秋", "U1234567", "88"]]], SALT)
    assert output[0]["key"] == changed[0]["key"] and output[0]["text"] != changed[0]["text"]
    assert output != hub.table_data("grade", [TABLE], b"different grant")
    assert hub.table_data("grade", [TABLE], SALT, True) == ["微积分 · 学期 秋 · 成绩 93"]
    for target in ("timetable", "notice", "exam", "credit"):
        with pytest.raises(hub.Rejected):
            hub.table_data(target, [TABLE], SALT)


@pytest.mark.parametrize(
    "kind,key,detail",
    [
        ("notice", "标题", "发布部门"),
        ("exam", "课程名称", "考试时间"),
        ("timetable", "课程名称", "上课时间"),
        ("credit", "课程类别", "已修学分"),
    ],
)
def test_selected_fields_only(kind, key, detail):
    rows = hub.table_data(kind, [[[key, detail, "学号"], ["通知", "23", "U1234567"]]], SALT)
    assert len(rows) == 1 and "U1234567" not in str(rows)
    with pytest.raises(hub.Rejected):
        hub.table_data(kind, [[[key, detail], ["通知"]]], SALT)
    with pytest.raises(hub.Rejected):
        hub.table_data(kind, [[[key, detail], ["U1234567", "23"]]], SALT)


@pytest.mark.parametrize(
    "url,method,manual,expected",
    [
        (URL, "GET", False, True),
        (URL, "POST", False, False),
        (URL, "POST", True, False),
        (hub.HOME + "student/update", "GET", False, False),
        ("https://pass.hust.edu.cn/cas/login", "POST", True, True),
        ("https://pass.hust.edu.cn/cas/login", "POST", False, False),
        ("https://pass.hust.edu.cn/cas/login", "GET", False, False),
        ("https://pass.hust.edu.cn/cas/password/reset", "POST", True, False),
        (URL + "?action=delete", "GET", False, False),
        (URL + "?token=synthetic", "GET", False, False),
    ],
)
def test_read_guard(url, method, manual, expected):
    r = SimpleNamespace(method=method, url=url, resource_type="document")
    assert bool(hub.admitted(r, manual)) is expected


@pytest.mark.parametrize(
    "url",
    [
        "https://hubs.hust.edu.cn.evil.example/",
        "http://hubs.hust.edu.cn/",
        "https://127.0.0.1/",
        "https://hubs.hust.edu.cn@evil.example/",
    ],
)
def test_no_other_hosts(url):
    with pytest.raises(hub.Rejected):
        hub.address(url)


async def test_control_permissions(agent, env, monkeypatch):
    async with client(env) as c:
        assert (await c.get(ENDPOINT)).status_code == 401
        headers = await login(c)
        action = dict(action="start", targets=list(site.TARGETS), approved=True)
        assert (await c.post(ENDPOINT, json=action)).status_code == 403
        rpc = AsyncMock(
            return_value={"phase": "waiting", "qr": "iVBORw0KGgoAAA", "frame": "jpeg", "token": "secret"}
        )
        monkeypatch.setattr(site, "rpc", rpc)
        for body in (
            {**action, "approved": False},
            {**action, "targets": ["grade"]},
            {"action": "screen"},
            {"action": "click", "x": 1, "y": 0},
            {"action": "type", "text": "synthetic"},
            {"action": "key", "key": "Enter"},
            {"action": "wheel", "delta": 450},
            {"action": "save", "target": "grade", "approved": True},
            {**action, "url": "http://example.com"},
        ):
            assert (await c.post(ENDPOINT, json=body, headers=headers)).status_code == 422
        assert not rpc.called
        response = (await c.post(ENDPOINT, json=action, headers=headers)).json()
        assert set(response) == {"qr", "phase", "flow"}
        assert response["phase"] == "waiting" and response["qr"] == "iVBORw0KGgoAAA"
        assert site.KEY.fullmatch(response["flow"])
        rpc.return_value = {"count": 1, "renew": "", "token": "secret"}
        resp = await c.post(
            ENDPOINT,
            json=dict(action="verify", target="grade", prior=None, flow=response["flow"]),
            headers=headers,
        )
        assert "secret" not in str(resp.json())
        assert resp.status_code == 200 and resp.json()["count"] == 1
        entry = (await c.get(ENDPOINT)).json()["accounts"][0]
        grant = {**TARGET, "account": entry["account"]}
        assert site.validate(agent.settings, agent.db, grant) == grant
        assert not site.valid(agent.settings, agent.db, {**grant, "target": "notice"})
        rpc.side_effect = site.SiteUnavailable("unavailable")
        revoke = dict(action="revoke", account=entry["account"])
        assert (await c.post(ENDPOINT, json=revoke, headers=headers)).status_code == 409
        assert not site.valid(agent.settings, agent.db, grant)
        rpc.side_effect = None
        assert (await c.post(ENDPOINT, json=revoke, headers=headers)).status_code == 200
        assert not site.accounts(agent.settings, agent.db)


async def test_expiry_and_revocation(agent, tmp_path, monkeypatch):
    grant(agent, tmp_path)
    s, db = agent.settings, agent.db

    async def revoke(*_):
        with db.transaction() as c:
            put(c, site.NS, SCOPE, {})
        return dict(rows=["do not return"])

    monkeypatch.setattr(site, "rpc", revoke)
    with pytest.raises(site.SiteExpired):
        await site.local_scores(s, db, TARGET, allowed=lambda: True)
    grant(agent, tmp_path)
    monkeypatch.setattr(site, "rpc", AsyncMock(side_effect=site.SiteExpired()))
    with pytest.raises(site.SiteExpired):
        await site.collect(s, db, TARGET, allowed=lambda: True)
    assert site.accounts(s, db)[0]["status"] == "expired"
    assert not site.valid(s, db, TARGET)


async def test_browser_replay_uses_only_bound_read_requests(tmp_path, monkeypatch):
    v = Vault(tmp_path, Fernet.generate_key())
    v.save(
        dict(
            scope=SCOPE,
            account=ACCOUNT,
            target="grade",
            salt=SALT.hex(),
            url=URL,
            host="hubs.hust.edu.cn",
            allowed=[URL],
            state={
                "cookies": [
                    dict(
                        name="SID",
                        value=COOKIE,
                        domain="hubs.hust.edu.cn",
                        path="/",
                        secure=True,
                        httpOnly=True,
                    )
                ],
                "origins": [],
            },
        )
    )
    calls = []

    async def send(self, request, **kwargs):
        calls.append(request)
        body = (
            "<table>"
            + "".join("<tr>" + "".join("<td>" + c + "</td>" for c in row) + "</tr>" for row in TABLE)
            + "</table>"
        )
        return httpx.Response(
            200, headers={"content-type": "text/html;charset=UTF-8"}, stream=httpx.ByteStream(body.encode())
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    monkeypatch.setattr(hub, "resolve", AsyncMock(return_value={"hubs.hust.edu.cn": "192.0.2.1"}))
    async with async_playwright() as pw:
        service = Service(pw, v, "ok")
        args = dict(scope=SCOPE, **TARGET, token="ok")
        for other in [{"token": "invalid"}, {"target": "exam"}, {"scope": "other"}]:
            with pytest.raises(hub.Rejected):
                await service.handle({**args, **other}, False)
        assert not calls
        sock = tmp_path / "test.sock"
        async with await asyncio.start_unix_server(lambda r, w: service.serve(r, w, False), path=sock):
            data = await site.rpc(sock, args)
        assert len(calls) == 1
        assert calls[0].headers["host"] == "hubs.hust.edu.cn" and calls[0].url.host == "192.0.2.1"
        assert COOKIE in calls[0].headers.get("cookie", "")
        assert "微积分" in str(data) and "U1234567" not in json.dumps(data)
        assert (await service.handle({**args, "local": True}, False))["rows"] == [
            "微积分 · 学期 秋 · 成绩 93"
        ]


async def test_login_session_checks_before_saving(tmp_path, monkeypatch):
    """No grants when current and replayed columns differ. Admin sessions cannot mix."""
    from services.site_reader import __main__ as runtime

    v = Vault(tmp_path, Fernet.generate_key())
    srv = Service(None, v, "test-token")
    flow = "d" * 32
    srv.bound = (SCOPE, "admin-one", flow)
    srv.login = SimpleNamespace(__aexit__=AsyncMock())
    srv.until = float("inf")
    srv.observed = {URL, hub.HOME + "other"}
    srv.page = SimpleNamespace(url=URL, wait_for_selector=AsyncMock(), is_closed=lambda: False)
    srv.finished = set()
    srv.ctx = SimpleNamespace(
        pages=[srv.page],
        cookies=AsyncMock(
            return_value=[
                dict(domain="hubs.hust.edu.cn", name="SESSION", value=COOKIE),
                dict(domain="pass.hust.edu.cn", name="ST", value="forbidden"),
            ]
        ),
    )
    request = dict(
        scope=SCOPE, session="admin-one", flow=flow, target="grade", account=ACCOUNT, action="verify"
    )
    for override in ({"session": "admin-two"}, {"flow": "e" * 32}, {"scope": SCOPE + "1"}):
        with pytest.raises(hub.Rejected, match="closed"):
            await srv.handle({**request, **override}, True)
    with pytest.raises(hub.Rejected, match="blocked"):
        await srv.handle({**request, "action": "screen"}, True)
    with pytest.raises(hub.Rejected, match="closed"):
        await srv.handle(request, True)
    srv.portal = URL
    from services.site_reader import qr

    monkeypatch.setattr(qr, "destination", AsyncMock(return_value=srv.page))
    monkeypatch.setattr(qr, "subject", AsyncMock(return_value="U1234567"))
    monkeypatch.setattr(qr, "filters", AsyncMock(return_value=[]))
    monkeypatch.setattr(runtime, "inspect_page", AsyncMock(return_value=[{"title": "same"}]))
    replay = AsyncMock(return_value=[{"title": "different"}])
    monkeypatch.setattr(runtime, "replay", replay)
    with pytest.raises(hub.Rejected, match="page"):
        await srv.handle(request, True)
    assert not (tmp_path / ACCOUNT).exists()
    replay.return_value = [{"title": "same"}]
    assert (await srv.handle(request, True))["count"] == 1
    assert "U1234567" not in str(v.get(SCOPE, ACCOUNT))
    with pytest.raises(hub.Rejected, match="closed"):
        await srv.handle(request, True)
    await srv.handle({**request, "action": "close"}, True)
    state = v.get(SCOPE, ACCOUNT)["state"]
    assert COOKIE in str(state) and "forbidden" not in str(state)
    assert srv.login is None


@pytest.mark.parametrize("width", [390, 1320])
def test_login_browser_ui(env, width):
    import base64
    from io import BytesIO
    from pathlib import Path
    from urllib.parse import urlsplit

    from fastapi.testclient import TestClient
    from PIL import Image
    from playwright.sync_api import sync_playwright, expect
    from packages.core.personal_delivery import install
    from test_admin_management import ORIGIN, PASSWORD
    from test_admin_workspace import directory

    install(env.s, env.db)
    directory(env)
    buf = BytesIO()
    Image.new("RGB", (192, 192), "navy").save(buf, format="PNG")
    fixture = {"flow": "a" * 32, "phase": "waiting", "qr": base64.b64encode(buf.getvalue()).decode()}
    calls, accounts, errors = [], [], []
    with TestClient(env.app, base_url=ORIGIN) as client, sync_playwright() as pw:
        if not Path(pw.chromium.executable_path).is_file():
            pytest.skip("Install Chromium to run admin UI test")
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": width, "height": 844})
        page.set_default_timeout(5000)
        page.on("dialog", lambda d: d.accept())
        page.on("pageerror", lambda e: errors.append(str(e)))

        def mock(route):
            req = route.request
            parsed = urlsplit(req.url)
            assert parsed.hostname == "admin.example"
            if parsed.path == ENDPOINT:
                if req.method == "POST":
                    assert req.headers["x-csrf-token"]
                    body = req.post_data_json
                    act = body["action"]
                    calls.append(act)
                    if act in ("start", "refresh"):
                        expected = list(site.TARGETS) if calls.count("start") == 1 else ["exam"]
                        assert body["targets"] == expected and body["approved"]
                        return route.fulfill(json=fixture)
                    assert act in {"poll", "verify", "check", "revoke", "close"}
                    if act == "poll":
                        return route.fulfill(json={"phase": "verified", "flow": fixture["flow"]})
                    if act == "verify":
                        if body["target"] == "grade":
                            accounts.append(
                                dict(account=ACCOUNT, status="active", targets=["grade"], last_read=0)
                            )
                        elif body["target"] == "exam" and calls.count("verify") == 3:
                            return route.fulfill(status=409, json={"detail": "栏目无效"})
                        return route.fulfill(json={"count": 1})
                    if act == "check":
                        return route.fulfill(json={"count": 1, "rows": ["成绩 93"]})
                    if act == "revoke":
                        accounts.clear()
                    return route.fulfill(json={})
                return route.fulfill(json={"available": True, "accounts": accounts})
            headers = {k: v for k, v in req.headers.items() if k not in {"host", "content-length"}}
            response = client.request(
                req.method,
                parsed.path + "?" + parsed.query,
                content=req.post_data_buffer or b"",
                headers=headers,
            )
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route("**/*", mock)
        page.goto(ORIGIN + "/#groups")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        page.locator(".group-card").first.wait_for()
        page.evaluate("location.hash='#global/agent/sites'")
        page.get_by_role("button", name="扫码登录", exact=True).click()
        dialog = page.locator("dialog[open]")
        expect(dialog).to_contain_text("pass.hust.edu.cn")
        dialog.get_by_role("button", name="确认授权并获取二维码").click()
        expect(dialog.locator("img")).to_be_visible()
        assert dialog.locator("input").count() == 0
        assert dialog.evaluate("d=>d.scrollWidth<=d.clientWidth")
        expect(dialog).to_contain_text("已验证 4 / 5")
        dialog.get_by_role("button", name="仅重试考试安排").click()
        expect(dialog).to_contain_text("已验证 5 / 5")
        assert calls.count("verify") == 6
        expect(dialog.locator("img")).to_have_count(0)
        dialog.get_by_role("button", name="完成").click()
        page.get_by_role("button", name="仅补授权考试安排").click()
        expect(dialog).to_contain_text("仅验证考试安排")
        expect(dialog.locator(".hub-field")).to_have_count(1)
        dialog.get_by_role("button", name="确认授权并获取二维码").click()
        expect(dialog).to_contain_text("已验证 1 / 1")
        assert calls.count("verify") == 7
        dialog.get_by_role("button", name="完成").click()
        page.get_by_role("button", name="只读检查").click()
        expect(dialog).to_contain_text("成绩 93")
        dialog.get_by_role("button", name="关闭").click()
        page.get_by_role("button", name="撤销并删除").click()
        expect(page.get_by_text("暂无授权。扫码后可在巡查中心添加规则。", exact=True)).to_be_visible()
        assert {"start", "poll", "verify", "close", "check", "revoke"} <= set(calls) and not errors
        browser.close()


async def test_login_rejects_external_redirect_destinations(monkeypatch):
    original = asyncio.open_connection
    requests = []

    async def fake_dial(host, port):
        requests.append((host, port))
        raise OSError

    monkeypatch.setattr(asyncio, "open_connection", fake_dial)
    async with hub.login_boundary({"hubs.hust.edu.cn": "192.0.2.1", "example.org": "192.0.2.2"}) as port:
        for target in (
            "example.org:443",
            "hubs.hust.edu.cn.evil.example:443",
            "127.0.0.1:443",
            "hubs.hust.edu.cn:80",
            "[::1]:443",
            "localhost:443",
            "hubs.hust.edu.cn:443",
        ):
            r, w = await original("127.0.0.1", port)
            w.write(f"CONNECT {target} HTTP/1.1\r\n\r\n".encode())
            await w.drain()
            body = await r.read()
            if target != "hubs.hust.edu.cn:443":
                assert b"403" in body
            w.close()
            await w.wait_closed()
    assert requests == [("192.0.2.1", 443)]


async def test_local_grade_query_and_change_detection(agent, tmp_path, monkeypatch):
    from packages.core.patrol_run import inspect_sources
    from test_agent_engine import q

    grant(agent, tmp_path)
    score = ["93"]

    async def rpc(_socket, payload):
        data = [[TABLE[0], ["微积分", "秋", "U1234567", score[0]]]]
        return {"rows": hub.table_data("grade", data, SALT, local=payload["local"])}

    monkeypatch.setattr(site, "rpc", rpc)
    assert "成绩 93" in await agent.execute(q("查询我的成绩"))
    assert await agent.execute(q("查询我的成绩", user=222)) is None
    assert await agent.execute(q("查询我的成绩", kind="group")) is None
    ask = AsyncMock()
    spec = dict(sources=[TARGET], mode="watch")
    args = dict(allowed=lambda: True, ask=ask, nonce="synthetic")
    first = await inspect_sources(agent, spec, **args)
    assert not first["answer"]
    score[0] = "88"
    second = await inspect_sources(agent, spec, previous=first["snapshot"], **args)
    assert (
        "微积分" in second["answer"] and "88" not in second["answer"] and "U1234567" not in second["answer"]
    )
    assert not ask.called and not agent.router.chat.gpt_llm.complete_message.called
