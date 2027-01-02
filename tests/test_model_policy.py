"""Real policy store, synthetic providers and the built authenticated console."""

from __future__ import annotations

from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from packages.core.chat import ConversationScope
from packages.core.model_center import changes, pins, probes, runtime
from packages.core.model_center.qoder import QoderError
from packages.core.model_center.routing import dashboard
from packages.core.profile_memory import ProfileError
from packages.core.llm import LLMUnavailable
from test_console_system import (
    console_app,
    console_page,
    env as env,
    login,
    ORIGIN,
    run_job,
    system as system,
    visit,
)
from test_model_center import lookup


def setup_models(e):
    e.s.llm_base_url = "https://models.invalid/v1"
    e.s.llm_model = "ds-a"
    e.s.llm_summary_model = "summary"
    e.s.hybrid_enabled = True
    e.s.local_llm_model = "local-1"
    e.db.set_state(
        "model_catalog",
        "800:qoder_cn",
        dict(at=100, models=[dict(id="cloud", vision=True), dict(id="other")]),
    )
    e.db.set_state("hybrid", "800:runtime", {"available": True, "configured": True, "model": "local-1"})
    e.db.set_state("features", "gpt", True)
    e.router.llm = SimpleNamespace(
        configured=True,
        complete=AsyncMock(return_value="ds"),
        complete_message=AsyncMock(return_value={"content": "ds"}),
    )
    e.router.chat.llm = e.router.llm
    e.router.chat.gpt_llm = SimpleNamespace(
        configured=True,
        model="local-test",
        complete=AsyncMock(return_value="gpt"),
        complete_message=AsyncMock(return_value={"content": "gpt"}),
    )
    e.router.models.qoder = SimpleNamespace(
        configured=True,
        complete=AsyncMock(return_value="cloud"),
        complete_message=AsyncMock(return_value={"content": "OK"}),
    )
    return e.router.models


def revision(e):
    return dashboard(e.s, e.db)["revision"]


def new(e, task="chat.direct", scopes=("group:101",), provider="gpt", **kwargs):
    return dict(
        task=task,
        scopes=list(scopes),
        revision=revision(e),
        policy={"provider": provider, **kwargs} if provider else None,
    )


def apply(e, data, op="change-op"):
    return changes.update(e.s, e.db, changes.APPLY, data, op)["data"]["revision"]


def limits(e, daily=10, hourly=5):
    return changes.update(
        e.s,
        e.db,
        changes.LIMITS,
        dict(revision=revision(e), daily=daily, hourly=hourly),
        f"limits-{daily}-{hourly}",
    )


def test_real_preview_batch_inheritance_conflict_and_reversal(system):
    e = system
    setup_models(e)
    params = new(e, scopes=("group:101", "group:102"), effort="high")
    view = changes.preview(e.s, e.db, params)
    assert view["affected"] == 2
    assert all("DeepSeek" in x["before"] and "high" in x["after"] for x in view["changes"])
    assert revision(e) == params["revision"]
    rev = apply(e, params)
    assert apply(e, params) == rev
    assert e.router.chat.backends.group_override(101) == "gpt"
    assert e.router.chat.backends.private_override() is None
    with pytest.raises(ProfileError) as raised:
        apply(e, params, "stale-op")
    assert raised.value.status == 409
    assert lookup(dashboard(e.s, e.db), "chat.direct")["overrides"] == 2
    assert lookup(dashboard(e.s, e.db, "group:102"), "chat.direct")["effort"] == "high"
    undo = dict(restore=rev, revision=revision(e))
    assert changes.preview(e.s, e.db, undo)["affected"] == 2
    apply(e, undo, "undo-op")
    assert e.router.chat.backends.group_override(101) is None
    assert e.router.chat.backends.group_override(102) is None
    assert not dashboard(e.s, e.db)["history"][1]["revertible"]
    with pytest.raises(ProfileError):
        apply(e, {**undo, "revision": revision(e)}, "undo-again")


