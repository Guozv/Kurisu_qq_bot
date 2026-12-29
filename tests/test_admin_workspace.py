"""Structured console operations: real stores, synthetic accounts, no QQ messages."""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from apps.qqbot.router import Request
from packages.core.admin_management import process
from packages.core.admin_workspace import refresh_directory, workspace
from packages.core.profile_memory import ProfileError
from test_admin_management import client, login
from test_admin_management import env as env


def directory(e):
    store = workspace(e.router)
    store.cached(
        "groups", [{"id": str(n), "name": f"测试群 {n}", "member_count": 3} for n in (101, 102, 103)]
    )
    store.cached(
        "members:101",
        [
            {"id": "201", "name": "测试成员", "nickname": "成员甲", "card": "测试成员", "role": "member"},
            {"id": "202", "name": "成员乙", "role": "member"},
        ],
    )
    return store


async def run(e, action, params, identifier="workspace-test-job", confirmed=False):
    e.store.submit(identifier, action, params, confirmed)
    await process(e.router)
    return e.store.job(identifier)


async def test_directory_and_scope_require_authentication(env):
    directory(env)
    async with client(env) as c:
        paths = [
            "groups",
            "groups/101",
            "groups/101/members",
            "global",
            "tasks",
            "reminders",
            "events",
            "cs-directory",
            "artifacts/missing/image",
        ]
        for path in paths:
            assert (await c.get("/api/workspace/" + path)).status_code == 401
        await login(c)
        data = (await c.get("/api/workspace/groups")).json()
        assert [r["name"] for r in data["items"]] == ["测试群 101", "测试群 102", "测试群 103"]
        assert not data["items"][-1]["allowed"]
        for path in ["groups/999", "groups/103/members", "tasks?group=999"]:
            assert (await c.get("/api/workspace/" + path)).status_code == 403
        assert (await c.get("/api/workspace/groups/101/members?query=成员乙")).json()["items"][0][
            "id"
        ] == "202"


async def test_typed_jobs_csrf_idempotence_and_execution_scope(env):
    store = directory(env)
    env.router.handle = AsyncMock(
        side_effect=AssertionError("Structured operations must not use command routing")
    )
    body = {
        "id": "specific-group-op",
        "action": "ui.group.autoreply",
        "params": {"group": "101", "changes": {"enabled": True, "level": "low", "cooldown": 31}},
    }
    previous = store.group(102)["autoreply"]
    async with client(env) as c:
        headers = await login(c)
        assert (await c.post("/api/management/jobs", json=body)).status_code == 403
        assert (
            await c.post(
                "/api/management/jobs", json=body, headers={**headers, "Origin": "https://wrong.example"}
            )
        ).status_code == 403
        for _ in range(2):
            assert (await c.post("/api/management/jobs", json=body, headers=headers)).status_code == 200
        await process(env.router)
        result = (await c.get("/api/management/jobs/specific-group-op")).json()
        assert result["state"] == "done" and result["data"]["group_id"] == "101"
        assert result["data"]["workspace"]["autoreply"]["cooldown"] == 31
        assert store.group(102)["autoreply"] == previous
        assert len(env.store.recent()) == 1
        assert (
            await c.post(
                "/api/management/jobs",
                json={**body, "params": {"group": "102", "changes": {"enabled": False}}},
                headers=headers,
            )
        ).status_code == 409
    env.router.handle.assert_not_awaited()


async def test_execution_rechecks_revoked_group_and_model_choice(env):
    directory(env)
    env.store.submit(
        "revoked-group-op", "ui.group.subscription", {"group": "101", "service": "steam", "enabled": True}
    )
    env.router.set_group_access(101, False)
    await process(env.router)
    assert env.store.job("revoked-group-op")["data"]["status"] == 403
    login_state = SimpleNamespace(
        status=lambda: {"connected": True, "plan": "plus", "models": {"synthetic-model": "Synthetic model"}},
        select=Mock(),
    )
    env.router.chat.gpt_llm = SimpleNamespace(login=login_state, model="")
    result = await run(env, "ui.model.select", {"model": "missing"}, "missing-model-op")
    assert result["state"] == "failed" and result["data"]["status"] == 409
    login_state.select.assert_not_called()
    result = await run(env, "ui.model.select", {"model": "synthetic-model"}, "valid-model-op")
    assert result["state"] == "done"
    login_state.select.assert_called_once_with("synthetic-model")


