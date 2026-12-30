import io
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from apps.qqbot.router import Router
from packages.core.admin_catalog import ACTIONS, render
from packages.core.admin_management import ManagementStore, process
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_profiles import GroupProfileStore
from packages.core.profile_memory import ProfileError
from services.admin_web.auth import password_hash
from services.admin_web.server import AdminConfig, create_app

ORIGIN = "https://admin.example"
PASSWORD = "synthetic-console-password"
HASH = password_hash(PASSWORD)


@pytest.fixture
def env(tmp_path):
    s = Settings(
        _env_file=None,
        data_dir=tmp_path,
        bot_qq=800,
        owner_qq=900,
        allowed_groups="101,102",
        websearch_auto=False,
    )
    db = Database(s.database_path)
    profiles = GroupProfileStore(s, db)
    profiles.import_bundle(
        {
            "groups": {
                "101": {
                    "enabled": True,
                    "group_name": "测试群",
                    "members": [{"user_id": 201, "nickname": "测试成员", "bio": "喜欢 Python"}],
                }
            }
        }
    )
    router = Router(s, db, llm=SimpleNamespace(configured=False))
    backend = SimpleNamespace(
        db=db,
        status=AsyncMock(return_value={"ready": True, "status": "online", "bot_qq": 800, "features": {}}),
    )
    app = create_app(tmp_path, AdminConfig(ORIGIN, HASH), settings=s, backend=backend)
    return SimpleNamespace(
        s=s, db=db, router=router, app=app, store=ManagementStore(s, db), profiles=profiles
    )


async def login(client):
    response = await client.post("/api/login", json={"password": PASSWORD}, headers={"Origin": ORIGIN})
    return {"Origin": ORIGIN, "X-CSRF-Token": response.json()["csrf_token"]}


def client(e):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=e.app), base_url=ORIGIN)


async def test_profile_and_operations_require_admin_and_csrf(env):
    async with client(env) as c:
        for path in (
            "/api/profiles/groups",
            "/api/profiles/groups/101/members",
            "/api/profiles/groups/101/members/201",
            "/api/management/catalog",
            "/api/management/jobs",
            "/api/management/stickers",
        ):
            assert (await c.get(path)).status_code == 401
        headers = await login(c)
        data = {
            "group_id": "101",
            "user_id": "201",
            "operation": "upsert_base",
            "payload": {"bio": "新简介"},
            "revision": 0,
            "operation_id": "web-edit-1",
        }
        assert (
            await c.post("/api/profiles/mutate", json=data, headers={"Origin": ORIGIN})
        ).status_code == 403
        assert (
            await c.post(
                "/api/profiles/mutate", json=data, headers={**headers, "Origin": "https://other.example"}
            )
        ).status_code == 403
        assert (await c.post("/api/profiles/mutate", json=data, headers=headers)).status_code == 200
        assert (
            await c.post("/api/profiles/mutate", json={**data, "operation_id": "web-edit-2"}, headers=headers)
        ).status_code == 409
        response = await c.get("/api/profiles/groups/101/members/201")
        assert response.json()["base"]["bio"] == "新简介"
        assert (await c.get("/api/profiles/groups/999/members")).status_code == 403
        assert len((await c.get("/api/profiles/groups/101/members/201/history")).json()["items"]) == 2


async def test_graphical_action_is_validated_deduplicated_and_executed_by_runtime(env):
    e = env
    async with client(e) as c:
        headers = await login(c)
        catalog = (await c.get("/api/management/catalog")).json()
        assert len(catalog["actions"]) > 60 and all("template" not in a for a in catalog["actions"])
        body = {"id": "graphical-add-group", "action": "group.add", "params": {"group": "103"}}
        first = await c.post("/api/management/jobs", json=body, headers=headers)
        assert first.status_code == 200 and first.json()["state"] == "queued"
        assert 103 not in e.router.groups
        await process(e.router)
        assert 103 in e.router.groups
        assert (await c.post("/api/management/jobs", json=body, headers=headers)).json()["state"] == "done"
        changed = {**body, "params": {"group": "104"}}
        assert (await c.post("/api/management/jobs", json=changed, headers=headers)).status_code == 409
        assert len(e.store.recent()) == 1
        assert (
            await c.post(
                "/api/management/jobs",
                json={"id": "drop-group-103", "action": "group.remove", "params": {"group": "103"}},
                headers=headers,
            )
        ).status_code == 409
        assert (
            await c.post(
                "/api/management/jobs",
                json={"id": "free-command-test", "action": "#feature chat off", "params": {}},
                headers=headers,
            )
        ).status_code == 400