@pytest.mark.parametrize(
    "bad",
    [
        {"scopes": ["group:101", "group:103"]},
        {"scopes": ["rule:x"]},
        {"scopes": ["private"]},
        {"scopes": ["global", "group:101"]},
        {"task": "private.agent", "scopes": ["private"], "policy": {"provider": "deepseek"}},
        {"policy": {"provider": "qoder_cn", "model": "cloud"}},
        {"policy": {"provider": "gpt", "model": "missing"}},
        {"policy": {"provider": "gpt", "seconds": False}},
        {"policy": {"provider": "gpt", "seconds": 350}},
        {"policy": {"provider": "deepseek", "effort": "high"}},
        {"policy": {"provider": "gpt", "output_limit": 10}},
        {"policy": {"provider": "deepseek", "model": "sk-REDACTED"}},
        {
            "policy": {
                "provider": "gpt",
                "fallback": "backup",
                "backup_provider": "gpt",
                "backup_model": "local-test",
            }
        },
        {"policy": {"provider": "qwen", "model": "local-1"}},
        {"task": "chat.tools"},
    ],
)
def test_incompatible_changes_are_atomic(system, bad):
    setup_models(system)
    data = {**new(system), **bad}
    with pytest.raises(ProfileError):
        apply(system, data)
    with closing(system.db.connect()) as c:
        assert pins.freeze(c, 800) == 0 and not c.execute("SELECT 1 FROM model_routes").fetchone()


def test_group_legacy_write_and_revoke(system):
    e = system
    setup_models(e)
    apply(e, new(e, task="chat.direct"))
    apply(e, new(e, task="link.summary"), "second-op")
    e.router.chat.backends.set_group(101, None)
    assert e.router.chat.backends.group_override(101) is None
    assert lookup(dashboard(e.s, e.db, "group:101"), "link.summary")["explicit"]
    e.router.set_group_access(101, False)
    with closing(e.db.connect()) as c:
        assert not c.execute("SELECT 1 FROM model_routes WHERE scope='group:101'").fetchone()


def test_autonomy_ignores_legacy_default_while_enabled(system):
    e = system
    setup_models(e)
    e.router.chat.backends.set_private("deepseek")
    e.db.set_state("agent_autonomous", "800:private:900", dict(enabled=True))
    assert e.router.chat.backends.resolve(ConversationScope(800, "private", 900)) == "gpt"
    assert e.workspace.global_view()["backend"]["private_effective"] == "gpt"
    assert lookup(dashboard(e.s, e.db, "private"), "private.chat")["status"] == "disabled"
    e.db.set_state("agent_autonomous", "800:private:900", dict(enabled=False))
    assert e.router.chat.backends.resolve(ConversationScope(800, "private", 900)) == "deepseek"


async def test_pinned_multistep_and_oneshot_with_cached_turn(system):
    e = system
    rt = setup_models(e)
    rev = apply(e, new(e, model="local-test", effort="max"))
    with rt.activate(new_turn=True):
        assert pins.current() == rev
        client = runtime.bind(e.router.llm, "chat.direct", gid=101)
        assert await client.complete([]) == "gpt"
        assert e.router.chat.gpt_llm.complete.call_args.kwargs == dict(
            model="local-test", reasoning_effort="max"
        )
        apply(e, new(e, provider=None), "reset-op")
        assert await client.complete([]) == "gpt"
        assert await runtime.bind(e.router.llm, "chat.direct", gid=102).complete([]) == "ds"
        with runtime.once("deepseek"):
            assert await client.complete([]) == "ds"
    assert pins.current() is None
    with rt.activate(new_turn=True):
        assert await client.complete([]) == "ds"
        with pins.pinned(rev):
            assert await client.complete([]) == "gpt"
    assert not rt.qoder.complete.called


async def test_pinned_route_does_not_survive_revocation_or_secondary_egress(system):
    e = system
    rt = setup_models(e)
    limits(e)
    apply(
        e,
        new(
            e,
            task="link.read",
            scopes=("global",),
            provider="qoder_cn",
            model="cloud",
            fallback="backup",
            backup_provider="deepseek",
        ),
    )
    with rt.activate(new_turn=True):
        client = runtime.bind(e.router.llm, "link.read", gid=101)
        with pytest.raises(runtime.Denied):
            await client.complete([{"role": "user", "content": "password: very_sensitive"}])
        assert not rt.qoder.complete.called
        e.db.set_state("access", "groups", [102])
        with pytest.raises(runtime.Denied):
            await client.complete([])
        assert not e.router.llm.complete.called
        assert not rt.qoder.complete.called


