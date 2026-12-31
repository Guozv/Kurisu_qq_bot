"""Console read-only, mixed-session, persistence and replay regression cases."""

import asyncio
import hashlib
import json
import socket
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from packages.core.account_links import Grants
from packages.core.admin_management import process
from packages.core.relay_cache import RelayCache, _SCHEMA
from packages.platform.read_view import read_view
from services.admin_web.console import READ_PATH
from test_admin_management import ORIGIN, PASSWORD
from test_admin_management import env as env
from test_agent_console_browser import _seed
from test_console_ui import console_app, console_page


@pytest.fixture
def synthetic(env, tmp_path):
    assert env.s.data_dir.resolve() == tmp_path.resolve()
    _seed(env)
    return env


def sign_in(c, remember=False):
    r = c.post(
        "/console/api/login", json={"password": PASSWORD, "remember": remember}, headers={"Origin": ORIGIN}
    )
    assert r.status_code == 200


def test_preserve_prefix_on_forwarded_http(synthetic):
    with TestClient(console_app(synthetic), base_url=ORIGIN) as c:
        url = "/console/api/workspace/groups?x=y"
        r = c.get(url, headers={"X-Forwarded-Proto": "http"}, follow_redirects=False)
        assert r.status_code == 308
        assert r.headers["location"] == ORIGIN + url


def test_remembered_device_read_does_not_touch_last_seen(synthetic, tmp_path):
    with TestClient(console_app(synthetic), base_url=ORIGIN) as c:
        sign_in(c, remember=True)
        path = tmp_path / "secrets/kurisu-console/devices.sqlite"
        assert path.is_file()
        before = time.time() - 601
        with closing(sqlite3.connect(path)) as db:
            db.execute("UPDATE devices SET last_seen=?", (before,))
            db.commit()
            assert c.get("/console/api/workspace/groups").status_code == 200
            after = db.execute("SELECT last_seen FROM devices").fetchone()[0]
        assert before == after, f"Device heartbeat advanced {after - before:.1f} seconds"


def test_grants_consistent_30_day_window(tmp_path):
    grants = Grants(tmp_path)
    with grants.transaction() as db:
        db.execute(
            "INSERT INTO requests VALUES (?,?,?,?,?,?,?,?)",
            ("testid", "me", "gmail", "success", 1, 2, time.time() - 31 * 86400, "r1"),
        )
    token = read_view.set(True)
    try:
        current = grants.overview("me")
    finally:
        read_view.reset(token)
    assert current == grants.overview("me")


@pytest.mark.parametrize("kind", ["missing", "empty", "schema_only"])
def test_relay_projection_startup(synthetic, tmp_path, kind):
    with TestClient(console_app(synthetic), base_url=ORIGIN, raise_server_exceptions=False) as c:
        sign_in(c)
        path = RelayCache(synthetic.s).path
        assert path.resolve().is_relative_to(tmp_path.resolve())
        if path.exists():
            path.rename(path.with_suffix(".fixture"))
        path.parent.mkdir(exist_ok=True)
        if kind != "missing":
            path.touch()
        if kind == "schema_only":
            with closing(sqlite3.connect(path)) as db:
                db.executescript(_SCHEMA)
        before = path.read_bytes() if path.exists() else None
        codes = {r: c.get("/console/api/workspace/" + r).status_code for r in ("relay", "relay/queue")}
        after = path.read_bytes() if path.exists() else None
        assert before == after
        allowed = {200, 503} if kind == "schema_only" else {200}
        assert set(codes.values()) <= allowed, codes