async def test_runtime_does_not_replay_unknown_operation(env):
    e = env
    e.store.submit("interrupted-op", "group.add", {"group": "103"})
    with e.db.transaction() as conn:
        conn.execute("UPDATE admin_jobs SET state='running',started_at=1")
    await process(e.router)
    assert e.store.job("interrupted-op")["state"] == "uncertain"
    assert 103 not in e.router.groups


async def test_admin_upload_gallery_and_actual_sticker_store_without_qq_messages(env):
    e = env
    image = io.BytesIO()
    Image.new("RGB", (32, 32), "blue").save(image, format="PNG")
    async with client(e) as c:
        headers = await login(c)
        assert (
            await c.post("/api/management/uploads", content=b"<svg/>", headers=headers)
        ).status_code == 422
        uploaded = await c.post("/api/management/uploads", content=image.getvalue(), headers=headers)
        assert uploaded.status_code == 200
        e.store.submit(
            "upload-sticker-1",
            "sticker.upload",
            {"asset": uploaded.json()["id"], "name": "测试图", "mood": "开心", "shared": "共享"},
        )
        await process(e.router)
        assert e.store.job("upload-sticker-1")["state"] == "done"
        rows = (await c.get("/api/management/stickers")).json()["items"]
        assert len(rows) == 1 and rows[0]["name"] == "测试图"
        assert (await c.get(f"/api/management/stickers/{rows[0]['id']}/image")).status_code == 200
        with e.db.connect() as conn:
            assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM admin_uploads").fetchone()[0] == 0


def test_catalog_covers_existing_plugins_and_rejects_command_injection(env):
    mapped = {
        "group_profiles": "profiles",
        "autoreply": "autoreply",
        "gpt": "gpt",
        "web": "web",
        "tibo": "tibo",
        "aidaily": "aidaily",
        "steam": "steam",
        "cs": "cs",
        "hltv": "hltv",
        "ddl": "ddl",
        "bili": "bili",
        "pixiv": "pixiv",
        "sticker": "sticker",
        "hustrun": "hustrun",
        "blacklist": "blacklist",
        "linkreader": "link",
        "imagesearch": "image",
        "gptlang": "gptlang",
        "quiz": "quiz",
        "example": "ping",
    }
    ids = [a["id"] for a in ACTIONS]
    assert len(ids) == len(set(ids))
    for plugin in env.router.plugins:
        if plugin.name in {"management", "multimodal"}:
            continue
        assert any(i == mapped[plugin.name] or i.startswith(mapped[plugin.name] + ".") for i in ids), (
            plugin.name
        )
    for action, fields in [
        ("group.add", {"group": "101\n#feature chat off"}),
        ("gpt.private", {"backend": "anything"}),
        ("gptlang.backend", {"backend": "ds\n#reset"}),
        ("group.add", {"group": "101", "command": "#reset"}),
    ]:
        with pytest.raises(ProfileError):
            render(action, fields)


async def test_profile_error_types_are_bounded_and_large_streams_rejected(env):
    async with client(env) as c:
        headers = await login(c)
        for body in (
            {
                "group_id": [],
                "user_id": "201",
                "operation": "upsert_base",
                "payload": {},
                "revision": 0,
                "operation_id": "bad-types",
            },
            {
                "group_id": "101",
                "user_id": "201",
                "operation": [],
                "payload": {},
                "revision": 0,
                "operation_id": "bad-types",
            },
        ):
            assert (await c.post("/api/profiles/mutate", json=body, headers=headers)).status_code == 400

        async def chunks():
            yield b'{"padding":"' + b"x" * 17000
            yield b'"}'

        assert (await c.post("/api/profiles/mutate", content=chunks(), headers=headers)).status_code == 413