async def test_directory_checks_qq_identity_and_retains_last_good_cache(env):
    store = directory(env)
    gateway = SimpleNamespace(call=AsyncMock(return_value={"user_id": 999}))
    env.router.group_history.napcat = gateway
    with pytest.raises(ProfileError, match="不匹配"):
        await refresh_directory(env.router, "groups")
    assert len(store.cache("groups")["items"]) == 3 and store.cache("groups")["error"]
    assert gateway.call.await_count == 1
    gateway.call.side_effect = [
        {"user_id": 800},
        [{"group_id": 103, "group_name": "新群", "member_count": 12}],
    ]
    await refresh_directory(env.router, "groups")
    assert store.cache("groups")["items"][0]["name"] == "新群"


async def test_allow_requires_fresh_joined_directory(env):
    store = directory(env)
    cached = env.db.get_state("admin_workspace", "800:groups")
    env.db.set_state("admin_workspace", "800:groups", {**cached, "at": time.time() - 1000})
    assert (await run(env, "ui.group.access", {"group": "103", "enabled": True}))["state"] == "failed"
    store.cached("groups", cached["items"])
    assert (await run(env, "ui.group.access", {"group": "103", "enabled": True}, "allowed-new-group"))[
        "state"
    ] == "done"
    assert 103 in env.router.groups


async def test_member_selection_and_learning_permissions(env):
    store = directory(env)
    result = await run(
        env, "ui.member.setting", {"group": "101", "user": "999", "setting": "reset_admin", "enabled": True}
    )
    assert result["state"] == "failed"
    result = await run(
        env,
        "ui.member.setting",
        {"group": "101", "user": "201", "setting": "profile_learning", "enabled": False},
        "pause-member-learning",
    )
    assert result["state"] == "done"
    assert store.members(101, "201")["items"][0]["learning"] is False
    assert env.profiles.member(101, 201)["bio"] == "喜欢 Python"


async def test_group_backfill_passes_only_selected_group(env):
    directory(env)
    env.router.tibo.backfill_today = AsyncMock(return_value={"state": "queued", "queued": 2, "groups": 1})
    with pytest.raises(ProfileError):
        env.store.submit("unconfirmed-backfill", "ui.group.backfill", {"group": "101"})
    result = await run(env, "ui.group.backfill", {"group": "101"}, confirmed=True)
    assert result["state"] == "done"
    env.router.tibo.backfill_today.assert_awaited_once_with(groups=[101])


async def test_query_preview_never_sends_to_qq_and_expired_preview_cannot_send(env, monkeypatch):
    directory(env)
    from packages.core.napcat import NapCatClient

    transport = AsyncMock(side_effect=AssertionError("No QQ sends during preview"))
    monkeypatch.setattr(NapCatClient, "call", transport)
    env.router.image_search.reply = AsyncMock(return_value="合成的图片查询结果")
    result = await run(env, "ui.query", {"kind": "image_search", "query": "测试", "group": "101"})
    assert result["state"] == "done" and result["data"]["text"] == "合成的图片查询结果"
    transport.assert_not_awaited()
    assert env.router.image_search.reply.await_args.args[0].key == "800:private:900"
    identifier = result["data"]["artifact_id"]
    with env.db.transaction() as conn:
        conn.execute("UPDATE admin_artifacts SET created_at=0 WHERE id=?", (identifier,))
    result = await run(
        env, "ui.artifact.send", {"artifact": identifier, "group": "101"}, "expired-preview", True
    )
    assert result["state"] == "failed" and result["data"]["status"] == 404
    transport.assert_not_awaited()


def test_task_read_model_scope_titles_search_and_pagination(env):
    store = directory(env)
    now = time.time()
    with env.db.transaction() as conn:
        for index in range(65):
            conn.execute(
                "INSERT INTO bili_jobs(request_key,scope,bot_id,user_id,target_kind,target_id,source,bvid,created_at,updated_at,deadline) VALUES(?, '800:group:101',800,201,'group',101,'synthetic',?,?,?,?)",
                (f"synthetic-{index}", f"BV-synthetic-{index:03}", now + index, now, now + 3600),
            )
        conn.execute(
            "INSERT INTO bili_jobs(request_key,scope,bot_id,user_id,target_kind,target_id,source,created_at,updated_at,deadline) VALUES('other-group','800:group:102',800,202,'group',102,'synthetic',?,?,?)",
            (now, now, now + 3600),
        )
    first, second = store.tasks(101), store.tasks(101, offset=50)
    assert first["total"] == 65 and len(first["items"]) == 50 and len(second["items"]) == 15
    assert not {r["id"] for r in first["items"]} & {r["id"] for r in second["items"]}
    assert len(store.tasks(101, query="synthetic-064")["items"]) == 1
    assert store.tasks(0)["items"] == [] and store.tasks(102)["total"] == 1