def test_no_persistent_business_changes_on_seeded_reads(synthetic, tmp_path, monkeypatch):
    def blocked(*a, **kw):
        if a and getattr(a[0], "family", None) == socket.AF_UNIX:
            raise FileNotFoundError("No local agent service in the test directory")
        raise AssertionError("Unexpected external connection")

    def snapshot():
        # SQLite can create empty sidecars on first read, including mode=ro.
        return {
            str(f.relative_to(tmp_path)): hashlib.sha256(f.read_bytes()).hexdigest()
            for f in tmp_path.rglob("*")
            if f.is_file()
            and not f.name.endswith("-shm")
            and not (f.name.endswith("-wal") and not f.stat().st_size)
        }

    app = console_app(synthetic)
    with TestClient(app, base_url=ORIGIN, raise_server_exceptions=False) as c:
        sign_in(c)
        monkeypatch.setattr(socket, "create_connection", blocked)
        monkeypatch.setattr(socket.socket, "connect", blocked)
        issues = []
        for route in app.routes:
            if not route.path.startswith("/api/") or "GET" not in route.methods:
                continue
            url = route.path.replace("{gid}", "101").replace("{uid}", "201").replace("{audience}", "101")
            if "{" in url or not READ_PATH.fullmatch(url):
                continue
            before = snapshot()
            resp = c.get("/console" + url)
            after = snapshot()
            if before != after or resp.status_code >= 500:
                changes = [k for k in before.keys() | after.keys() if before.get(k) != after.get(k)]
                issues.append((url, resp.status_code, changes))
        assert not issues, issues


def test_legacy_hash_same_document(synthetic):
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(synthetic, write=True, default=True) as page:
        page.goto(ORIGIN + "/#group/101/settings")
        expect(page.get_by_role("switch", name="允许主动接话")).to_be_visible()
        expect(page).to_have_url(ORIGIN + "/#/groups/101/chat")


def test_other_tab_rotates_session_without_replaying_writes(synthetic):
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(synthetic, write=True, default=True) as page:
        page.goto(ORIGIN + "/#/groups/101/chat")
        ctrl = page.get_by_role("switch", name="允许主动接话")
        expect(ctrl).to_be_enabled()
        # Simulate a renewed browser session in a sibling tab. A login uses the same test-only ASGI client.
        status = page.evaluate(
            """async password => (await fetch('/console/api/login',{
            method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password})
        })).status""",
            PASSWORD,
        )
        assert status == 200
        posts = []
        page.on(
            "request",
            lambda r: (
                posts.append(r.url) if r.url.endswith("/api/management/jobs") and r.method == "POST" else None
            ),
        )

        def click():
            with page.expect_response(
                lambda r: r.url.endswith("/api/management/jobs") and r.request.method == "POST"
            ) as response:
                ctrl.click()
            return response.value.status

        assert click() == 403
        expect(ctrl).to_be_enabled()
        assert len(posts) == 1 and not synthetic.store.recent()
        assert click() == 200
        assert len(posts) == 2 and len(synthetic.store.recent()) == 1


def test_lost_receipt_uses_single_original_job(synthetic):
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(synthetic, write=True) as page:
        page.goto(ORIGIN + "/console/#/groups/101/chat")
        ctrl = page.get_by_role("switch", name="允许主动接话")
        expect(ctrl).to_be_enabled()
        before = ctrl.get_attribute("aria-checked")
        posts = []

        def drop(route):
            body = route.request.post_data_json
            posts.append(body["id"])
            synthetic.store.submit(body["id"], body["action"], body["params"], body["confirmed"])
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(asyncio.run, process(synthetic.router)).result(timeout=5)
            route.abort("failed")

        page.route("**/console/api/management/jobs", drop)
        ctrl.click()
        expect(ctrl).to_have_attribute("aria-checked", "false" if before == "true" else "true")
        assert posts == [r["id"] for r in synthetic.store.recent()] and len(posts) == 1
        assert not page.evaluate("Object.keys(sessionStorage).some(k=>k.startsWith('kurisu.pending.'))")


