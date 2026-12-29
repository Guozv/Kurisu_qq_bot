"""No account, browser profile, live network, SSH or QQ connection is used here."""

import pytest

from packages.core.account_links import Grants, Invalid
from packages.core.personal_delivery import install
from scripts import account_link, local_login
from test_admin_management import client, env as env, login

BASE = "/api/workspace/connections"


async def test_launch_requires_admin_and_stale_requests_are_not_reused(env):
    install(env.s, env.db)
    async with client(env) as c:
        assert (await c.get(BASE)).status_code == 401
        hdr = await login(c)
        action = {"action": "login", "provider": "gmail"}
        assert (await c.post(BASE, json=action)).status_code == 403
        for extra in ({"provider": "other"}, {"command": "id"}, {"host": "host.invalid"}, {"port": 80}):
            assert (await c.post(BASE, json={**action, **extra}, headers=hdr)).status_code == 422
        link = (await c.post(BASE, json=action, headers=hdr)).json()["link"]
        assert local_login.LINK.fullmatch(link)
        ticket = link.rsplit("/", 1)[1]
        assert ticket not in (await c.get(BASE)).text
        s = (await c.get(BASE)).json()["services"][0]
        assert s["own"] and s["status"] == "waiting"
        assert (await c.post(BASE, json=action, headers=hdr)).status_code == 409
        async with client(env) as other:
            foreign = await login(other)
            assert (
                await other.post(
                    BASE, json=dict(provider="gmail", action="cancel", stamp=s["stamp"]), headers=foreign
                )
            ).status_code == 409
        await c.post("/api/logout", headers=hdr)
        await login(c)
        assert (await c.get(BASE)).json()["services"][0]["status"] == "cancelled"
        env.s.owner_qq = 901
        assert (await c.get(BASE)).status_code == 403


def test_first_registration_host_is_not_a_new_account(tmp_path):
    store = Grants(tmp_path)
    ticket = store.begin("a", "chatgpt")
    store.transition(ticket, "chatgpt", ["waiting"], "opening")
    path = store.file("chatgpt")
    path.parent.mkdir(parents=True)
    path.write_text('{"host":"synthetic"}')
    store.transition(ticket, "chatgpt", ["opening"], "browser")
    store.transition(ticket, "chatgpt", ["browser"], "checking")
    path.write_text('{"host":"synthetic","revision":"connection1"}')
    assert store.generation("chatgpt") != "absent"


def test_grants_single_use_deadline_and_replacement(tmp_path):
    t = [5]
    store = Grants(tmp_path, lambda: t[0])
    ticket = store.begin("a", "gmail")
    assert ticket.encode() not in store.path.read_bytes()
    with pytest.raises(Invalid):
        store.transition(ticket, "chatgpt", ["waiting"], "opening")
    store.transition(ticket, "gmail", ["waiting"], "opening")
    with pytest.raises(Invalid):
        store.transition(ticket, "gmail", ["waiting"], "opening")
    t[0] += 601
    with pytest.raises(Invalid):
        store.transition(ticket, "gmail", ["opening"], "browser")
    assert store.overview("a")[0]["status"] == "expired"
    new = store.begin("b", "gmail")
    p = store.file("gmail")
    p.parent.mkdir()
    p.write_bytes(b"replaced")
    with pytest.raises(Invalid):
        store.transition(new, "gmail", ["waiting"], "opening")


@pytest.mark.parametrize("provider", ["gmail", "chatgpt", "pixiv"])
def test_fixed_command_and_no_remote_input(provider):
    uri = f"kurisu-auth://connect/{provider}/" + "a" * 48
    host = "u@server.example"
    command = local_login.command(host, uri)
    assert command[-2] == host and "-oStrictHostKeyChecking=yes" in command
    if provider != "pixiv":
        assert command[command.index("-L") + 1].startswith("127.0.0.1:")
    for bad in (
        uri + "?command=id",
        uri + " & action",
        uri + "%0a",
        uri.replace("connect", "example.com"),
        uri[:-1],
    ):
        with pytest.raises(ValueError):
            local_login.command(host, bad)
    with pytest.raises(ValueError):
        local_login.command("-oBad", uri)


def test_explicit_pixiv_file_only(tmp_path, monkeypatch):
    selected = b"# Netscape HTTP Cookie File\n.pixiv.net\tTRUE\t/\tTRUE\t0\tPHPSESSID\tfixture\n"
    prefs = b".pixiv.net\tTRUE\t/\tTRUE\t0\tpreference\tno\n"
    assert local_login.service_file(selected + prefs) == selected
    for raw in (selected * 2, selected + prefs.replace(b"pixiv.net", b"example.org"), prefs, b""):
        with pytest.raises(ValueError):
            local_login.service_file(raw)
    store = Grants(tmp_path)
    dest = store.file("pixiv")
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"previous")

    def reject(*args):
        raise Invalid

    monkeypatch.setattr(account_link, "_check", reject)
    with pytest.raises(Invalid):
        account_link._replace(store, "pixiv", selected, store.generation("pixiv"))
    assert dest.read_bytes() == b"previous"
    monkeypatch.setattr(account_link, "_check", lambda *a: None)
    account_link._replace(store, "pixiv", selected, store.generation("pixiv"))
    assert dest.read_bytes() == selected and dest.stat().st_mode & 0o077 == 0


