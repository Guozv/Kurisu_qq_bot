"""Batch edits through the authenticated web API and real offline job processor."""

from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from packages.core.admin_management import process
from test_admin_management import ORIGIN, PASSWORD, client, login
from test_admin_management import env as env
from test_admin_workspace import directory
from test_console_ui import console_app

BATCH = "/api/workspace/groups/batch"
JOBS = "/api/management/jobs"


def payload(snapshot, changes, identifier="batch-groups-test"):
    return {
        "id": identifier,
        "action": "ui.group.batch",
        "confirmed": True,
        "params": {
            "groups": [row["id"] for row in snapshot["items"]],
            "revision": snapshot["revision"],
            "changes": changes,
        },
    }


async def snapshot(c, ids="101,102"):
    response = await c.get(BATCH, params={"ids": ids})
    assert response.status_code == 200, response.text
    data = response.json()
    assert isinstance(data["revision"], str) and data["revision"]
    assert sorted(row["id"] for row in data["items"]) == sorted(ids.split(","))
    return data


def values(data):
    return {row["id"]: row["values"] for row in data["items"]}


async def queue(c, headers, body):
    response = await c.post(JOBS, json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "queued"


@pytest.mark.parametrize("write", [False, {"stickers"}, {"groups"}])
async def test_console_group_permission_and_session(env, write):
    directory(env)
    path = "/console" + BATCH + "?ids=101,102"
    with TestClient(console_app(env, write=write), base_url=ORIGIN) as c:
        assert c.get(path).status_code == 401
        auth = c.post("/console/api/login", headers={"Origin": ORIGIN}, json={"password": PASSWORD})
        headers = {"Origin": ORIGIN, "X-CSRF-Token": auth.json()["csrf_token"]}
        response = c.get(path)
        assert response.status_code == 200
        body = payload(response.json(), {"auto_enabled": True})
        assert c.post("/console" + JOBS, headers={"Origin": ORIGIN}, json=body).status_code == 403
        result = c.post("/console" + JOBS, headers=headers, json=body)
        if write != {"groups"}:
            assert result.status_code == 403 and env.store.recent() == []
            return
        assert result.status_code == 200
        await process(env.router)
        assert env.store.job(body["id"])["data"]["updated"] == ["101", "102"]


async def test_all_allowed_groups_patch_only_selected_fields_and_replay(env):
    store = directory(env)
    env.router.autoreply.update(101, {"level": "low", "enabled": True, "cooldown": 51})
    env.router.autoreply.update(102, {"level": "high", "cooldown": 97})
    env.router.chat.backends.set_group(102, "deepseek")
    env.router.stickers.notes.set_policy(101, False, "active")
    env.router.url_auto_summary.update(102, {"blocked_domains": ["example.org"]})
    store.hybrid.update(101, {"mode": "hybrid", "learning": False})
    hybrid = [store.hybrid.group(gid) for gid in (101, 102)]
    async with client(env) as c:
        headers = await login(c)
        groups = (await c.get("/api/workspace/groups")).json()["items"]
        ids = ",".join(item["id"] for item in groups if item["allowed"])
        before = await snapshot(c, ids)
        assert before["limits"] == store.group(101)["limits"]
        initial = values(before)
        assert initial["101"]["auto_level"] == "low" and initial["102"]["auto_level"] == "high"
        assert initial["101"]["auto_enabled"] is True and initial["102"]["auto_enabled"] is False
        body = payload(before, {"auto_enabled": True})
        for _ in range(2):
            await queue(c, headers, body)
        assert await snapshot(c) == before
        await process(env.router)
        result = (await c.get(JOBS + "/" + body["id"])).json()
        assert result["state"] == "done", result
        assert result["data"]["updated"] == ["102"]
        assert result["data"]["unchanged"] == ["101"]
        after = await snapshot(c)
        assert after["revision"] != before["revision"]
        assert values(after) == {gid: {**row, "auto_enabled": True} for gid, row in initial.items()}
        assert (await c.post(JOBS, headers=headers, json=body)).json() == result
        reused = payload(after, {"auto_enabled": False})
        assert (await c.post(JOBS, headers=headers, json=reused)).status_code == 409
        await process(env.router)
        assert len(env.store.recent()) == 1 and await snapshot(c) == after
    assert [store.hybrid.group(gid) for gid in (101, 102)] == hybrid
    assert env.router.groups == [101, 102]
    assert env.router.autoreply.config(102)["enabled"] is True
    assert env.router.autoreply.config(102)["cooldown"] == 97
    assert env.router.chat.backends.group_override(102) == "deepseek"
    assert env.router.url_auto_summary.config(102)["blocked_domains"] == ["example.org"]


async def test_settings_and_subscriptions_round_trip_through_runtime_stores(env):
    store = directory(env)
    env.router.cs.subscribe(101, "team", 77)
    env.router.cs.subscribe(102, "event", 100)
    env.router.cs.subscribe(102, "event", 77)
    env.router.url_auto_summary.update(101, {"blocked_domains": ["example.org"]})
    env.router.cs.add_subscriber_group(101)
    env.router.cs.remove_subscriber_group(102)
    settings = {
        "auto_enabled": True,
        "auto_level": "high",
        "cooldown": 77,
        "check_interval": 19,
        "sticker_enabled": False,
        "sticker_level": "restrained",
        "backend": "gpt",
        "profiles": True,
        "learning": False,
        "url_enabled": True,
        "include_share_cards": False,
        "url_cooldown": 87,
        "steam": True,
        "top20": True,
        "default_cs": True,
        "tibo": "reset",
    }
    async with client(env) as c:
        headers = await login(c)
        before = await snapshot(c)
        assert values(before)["102"]["cs"]["event:100"] is True
        edits = {**settings, "cs": {"team:42": True, "event:100": False}}
        await queue(c, headers, payload(before, edits))
        await process(env.router)
        result = env.store.recent()[0]
        assert result["state"] == "done", result
        assert result["data"]["updated"] == ["101", "102"]
        after = await snapshot(c)
        for gid, retained in [(101, "team:77"), (102, "event:77")]:
            row = values(after)[str(gid)]
            assert {key: row[key] for key in settings} == settings
            assert {key for key, subscribed in row["cs"].items() if subscribed} == {retained, "team:42"}
            group = store.group(gid)
            assert group["backend"]["override"] == "gpt"
            assert group["autoreply"] == {
                "enabled": True,
                "level": "high",
                "cooldown": 77,
                "check_interval": 19,
            }
            assert group["stickers"]["override"] == {"enabled": False, "level": "restrained"}
            assert group["profiles"]["enabled"] and not group["profiles"]["learning"]
            assert group["url_auto_summary"] == {
                "enabled": True,
                "cooldown": 87,
                "include_share_cards": False,
                "blocked_domains": ["example.org"] if gid == 101 else [],
            }
            sub = group["subscriptions"]
            assert sub["steam"] and sub["top20"] and sub["default_cs"]
            assert sub["tibo"] and sub["tibo_section"] == "reset"
            assert {f"{r['kind']}:{r['source_id']}" for r in sub["cs"]} == {retained, "team:42"}
        for section in ("product", "all", "off"):
            selected = await snapshot(c, "102")
            edits = {
                "tibo": section,
                "cs": {"event:42": True, "team:42": False},
                "steam": False,
                "top20": False,
                "default_cs": False,
            }
            body = payload(selected, edits, "batch-section-" + section)
            await queue(c, headers, body)
            await process(env.router)
            assert env.store.job(body["id"])["state"] == "done"
            sub = store.subscriptions(102)
            assert (sub["tibo_section"] if sub["tibo"] else "off") == section
            assert not any(sub[key] for key in ("steam", "top20", "default_cs"))
            assert {f"{r['kind']}:{r['source_id']}" for r in sub["cs"]} == {"event:42", "event:77"}
            assert values(await snapshot(c))["101"] == values(after)["101"]
    with closing(env.db.connect()) as conn:
        assert not conn.execute("SELECT 1 FROM outbox").fetchone()


async def test_reject_unconfirmed_invalid_batches_before_queueing(env):
    directory(env)
    async with client(env) as c:
        assert (await c.get(BATCH, params={"ids": "101,102"})).status_code == 401
        headers = await login(c)
        for ids in ("", "101,101", "101,", "101,0", "101,x"):
            assert (await c.get(BATCH, params={"ids": ids})).status_code in (400, 422), ids
        for ids in ("103", "101,999"):
            assert (await c.get(BATCH, params={"ids": ids})).status_code == 403
        before = await snapshot(c)
        body = payload(before, {"steam": True})
        assert (await c.post(JOBS, json=body, headers={"Origin": ORIGIN})).status_code == 403
        foreign = {**headers, "Origin": "https://foreign.example"}
        assert (await c.post(JOBS, json=body, headers=foreign)).status_code == 403
        for confirmed in (False, 1, "true"):
            result = await c.post(JOBS, headers=headers, json={**body, "confirmed": confirmed})
            assert result.status_code == 409
        invalid = [
            {"groups": []},
            {"groups": ["101", "101"]},
            {"groups": ["101", "0"]},
            {"groups": "101,102"},
            {"changes": {}},
            {"revision": ""},
            {"unknown": True},
        ]
        for bad in (
            {"hybrid": {"mode": "hybrid"}},
            {"learning": 1},
            {"access": True},
            {"reset": True},
            {"backend": "qwen"},
            {"tibo": "news"},
            {"auto_level": "active"},
            {"sticker_level": "low"},
            {"url_enabled": "false"},
            {"check_interval": True},
            {"cs": {"team:0": True}},
            {"cs": {"event:-1": False}},
            {"cs": {"other:42": False}},
            {"cs": {"event:42": "true"}},
            {"cs": {"team:9223372036854775808": True}},
        ):
            invalid.append({"changes": {"steam": True, **bad}})
        for key in ("cooldown", "check_interval", "url_cooldown"):
            lo, hi = before["limits"][key]
            invalid.extend({"changes": {key: val}} for val in (lo - 1, hi + 1, str(lo)))
        for override in invalid:
            request = {**body, "params": {**body["params"], **override}}
            response = await c.post(JOBS, json=request, headers=headers)
            assert response.status_code in (400, 422), (override, response.text)
        assert env.store.recent() == []
        assert await snapshot(c) == before


@pytest.mark.parametrize("revoke", [False, True], ids=["concurrent-edit", "revoked-between-queue-and-run"])
async def test_recheck_entire_selection_at_execution(env, revoke):
    store = directory(env)
    async with client(env) as c:
        headers = await login(c)
        before = await snapshot(c)
        body = payload(before, {"auto_enabled": True, "steam": True, "cooldown": 132})
        await queue(c, headers, body)
        if revoke:
            env.router.set_group_access(102, False)
        else:
            env.router.autoreply.update(102, {"cooldown": 123})
            assert (await snapshot(c))["revision"] != before["revision"]
        expected = [store.auto.config(gid) for gid in (101, 102)]
        await process(env.router)
        result = env.store.job(body["id"])
        assert result["state"] == "failed" and result["data"]["status"] == (403 if revoke else 409)
        assert [store.auto.config(gid) for gid in (101, 102)] == expected
        assert not any(store.subscriptions(gid)["steam"] for gid in (101, 102))
        if revoke:
            assert (await c.get(BATCH, params={"ids": "101,102"})).status_code == 403
        else:
            fresh = payload(await snapshot(c), {"cooldown": 132}, "batch-fresh-revision")
            await queue(c, headers, fresh)
            await process(env.router)
            assert env.store.job(fresh["id"])["state"] == "done"
            assert [store.auto.config(gid)["cooldown"] for gid in (101, 102)] == [132, 132]


async def test_sql_failure_on_final_group_rolls_back_first_group(env, monkeypatch):
    directory(env)
    attempts = []
    connect = env.db.connect

    def traced_connect(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.create_function("record_batch_write", 1, attempts.append)
        return conn

    monkeypatch.setattr(env.db, "connect", traced_connect)
    with env.db.transaction() as conn:
        conn.execute("""
            CREATE TRIGGER fail_last_group AFTER INSERT ON state
            WHEN NEW.namespace='autoreply'
            BEGIN
                SELECT record_batch_write(NEW.key);
                SELECT RAISE(ABORT, 'synthetic failure') WHERE NEW.key='group:102';
            END
        """)
    async with client(env) as c:
        headers = await login(c)
        before = await snapshot(c)
        body = payload(before, {"auto_enabled": True, "tibo": "all", "learning": False})
        await queue(c, headers, body)
        await process(env.router)
        assert attempts == ["group:101", "group:102"]
        assert env.store.job(body["id"])["state"] in {"failed", "uncertain"}
        assert await snapshot(c) == before
        assert env.db.get_state("autoreply", "group:101") is None


async def test_subscription_edits_preserve_implicit_default_groups_and_noop(env):
    directory(env)
    env.router.cs.subscribe(102, "event", 55)
    assert env.db.get_state("cs", "subscriber_groups") is None
    assert env.router.cs.subscriber_groups() == [102]
    async with client(env) as c:
        headers = await login(c)
        before = await snapshot(c)
        edits = {"cs": {"event:55": False, "team:42": True}}
        await queue(c, headers, payload(before, edits))
        await process(env.router)
        assert env.store.recent()[0]["state"] == "done"
        assert env.router.cs.subscriber_groups() == [102]
        after = await snapshot(c)
        for gid, row in values(after).items():
            assert row["cs"] == {"team:42": True}
            assert row["default_cs"] is (gid == "102")
        body = payload(after, edits, "batch-no-op")
        await queue(c, headers, body)
        await process(env.router)
        result = env.store.job(body["id"])
        assert result["state"] == "done"
        assert result["data"]["updated"] == [] and result["data"]["unchanged"] == ["101", "102"]
        assert await snapshot(c) == after


async def test_revision_cannot_be_reused_for_a_different_selection(env):
    directory(env)
    async with client(env) as c:
        headers = await login(c)
        before = await snapshot(c)
        single = await snapshot(c, "101")
        body = payload(single, {"steam": True})
        body["params"]["groups"].append("102")
        await queue(c, headers, body)
        await process(env.router)
        result = env.store.job(body["id"])
        assert result["state"] == "failed" and result["data"]["status"] == 409
        assert await snapshot(c) == before


async def test_explicit_defaults_survive_later_individual_unsubscribe(env):
    directory(env)
    assert env.db.get_state("cs", "subscriber_groups") is None
    async with client(env) as c:
        headers = await login(c)
        changes = {"default_cs": True, "top20": True, "cs": {"team:42": True}}
        await queue(c, headers, payload(await snapshot(c), changes))
        await process(env.router)
        assert env.store.recent()[0]["state"] == "done"
        for gid in (101, 102):
            env.router.cs.top20.unsubscribe(gid)
            env.router.cs.unsubscribe(gid, "team", 42)
        assert env.router.cs.subscriber_groups() == [101, 102]
        assert all(row["default_cs"] for row in values(await snapshot(c)).values())