@pytest.mark.parametrize(
    "failure",
    [
        QoderError("auth_error"),
        QoderError("rate_limit"),
        QoderError("context_limit"),
        TimeoutError(),
        LLMUnavailable("offline"),
    ],
)
async def test_fallback_once_and_usage_no_content(system, failure):
    e = system
    rt = setup_models(e)
    limits(e)
    apply(
        e,
        new(
            e,
            task="link.read",
            scopes=("global",),
            provider="qoder_cn",
            model="cloud",
            fallback="backup",
            backup_provider="deepseek",
        ),
    )
    rt.qoder.complete.side_effect = failure
    with rt.activate(new_turn=True):
        client = runtime.bind(e.router.llm, "link.read", gid=101)
        assert await client.complete([{"role": "user", "content": "no-retention"}]) == "ds"
        assert (client.used_provider, client.used_model) == ("deepseek", "ds-a")
    assert rt.qoder.complete.await_count == e.router.llm.complete.await_count == 1
    with closing(e.db.connect()) as c:
        rows = c.execute(
            "SELECT provider,model,outcome,fallback,switched FROM model_calls ORDER BY rowid"
        ).fetchall()
        assert len(rows) == 2 and tuple(rows[1]) == ("deepseek", "ds-a", "ok", 1, 1)
        assert not c.execute("SELECT 1 FROM model_reservations WHERE active_until>0").fetchone()


async def test_paid_probe_limits_text_and_malformed_quota(system):
    e = system
    rt = setup_models(e)
    params = dict(provider="qoder_cn", model="cloud", capability="text")
    with pytest.raises(ProfileError):
        await probes.probe(e.router, params)
    assert not rt.qoder.complete_message.called
    limits(e, 1, 1)
    result = await probes.probe(e.router, params)
    assert result["data"]["verified"] and rt.qoder.complete_message.await_count == 1
    with pytest.raises(ProfileError):
        await probes.probe(e.router, params)
    assert rt.qoder.complete_message.await_count == 1
    assert lookup(dashboard(e.s, e.db), "chat.direct")["provider"] == "deepseek"


def test_management_requires_owner_permissions_and_positive_confirmation(system):
    e = system
    setup_models(e)
    params = new(e)
    jobs = "/console/api/management/jobs"
    payload = dict(id="model-one", action=changes.APPLY, params=params, confirmed=True)
    for modules, code in [({"system"}, 403), ({"groups"}, 403), ({"system", "groups"}, 200)]:
        with TestClient(console_app(e, write=modules), base_url=ORIGIN) as c:
            heads = login(c)
            assert (
                c.post("/console/api/workspace/models/preview", json=params, headers=heads).status_code == 200
            )
            assert c.post(jobs, json=payload, headers=heads).status_code == code
            if code == 200:
                assert (
                    c.post(
                        jobs, json={**payload, "id": "unapproved-op", "confirmed": False}, headers=heads
                    ).status_code
                    == 409
                )
    assert not e.router.models.qoder.complete.called


@pytest.mark.parametrize("width", [390, 1360])
def test_browser_updates_model_once(system, width):
    e = system
    setup_models(e)
    expect = pytest.importorskip("playwright.sync_api").expect
    with console_page(e, width, write={"system", "groups"}) as page:
        visit(page, "models")
        page.get_by_role("button", name="直接回复", exact=True).click()
        page.get_by_role("button", name="配置路由").click()
        edit = page.get_by_role("dialog", name="配置路由 · 直接回复")
        edit.get_by_label("提供方", exact=True).select_option("gpt")
        edit.get_by_label("型号", exact=True).select_option("local-test")
        edit.get_by_label("推理强度", exact=True).select_option("high")
        edit.get_by_role("button", name="预览变更").click()
        modal = page.get_by_role("dialog", name="确认模型变更")
        expect(modal.get_by_text("测试群 101")).to_be_visible()
        assert not e.store.recent()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        body = run_job(e, page, "ui.model.apply", modal.get_by_role("button", name="确认应用").click)
        assert body["confirmed"] and body["params"]["policy"]["model"] == "local-test"
        expect(modal).to_have_count(0)
        if width == 390:
            page.keyboard.press("Escape")
        page.get_by_role("button", name="变更记录").click()
        page.get_by_role("button", name="预览回退").click()
        run_job(e, page, "ui.model.apply", modal.get_by_role("button", name="确认应用").click)
        assert len(e.store.recent()) == 2
        assert e.router.chat.backends.default() == "deepseek"