def test_logout_across_tab_rotation(synthetic):
    with console_page(synthetic, write=True, default=True) as page:
        status = page.evaluate(
            """async password=>(await fetch('/console/api/login',{
                method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({password})
            })).status""",
            PASSWORD,
        )
        assert status == 200
        page.get_by_role("button", name="管理员菜单").click()
        with page.expect_response(lambda r: r.url.endswith("/api/logout")) as resp:
            page.get_by_role("button", name="退出登录").first.click()
        page.locator("#password").wait_for()
        assert not page.evaluate(
            "async()=>(await (await fetch('/console/api/session')).json()).authenticated"
        ), f"Logout status {resp.value.status}, browser still has an active session"


def test_console_rollout_is_server_enforced_and_reversible(env, tmp_path, monkeypatch):
    from scripts.console_rollout import STAGES, set_stage
    from services.admin_web import console
    from services.admin_web.server import create_app, AdminConfig
    from test_admin_management import HASH

    # Exercise rollbacks in an already-running process and an already logged-in tab.
    monkeypatch.delenv("KURISU_CONSOLE_WRITE", raising=False)
    monkeypatch.delenv("KURISU_CONSOLE_DEFAULT", raising=False)
    _seed(env)
    out = tmp_path / "dist"
    out.mkdir()
    (out / "index.html").write_text("test-console")
    (out / "kurisu.svg").write_text("<svg/>")
    (out / "assets").mkdir()
    for name in ("entry.js", "entry.css", "lazy.js", "THIRD_PARTY.txt"):
        (out / "assets" / name).write_text("example")
    checksums = {
        p.relative_to(out).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in out.rglob("*")
        if p.is_file()
    }
    (out / "checksums.json").write_text(json.dumps(checksums))
    monkeypatch.setattr(console, "DIST", out)
    admin = tmp_path / "secrets/qq-admin.env"
    admin.parent.mkdir(exist_ok=True)
    admin.touch()
    app = create_app(tmp_path, AdminConfig(ORIGIN, HASH), settings=env.s, backend=env.app.state.backend)
    prefix = "/console/api"
    with TestClient(app, base_url=ORIGIN) as c:
        assert c.get(prefix + "/console/capabilities").status_code == 401
        assert c.get(prefix + "/console/workbench").status_code == 401
        sign_in(c)
        auth = {"Origin": ORIGIN, "X-CSRF-Token": c.get(prefix + "/session").json()["csrf_token"]}
        assert c.get(prefix + "/console/capabilities").json()["writable"] == []
        settings = prefix + "/workspace/agent/config"
        fake_job = dict(action="ui.refresh", id="rollout-001", params={"kind": "groups"})
        endpoint = prefix + "/management/jobs"
        for stage in ("preview", "groups", "agent", "all", "live", "preview"):
            set_stage(tmp_path, stage)
            current = c.get(prefix + "/console/capabilities").json()
            assert current["writable"] == sorted(STAGES[stage])
            assert current["default_console"] == (stage == "live")
            assert (c.get("/").text == "test-console") == (stage == "live")
            assert c.get("/console/").text == "test-console"
            assert 'id="dashboard"' in c.get("/classic/").text
            assert c.post(endpoint, json=fake_job, headers={"Origin": ORIGIN}).status_code == 403
            assert c.post(endpoint, json=fake_job, headers=auth).status_code == (
                200 if "groups" in STAGES[stage] else 403
            )
            assert c.post(settings, json={"enabled": True}, headers=auth).status_code == (
                200 if "agent" in STAGES[stage] else 403
            )
            assert c.post(settings, json={"limit": 0, "warn": 48}, headers=auth).status_code == (
                200 if "system" in STAGES[stage] else 403
            )
            if stage == "preview":
                with pytest.raises(ValueError):
                    set_stage(tmp_path, "unknown")
                assert (
                    c.post(
                        prefix + "/workspace/agent/sites", json={"action": "start"}, headers=auth
                    ).status_code
                    == 403
                )
                assert (
                    c.post(
                        prefix + "/workspace/agent/memory/search", json={"query": "test"}, headers=auth
                    ).status_code
                    == 200
                )
        assert len(env.store.recent()) == 1
        file = console.ConsoleGate(tmp_path).path
        for invalid in (
            "{}",
            '{"writable":["groups"], "default":true}',
            "{",
            '{"writable":["unknown"], "default":false}',
        ):
            file.write_text(invalid)
            assert not c.get(prefix + "/console/capabilities").json()["writable"]
        set_stage(tmp_path, "live")
        file.chmod(0o644)
        assert not c.get(prefix + "/console/capabilities").json()["writable"]
        assert c.get("/").text != "test-console"

    set_stage(tmp_path, "live")
    (out / "assets/lazy.js").write_text("partial upload")
    with pytest.raises(ValueError):
        set_stage(tmp_path, "live")
    broken = create_app(tmp_path, AdminConfig(ORIGIN, HASH), settings=env.s, backend=env.app.state.backend)
    with TestClient(broken, base_url=ORIGIN) as c:
        assert 'id="dashboard"' in c.get("/").text
        assert c.get("/console/", follow_redirects=False).headers["location"] == "/classic/"
        assert c.get("/console/assets/lazy.js").status_code == 404
        sign_in(c)
        assert c.get(prefix + "/console/capabilities").json()["writable"] == []