async def test_task_cancel_cannot_cross_selected_group(env):
    store = directory(env)
    task = env.router.bili.submit(
        Request(800, 201, "group", 101, "", message_id="synthetic-task"), "BV1xx411c7mD"
    )
    result = await run(
        env, "ui.task.cancel", {"group": "102", "provider": "bili", "task": str(task)}, confirmed=True
    )
    assert result["state"] == "failed" and env.router.bili.get(task)["state"] == "queued"
    result = await run(
        env,
        "ui.task.cancel",
        {"group": "101", "provider": "bili", "task": str(task)},
        "cancel-own-group",
        True,
    )
    assert result["state"] == "done" and store.tasks(101)["items"][0]["state"] == "cancelled"


async def test_beijing_reminder_roundtrip_and_stale_revision(env):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    store = directory(env)
    params = {"title": "合成提醒", "due": "2035-01-02T09:30", "offsets": [1440, 60, 0]}
    result = await run(env, "ui.reminder.save", params)
    assert result["state"] == "done", result
    item = store.reminders()["items"][0]
    assert (
        datetime.fromtimestamp(item["due_at"], ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
        == "2035-01-02 09:30"
    )
    params.update(reminder=item["id"], revision=item["revision"], title="已修改")
    assert (await run(env, "ui.reminder.save", params, "edit-reminder-once"))["state"] == "done"
    assert (await run(env, "ui.reminder.save", params, "edit-stale-reminder"))["state"] == "failed"
    assert store.reminders()["items"][0]["title"] == "已修改"


def test_subscription_names_come_from_saved_match_data(env):
    store = directory(env)
    env.db.set_state(
        "cs",
        "chat_schedule",
        {
            "matches": [
                {
                    "event_id": 12,
                    "event_name": "测试大赛",
                    "team_ids": [34, 35],
                    "teams": ["测试战队甲", "测试战队乙"],
                }
            ]
        },
    )
    env.router.cs.subscribe(101, "event", 12)
    env.router.cs.subscribe(101, "team", 34)
    assert {r["name"] for r in store.subscriptions(101)["cs"]} == {"测试大赛", "测试战队甲"}
    assert len(store.cs_directory()["teams"]) == 2


async def test_bridge_toggle_preserves_owner_model_and_explains_private_routing(env):
    store = directory(env)
    env.router.chat.backends.set_private("gpt")
    before = store.global_view()["backend"]
    for enabled in (True, False):
        result = await run(env, "ui.web.enabled", {"enabled": enabled}, f"toggle-bridge-{enabled}")
        assert result["state"] == "done"
        assert "网页桥接" in result["result"] and "个人助手" in result["result"]
        assert store.global_view()["web"]["items"]["enabled"] is enabled
        assert store.global_view()["backend"] == before


async def test_web_requests_keep_metadata_only_and_require_owned_selection(env):
    directory(env)
    env.router.web._request = AsyncMock(return_value={"status": "completed", "reply": "synthetic-reply"})
    await env.router.web.send("synthetic-private-prompt", "synthetic-request")
    items = workspace(env.router).global_view()["web_requests"]
    assert items[0]["id"] == "synthetic-request"
    assert "private-prompt" not in json.dumps(items) and "synthetic-reply" not in json.dumps(items)
    assert (await run(env, "ui.web.result", {"request": "synthetic-request"}))["data"][
        "text"
    ] == "synthetic-reply"
    assert (await run(env, "ui.web.result", {"request": "not-owned"}, "missing-web-result"))[
        "state"
    ] == "failed"


@pytest.mark.parametrize(
    "params",
    [
        {"group": "101", "service": [], "enabled": True},
        {"group": "101", "service": "steam", "enabled": "on"},
        {"group": "101", "service": "steam", "enabled": True, "extra": 1},
    ],
)
def test_malformed_mutations_rejected_before_queue(env, params):
    with pytest.raises(ProfileError):
        env.store.submit("malformed-job", "ui.group.subscription", params)


async def test_dedicated_egress_blocks_bridge_actions_even_if_cached_enabled(env):
    store = directory(env)
    store.cached("web", {"enabled": True, "status": "ready"})
    env.db.set_state("ai_egress", "policy", {"verified": True, "paused": False})
    assert store.global_view()["web"]["items"] == {"blocked": True, "enabled": False}
    env.router.web._request = AsyncMock()
    for index, (action, params) in enumerate(
        [("ui.web.enabled", {"enabled": True}), ("ui.web.new", {}), ("ui.web.status", {})]
    ):
        result = await run(env, action, params, f"blocked-web-{index}", confirmed=action == "ui.web.new")
        assert result["state"] == "failed" and "专用线路" in result["result"]
    env.router.web._request.assert_not_awaited()