async def test_sticker_notes_search_manual_revision_and_scope_permissions(env):
    e = env
    output = io.BytesIO()
    Image.new("RGB", (24, 24), "blue").save(output, format="PNG")
    with e.db.transaction() as conn:
        identifier = e.router.stickers._save(
            conn, "800:global", "测试图片", "开心", True, image=output.getvalue()
        )
        forbidden = e.router.stickers._save(
            conn, "800:group:999", "其他群图片", "开心", True, image=output.getvalue()
        )
    async with client(e) as c:
        assert (await c.get(f"/api/management/stickers/{identifier}")).status_code == 401
        headers = await login(c)
        detail = (await c.get(f"/api/management/stickers/{identifier}")).json()
        body = {
            "manual": {"meaning": "针对测试场景的人工备注", "use_cases": ["任务成功后庆祝"]},
            "auto_enabled": True,
            "revision": detail["revision"],
            "operation_id": "sticker-web-edit-1",
        }
        assert (
            await c.post(
                f"/api/management/stickers/{identifier}/annotation", json=body, headers={"Origin": ORIGIN}
            )
        ).status_code == 403
        saved = await c.post(f"/api/management/stickers/{identifier}/annotation", json=body, headers=headers)
        assert saved.status_code == 200
        assert (
            await c.post(f"/api/management/stickers/{identifier}/annotation", json=body, headers=headers)
        ).json() == saved.json()
        assert (
            await c.post(
                f"/api/management/stickers/{identifier}/annotation",
                json={**body, "operation_id": "sticker-web-edit-2"},
                headers=headers,
            )
        ).status_code == 409
        assert (await c.get("/api/management/stickers?query=人工备注")).json()["total"] == 1
        assert (await c.get(f"/api/management/stickers/{forbidden}")).status_code == 404
        assert (
            await c.post("/api/management/stickers/describe", json={"ids": [forbidden]}, headers=headers)
        ).status_code == 404
        assert (await c.post("/api/management/stickers/describe", json={}, headers=headers)).json()[
            "images"
        ] == 1
        assert (
            await c.post("/api/management/stickers/describe/pause", json={"paused": True}, headers=headers)
        ).status_code == 200
        assert (await c.get("/api/management/stickers")).json()["paused"] is True
        assert (
            await c.post(
                "/api/management/stickers/policy",
                json={"group_id": "101", "enabled": True, "level": "normal"},
                headers=headers,
            )
        ).status_code == 200
        assert (
            await c.post(
                "/api/management/stickers/policy",
                json={"group_id": "999", "enabled": True, "level": "normal"},
                headers=headers,
            )
        ).status_code == 403


async def test_sticker_gallery_paginates_and_diagnostics_hide_other_scopes(env):
    e = env
    with e.db.transaction() as conn:
        for i in range(45):
            conn.execute(
                "INSERT INTO sticker_assets(scope,digest,name,mood,image,size,manual,seen_at) VALUES(?,?,?,?,?,?,?,?)",
                ("800:global", f"synthetic-{i}", f"图{i}", "开心", b"synthetic", 9, 1, 1),
            )
        for i, scope in enumerate(("800:group:101", "800:group:999", "800:private:901")):
            conn.execute(
                "INSERT INTO sticker_auto_decisions(delivery_id,scope,at,status,reason) VALUES(?,?,1,'skipped','no_match')",
                (str(i), scope),
            )
    async with client(e) as c:
        await login(c)
        first = (await c.get("/api/management/stickers")).json()
        second = (await c.get("/api/management/stickers?offset=40")).json()
        assert first["total"] == 45 and len(first["items"]) == 40 and len(second["items"]) == 5
        assert not {item["id"] for item in first["items"]} & {item["id"] for item in second["items"]}
        assert len((await c.get("/api/management/stickers/diagnostics")).json()["items"]) == 1


def test_owner_change_cannot_reopen_prior_results_or_reuse_operation(env):
    key = "private-op-0001"
    args = {"feature": "chat", "enabled": True}
    env.store.submit(key, "feature", args)
    with env.db.transaction() as db:
        db.execute("UPDATE admin_jobs SET state='done',result='先前主人的资料' WHERE id=?", (key,))
    next_owner = ManagementStore(env.s.model_copy(update={"owner_qq": 901}), env.db)
    assert next_owner.recent() == []
    with pytest.raises(ProfileError) as exc:
        next_owner.job(key)
    assert exc.value.status == 404
    with pytest.raises(ProfileError) as exc:
        next_owner.submit(key, "feature", args)
    assert exc.value.status == 409
    assert env.store.job(key)["result"] == "先前主人的资料"