def test_scope_and_summary_are_current(synthetic):
    from test_console_relay import seed_relay

    e = synthetic
    seed_relay(e)
    with TestClient(console_app(e), base_url=ORIGIN) as client:
        sign_in(client)

        def read():
            r = client.get("/console/api/console/workbench")
            assert r.status_code == 200, r.text[:160]
            return r.json()

        r = read()
        assert r["relay"]["waiting_manual"] == 1
        assert r["relay"]["model_unavailable"] == 1
        assert not r["incomplete"] and "candidate" not in r
        now = time.time()
        e.db.set_state("hybrid", "800:runtime", dict(available=True, configured=True, last_success=now))
        assert read()["local"] == "recent"
        e.db.set_state("hybrid", "800", {"enabled": False})
        assert read()["local"] == "off"
        e.db.set_state("hybrid", "800", {"enabled": True})
        for extra, expected in [
            ({"paused_tasks": {"judge": now + 600}}, "paused"),
            ({"last_error_at": now + 1}, "failed"),
        ]:
            e.db.set_state(
                "hybrid", "800:runtime", dict(available=True, configured=True, last_success=now, **extra)
            )
            assert read()["local"] == expected
        e.db.set_state("personal_delivery", "active", {"bot": 800, "owner": 901})
        restricted = read()
        assert not restricted["owner"] and not restricted["jobs"] and not restricted["attention"]
        assert restricted["relay"] is None and not restricted["recent"]


def test_preview_rejects_business_writes_even_if_ui_is_stale(synthetic):
    env = synthetic
    # The fixture has an outstanding private report. It must be unchanged.
    with closing(env.db.connect()) as c:
        before = c.execute("SELECT * FROM outbox ORDER BY id").fetchall()
    with TestClient(console_app(env), base_url=ORIGIN) as client:
        sign_in(client)
        hdr = {"Origin": ORIGIN, "X-CSRF-Token": client.get("/console/api/session").json()["csrf_token"]}
        for route in (
            "login-qr",
            "recover-qq",
            "workspace/connections",
            "gemini-mail/refresh",
            "workspace/top20-posters",
            "management/uploads",
            "management/stickers/describe",
            "workspace/agent/patrol/query",
            "workspace/agent/autonomous",
            "workspace/agent/quality-trends",
            "workspace/groups/101/quiz",
            "workspace/agent/documents/search",
            "workspace/relay/rescore",
            "profiles/mutate",
            "sports/feature",
        ):
            res = client.post("/console/api/" + route, json={}, headers=hdr)
            assert res.status_code == 403, route
        assert client.delete("/console/api/workspace/groups/101/memories/1", headers=hdr).status_code == 403
        assert not env.store.recent()
        with closing(env.db.connect()) as c:
            assert before == c.execute("SELECT * FROM outbox ORDER BY id").fetchall()