@pytest.mark.parametrize("provider", ["gpt", "qoder_cn"])
async def test_real_group_transport_uses_expected_provider_and_model(tmp_path, provider):
    from test_gpt_chat_backend import _setup_router, _completed_sse
    from apps.qqbot.router import Request
    from packages.core.admin_workspace import workspace
    import httpx
    import json
    from packages.core.model_center.qoder import QoderClient

    e = _setup_router(tmp_path, gpt_sse=[_completed_sse("按设置回答。"), _completed_sse("临时回答。")])
    e.s = e.settings
    status = e.router.chat.gpt_llm.login.status()
    workspace(e.router).cached(
        "models", dict(connected=True, selected=status["model"], models=[{"id": m} for m in status["models"]])
    )
    actual = []

    def capture(request):
        actual.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"finish_reason": "stop", "message": {"role": "assistant", "content": "按设置回答。"}}
                ]
            },
        )

    key = tmp_path / "secretfile"
    key.write_text("synthetic-service-test-key")
    key.chmod(0o600)
    e.router.models.qoder = QoderClient(key, transport=httpx.MockTransport(capture))
    e.db.set_state("features", "refine", False)
    if provider == "qoder_cn":
        limits(e)
        e.db.set_state("model_catalog", "800:qoder_cn", dict(at=100, models=[{"id": "Cloud"}]))
        e.db.set_state("model_probes", "800:qoder_cn", {"Cloud": {"tools": True, "text": True}})
        data = new(e, provider=provider, model="Cloud")
    else:
        data = new(e, provider=provider, model="gpt-6.3-mini", effort="low")
    apply(e, data)
    ans = await e.router.handle(
        Request(800, 201, "group", 101, "介绍下你自己", addressed=True, message_id="1")
    )
    assert ans == "按设置回答。"
    assert not e.ds_requests
    if provider == "qoder_cn":
        assert len(actual) == 1 and not e.gpt_requests
        assert actual[0]["model"] == "Cloud" and "tools" in actual[0] and "max_tokens" not in actual[0]
    else:
        assert e.gpt_requests[0]["model"] == "gpt-6.3-mini"
        assert e.gpt_requests[0]["reasoning"] == {"effort": "low"} and not actual
    await e.router.handle(Request(800, 201, "group", 101, "#gpt 单独写一句", addressed=True, message_id="2"))
    assert e.gpt_requests[-1]["model"] == status["model"]
    assert len(actual) == int(provider == "qoder_cn")


def test_limit_changes_and_usage_share_console_authentication(system):
    from packages.core.admin_management import process
    import asyncio

    e = system
    path = "/console/api/workspace/models/"
    with TestClient(console_app(e, write={"system"}), base_url=ORIGIN) as client:
        for item in ("usage", "limits"):
            assert client.get(path + item).status_code == 401
        headers = login(client)
        limits = client.get(path + "limits").json()
        assert limits["qoder"]["active"] == 0
        params = dict(revision=limits["revision"], kind="agent", limit=16, per_run=4, warn=12)
        body = dict(id="quota-endpoint", action="ui.model.limits", params=params, confirmed=True)
        jobs = "/console/api/management/jobs"
        assert client.post(jobs, json=body, headers=headers).status_code == 200
        asyncio.run(process(e.router))
        assert e.store.job("quota-endpoint")["state"] == "done"
        now = client.get(path + "limits").json()
        assert now["agent"]["limit"] == 16
        assert now["revision"] != limits["revision"]
        data = client.get(path + "usage?scope=group:101&days=30").json()
        assert data["total"]["calls"] == 0
        assert client.get(path + "usage?scope=group:103").status_code == 403
        guarded = dict(revision=now["revision"], kind="relay", gpt_daily_limit=6, gpt_hourly_limit=3)
        assert (
            client.post(
                jobs, json={**body, "id": "unrelated-quota", "params": guarded}, headers=headers
            ).status_code
            == 403
        )