async def test_disconnect_revision_and_check_are_closed_actions(env, monkeypatch):
    from services.admin_web import connections

    install(env.s, env.db)
    calls = []

    def stub(store, provider, action, revision):
        calls.append((provider, action))
        return "success"

    monkeypatch.setattr(connections, "local_action", stub)
    async with client(env) as c:
        hdr = await login(c)
        data = dict(action="disconnect", provider="pixiv", revision="old", confirmed=True)
        assert (await c.post(BASE, json=data, headers=hdr)).status_code == 409
        data.update(revision="absent", confirmed=False)
        assert (await c.post(BASE, json=data, headers=hdr)).status_code == 422
        assert not calls
        data.update(confirmed=True, action="check")
        assert (await c.post(BASE, json=data, headers=hdr)).status_code == 200
        assert calls == [("pixiv", "check")]


def test_loopback_reject_foreign_host_replay_and_duplicate_fields():
    from http.server import HTTPServer
    from http.client import HTTPConnection
    import threading

    received = []
    handler = account_link._callback(
        "127.0.0.1:18080", "/start/nonce", "/", "https://example.org/?state=x", received.append
    )
    with HTTPServer(("127.0.0.1", 0), handler) as server:
        server.opened = False
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:

            def get(url, host="127.0.0.1:18080"):
                h = HTTPConnection(*server.server_address, timeout=3)
                h.request("GET", url, headers={"Host": host})
                resp = h.getresponse()
                h.close()
                return resp.status

            assert get("/start/nonce", "bad.invalid") == 403
            assert get("/?state=x&code=y") == 404
            assert get("/start/nonce") == 303
            assert get("/start/nonce") == 404
            assert get("/?state=x&state=x&code=y") == 400
            assert not received
            assert get("/?state=x&code=y") == 200
            assert received == [dict(state="x", code="y")]
        finally:
            server.shutdown()
            t.join()


async def test_restart_or_password_rotation_invalidates_login_handoff(env):
    from services.admin_web.server import create_app, AdminConfig
    from services.admin_web.auth import password_hash
    from test_admin_management import ORIGIN

    install(env.s, env.db)
    async with client(env) as c:
        headers = await login(c)
        first = (await c.post(BASE, json={"action": "login", "provider": "gmail"}, headers=headers)).json()
    old_key = first["link"].rsplit("/", 1)[1]
    root = env.s.data_dir
    store = Grants(root)
    assert store.overview("another")[0]["status"] == "waiting"
    create_app(
        root,
        AdminConfig(ORIGIN, password_hash("changed-private-test-pass")),
        settings=env.s,
        backend=env.app.state.backend,
    )
    with pytest.raises(Invalid):
        store.transition(old_key, "gmail", ["waiting"], "opening")
    assert store.begin("new", "gmail") != old_key


async def test_session_rechecked_after_awaiting_the_body(env, monkeypatch):
    from services.admin_web import connections

    install(env.s, env.db)
    original = connections.read_body

    async def expired(request, limit):
        body = await original(request, limit)
        env.app.state.sessions.entries.clear()
        return body

    monkeypatch.setattr(connections, "read_body", expired)
    async with client(env) as c:
        headers = await login(c)
        response = await c.post(BASE, json={"provider": "gmail", "action": "login"}, headers=headers)
        assert response.status_code == 401
    assert Grants(env.s.data_dir).overview("nobody")[0]["status"] == "idle"


def test_windows_browser_uses_same_numeric_loopback_as_ssh_and_callback(tmp_path, monkeypatch):
    from pathlib import Path
    from google_auth_oauthlib.flow import InstalledAppFlow

    store = Grants(tmp_path)
    cfg = store.file("gmail").with_name("gmail-client.json")
    cfg.parent.mkdir(parents=True)
    cfg.write_text('{"installed":{}}')

    class OAuth:
        def authorization_url(self, **kwargs):
            assert self.redirect_uri == "http://127.0.0.1:18080/"
            return "https://accounts.google.com/consent", "test"

    monkeypatch.setattr(InstalledAppFlow, "from_client_config", lambda *a, **kw: OAuth())
    with account_link.gmail(store, "absent"):
        pass
    launcher = Path("deploy/local-login/Launcher.cs").read_text()
    for port in local_login.PORTS.values():
        assert f"http://127.0.0.1:{port}" in launcher