def test_old_mail_or_digest_confirmation_cannot_requeue_new_attempt(synthetic):
    env = synthetic
    base = "/console/api/workspace/agent/"
    with env.db.transaction() as c:
        assert c.execute("UPDATE outbox SET status='failed',attempts=3").rowcount == 1
    with TestClient(console_app(env, write={"agent"}), base_url=ORIGIN) as client:
        sign_in(client)
        hdr = {"Origin": ORIGIN, "X-CSRF-Token": client.get("/console/api/session").json()["csrf_token"]}
        first = client.get(base + "briefing").json()["attention"][0]
        assert first["status"] == "failed" and first["attempts"] == 3
        path = base + "digest/delivery/" + str(first["id"])
        action = dict(action="retry", confirmed=True)
        assert client.post(path, json=action, headers=hdr).status_code == 422
        action.update(status=first["status"], attempts=first["attempts"])
        assert client.post(path, json=action, headers=hdr).status_code == 200
        with env.db.transaction() as c:
            c.execute("UPDATE outbox SET status='uncertain',attempts=1")
        assert client.post(path, json=action, headers=hdr).status_code == 409
        with closing(env.db.connect()) as c:
            assert tuple(c.execute("SELECT status,attempts FROM outbox").fetchone()) == ("uncertain", 1)


def seed_vector_probe(synthetic, monkeypatch):
    from packages.core.group_memory_store import GroupMemoryStore
    from packages.core.semantic_memory import SemanticMemory

    host = synthetic.s.data_dir / "admin-model"
    monkeypatch.setenv("KURISU_VECTOR_DIR", str(host))
    host.mkdir()
    for file in ["model_int8.onnx", "tokenizer.json"]:
        (host / file).write_bytes(b"placeholder, not a model")
    store = GroupMemoryStore(synthetic.s, synthetic.db)
    SemanticMemory(store).close()
    with synthetic.db.transaction() as db:
        db.execute(
            "INSERT INTO group_memory_vectors(bot,gid,memory_id,model,version,vector) VALUES(800,101,51,'sample',1,x'1234')"
        )
    return host


def test_workbench_separates_bot_encoder_from_preview_files(synthetic, monkeypatch):
    host = seed_vector_probe(synthetic, monkeypatch)
    with TestClient(console_app(synthetic), base_url=ORIGIN) as client:
        sign_in(client)

        def vector_status():
            r = client.get("/console/api/console/workbench")
            assert r.status_code == 200
            return r.json()["vector_ready"], r.json()["vector_files"]

        for value, age, expected in [
            (False, 1, False),
            (True, 1, True),
            (False, 75, None),
            (True, 75, None),
            ("True", 1, None),
            (None, 1, None),
        ]:
            synthetic.db.set_state(
                "health", "qqbot", {"at": time.time() - age, "status": "running", "vector_ready": value}
            )
            assert vector_status() == (expected, True)
        (host / "model_int8.onnx").unlink()
        synthetic.db.set_state(
            "health", "qqbot", {"at": time.time(), "status": "running", "vector_ready": True}
        )
        assert vector_status() == (True, False)


def test_missing_worker_model_visible_with_healthy_admin_files(synthetic, monkeypatch):
    seed_vector_probe(synthetic, monkeypatch)
    synthetic.db.set_state("health", "qqbot", {"at": time.time(), "status": "running", "vector_ready": False})
    with console_page(synthetic) as page:
        page.get_by_text("机器人未能加载记忆向量模型", exact=True).wait_for()
        page.get_by_text("加载失败", exact=True).wait_for()
        synthetic.db.set_state(
            "health", "qqbot", {"at": time.time(), "status": "running", "vector_ready": True}
        )
        page.reload()
        page.get_by_text("已加载", exact=True).wait_for()
        assert not page.get_by_text("机器人未能加载记忆向量模型", exact=True).count()
