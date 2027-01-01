"""Closed-loop tests. All local/remote inference, QQ and admin accounts are synthetic."""

import asyncio
import json
from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr

import test_admin_management as admin
import test_autoreply as original_chat
import test_group_context_history as archives
import test_profile_memory as profiles
import test_sticker_notes as stickers
import test_url_auto_summary as urls
from apps.qqbot.router import Request
from packages.core.admin_management import process
from packages.core.admin_workspace import workspace
from packages.core.autoreply import should_auto_reply
from packages.core.chat import ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.hybrid import AuxiliaryModelRouter, BUDGET, LocalCall, Revoked
from packages.core.hybrid_state import HybridStore, ZONE
from packages.core.profile_memory import ProfileError

KEY = "synthetic-local-only-value"


def reply(data, **fields):
    return httpx.Response(
        200,
        json={
            "choices": [
                {
                    "message": {"content": data if isinstance(data, str) else json.dumps(data)},
                    "finish_reason": "stop",
                    **fields,
                }
            ],
            "usage": {"prompt_tokens": 42, "completion_tokens": 2},
        },
    )


def attach(s, db, handler, aux=None):
    s.hybrid_enabled = True
    s.local_llm_model = "Qwen-test"
    s.local_llm_base_url = "https://aux.example/v1"
    s.local_llm_api_key = SecretStr(KEY)
    if aux is None:
        aux = AuxiliaryModelRouter(s, db)
    aux.local = type(aux.local)(s, httpx.MockTransport(handler))
    aux.store.update(101, {"mode": "hybrid"})
    return aux


@pytest.fixture
def env(tmp_path):
    s = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900, allowed_groups="101,102")
    db = Database(s.database_path)
    clock = [datetime(2026, 12, 1, 23, 59, 50, tzinfo=ZONE).timestamp()]
    requests = []
    replies = []

    async def handler(req):
        requests.append(req)
        item = replies.pop(0) if replies else reply("OK")
        if isinstance(item, Exception):
            raise item
        if callable(item):
            return await item()
        return item

    router = attach(
        s, db, handler, AuxiliaryModelRouter(s, db, clock=lambda: clock[0], mono=lambda: clock[0])
    )
    fallback = AsyncMock(return_value="cloud")

    async def run(gid=101, task="judge", allowed=lambda: True, backend="deepseek", content="hello"):
        return await router.run(
            gid,
            task,
            fallback,
            lambda p: LocalCall(
                "unit", {"latest": p.required(content)}, 16, lambda text: text if text == "OK" else None
            ),
            allowed,
            backend=backend,
        )

    return SimpleNamespace(
        s=s,
        db=db,
        aux=router,
        st=router.store,
        requests=requests,
        responses=replies,
        cloud=fallback,
        now=clock,
        run=run,
    )


async def test_gates_and_probes_do_not_expose_credentials(env):
    e = env
    s = e.s
    assert e.st.group(102)["mode"] == "original"
    assert (await e.run(102)) == "cloud"
    assert (await e.run(task="learning")) == "cloud"
    s.hybrid_enabled = False
    assert await e.run() == "cloud"
    s.hybrid_enabled = True
    e.st.set_enabled(False)
    assert await e.run() == "cloud"
    e.st.set_enabled(True)
    e.st.update(101, {"judge": False})
    assert await e.run() == "cloud"
    e.st.update(101, {"judge": True})
    assert not e.requests
    assert await e.run() == "OK"
    assert len(e.requests) == 1
    r = e.requests[0]
    assert str(r.url) == "https://aux.example/v1/chat/completions"
    assert r.headers["Authorization"] == "Bearer " + KEY
    assert set(json.loads(r.content)) == {"model", "max_tokens", "temperature", "stream", "messages"}
    assert json.loads(r.content)["model"] == s.local_llm_model
    e.responses.append(httpx.Response(200, json={"data": [{"id": s.local_llm_model}]}))
    assert await e.aux.probe() == ""
    assert e.requests[-1].url.path == "/v1/models"
    assert await e.aux.probe(True) == ""
    assert len(e.requests) == 3
    assert HybridStore(s, e.db).group(101)["tasks"]["judge"]
    assert KEY not in repr(s) and KEY not in s.model_dump_json()
    await e.aux.close()
    assert e.aux.local.client is None
    with closing(e.db.connect()) as conn:
        assert KEY not in str([tuple(row) for row in conn.execute("SELECT * FROM state")])


async def test_bounded_foreground_wait_and_background_yield(env, monkeypatch):
    from packages.core.qwen_slots import WAIT_LIMIT
    monkeypatch.setitem(WAIT_LIMIT, "judge", .04)
    e = env
    started, finish = asyncio.Event(), asyncio.Event()
    e.st.update(101, {"memory": True})
    e.st.update(102, {"mode": "hybrid"})

    async def blocked():
        started.set()
        await finish.wait()
        return reply("OK")

    e.responses.append(blocked)
    worker = asyncio.create_task(e.run(task="memory"))
    await asyncio.wait_for(started.wait(), 1)
    assert await asyncio.wait_for(e.run(102), 0.5) == "cloud"
    assert await e.aux.probe() == "busy"
    finish.set()
    assert await worker == "OK"
    assert await e.run(task="memory") == "cloud"
    e.now[0] += 6
    assert await e.run(task="memory") == "OK"
    e.aux.flush()
    assert len(e.requests) == 2
    assert e.st.view()["total"]["reasons"] == {"queue_timeout": 1, "foreground": 1}


@pytest.mark.parametrize("status,reason", [(401, "auth"), (403, "auth"), (404, "model"), (429, "rate_limit")])
async def test_failure_pause_and_recovery(env, status, reason):
    e = env
    e.responses.append(httpx.Response(status, text=KEY))
    assert await e.run() == "cloud"
    assert e.aux.last_error == reason
    e.now[0] += 4
    assert await e.run() == "cloud"
    assert len(e.requests) == 1
    e.now[0] += 60
    if status != 429:
        assert await e.run() == "cloud"
        assert len(e.requests) == 1
        e.aux.resume()
    assert await e.run() == "OK"
    assert len(e.requests) == 2
    assert KEY not in repr(e.aux.snapshot())


async def test_outage_half_open_single_request_timeout_stats_midnight(env, monkeypatch):
    e = env
    monkeypatch.setitem(BUDGET, "judge", 0.03)
    e.responses.extend([httpx.Response(530), httpx.ConnectError("offline"), lambda: asyncio.sleep(0.2)])
    for _ in range(3):
        assert await e.run(backend="gpt") == "cloud"
    assert not e.aux.active
    assert await e.run() == "cloud"
    assert len(e.requests) == 3
    e.now[0] += 61
    assert await e.run() == "OK"
    await e.aux.close()
    stats = HybridStore(e.s, e.db, clock=lambda: e.now[0]).view(101)
    assert stats["today"]["attempts"] == 1
    assert stats["total"]["attempts"] == 4
    assert stats["total"]["failed"] == 3
    assert stats["total"]["input"] == 42
    assert stats["total"]["gpt"] == 3 and stats["total"]["deepseek"] == 1
    assert stats["total"]["tasks"]["judge"] == {"success": 1, "total": 5}
    assert stats["total"]["p95_ms"] is not None
    e.now[0] += timedelta(days=31).total_seconds()
    assert await e.run() == "OK"
    e.st.flush()
    assert len(e.db.get_state("hybrid_stats", e.st.key(101))["days"]) == 1
    assert e.st.view()["total"]["attempts"] == 5


async def test_no_replay_after_revoke_reset_or_cancel(env):
    e = env

    async def revoked():
        e.db.set_state("group_member_reset", "800:group:101:201", {"at": 10})
        return httpx.Response(503)

    e.responses.append(revoked)
    with pytest.raises(Revoked):
        await e.run()
    started = asyncio.Event()

    async def blocked():
        started.set()
        await asyncio.Event().wait()

    e.responses.append(blocked)
    running = asyncio.create_task(e.run())
    await asyncio.wait_for(started.wait(), 1)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert not e.aux.active
    e.cloud.assert_not_awaited()


@pytest.mark.parametrize("redact", [True, False])
async def test_judge_text_policy_gpt_writes_reply_and_private_stays_original(tmp_path, redact):
    history = (
        {
            "message_id": "555",
            "speaker_id": 201,
            "speaker_name": "小明",
            "text": "小明提到链接:https://example.org/?token=privatevalue 还有 abc@example.org 和 13812345678",
        },
    )
    r, db, _ = original_chat._make_router(
        tmp_path, gpt_complete=lambda *a, **kw: "这题要注意边界。", history_messages=history
    )
    requests = []

    def handler(req):
        requests.append(req.content.decode())
        return reply("REPLY")

    attach(r.settings, db, handler, r.hybrid)
    if redact:
        r.hybrid.store.update(101, {"redact_text": True})
    r.autoreply.set_enabled(101, True)
    r.chat.backends.set_group(101, "gpt")
    req = Request(
        800, 202, "group", 101, "小明，这道题我也卡住了", addressed=False, nickname="阿强", message_id=333
    )
    sent = AsyncMock(return_value={"message_id": 7001})
    report = await r.handle(req, send=sent)
    assert report.state == "sent"
    assert sent.await_count == 1 and "边界" in sent.await_args.args[0].extract_plain_text()
    assert r.chat.gpt_llm.complete.await_count == 0
    assert r.chat.gpt_llm.complete_message.await_count == 1
    assert len(requests) == 1
    for secret in ("阿强", "privatevalue", "555", "333"):
        assert secret not in requests[0]
    for ordinary in ("小明", "abc@example.org", "13812345678"):
        assert (ordinary in requests[0]) is (not redact)
    r.chat.backends.set_private("gpt")
    await r.handle(Request(800, 900, "private", 900, "主人的私聊", message_id=444))
    await r.handle(Request(800, 202, "group", 101, "直接提问", message_id=445))
    assert len(requests) == 1


@pytest.mark.parametrize("output,cloud", [("SKIP", 0), ("这不确定", 1), ("REPLY later", 1)])
async def test_judge_valid_skip_invalid_and_multimodal(tmp_path, output, cloud):
    r, db, _ = original_chat._make_router(tmp_path, gpt_complete=lambda *a, **k: "SKIP")
    calls = []
    attach(r.settings, db, lambda req: calls.append(req) or reply(output), r.hybrid)
    r.autoreply.set_enabled(101, True)
    r.chat.backends.set_group(101, "gpt")
    req = Request(800, 201, "group", 101, "说起来今天也挺热的", addressed=False, message_id=1)
    assert await r.handle(req) is None
    assert r.chat.gpt_llm.complete.await_count == cloud
    assert not await should_auto_reply(
        r.chat,
        ConversationScope(800, "group", 101),
        req,
        hybrid=r.hybrid,
        allowed=lambda: True,
        images=({"type": "image_url", "image_url": {"url": "synthetic"}},),
    )
    assert len(calls) == 1
    assert r.chat.gpt_llm.complete.await_count == cloud + 1


@pytest.mark.parametrize("bad", [False, True])
async def test_url_once_and_deepseek_fallback(tmp_path, bad):
    e = urls.env.__wrapped__(tmp_path)
    calls = []
    attach(
        e.s,
        e.db,
        lambda req: calls.append(req) or reply("invalid" if bad else urls._ds_response(title="来自本地")),
        e.router.hybrid,
    )
    req = Request(800, 201, "group", 101, "https://example.org/post", addressed=False, message_id=1)
    sent = AsyncMock(return_value={"message_id": 712})
    assert (await e.router.handle(req, send=sent)).state == "sent"
    assert sent.await_count == 1 and len(calls) == 1
    assert e.llm.complete.await_count == int(bad)
    assert ("来自本地" in sent.await_args.args[0].extract_plain_text()) is not bad
    assert not e.gpt_llm.complete.await_count


@pytest.mark.parametrize("asset,cloud,selected", [(1, 0, True), (None, 0, False), (99999, 1, True)])
async def test_sticker_only_text_and_valid_local_ids(tmp_path, asset, cloud, selected):
    e = stickers.env.__wrapped__(tmp_path)
    calls = []
    e.service.auto.hybrid = attach(e.s, e.db, lambda req: calls.append(req) or reply({"asset_id": asset}))
    stickers.add(e, "blue", ready=False)
    identifier = stickers.add(e)
    stickers.decision(e, identifier)
    item = await e.service.auto.choose(stickers.request(), "太好啦", 1, {})
    assert bool(item) == selected
    assert not item or item.asset_id == identifier
    assert e.llm.complete.await_count == cloud and len(calls) == 1
    data = json.loads(json.loads(calls[0].content)["messages"][1]["content"])
    assert data["candidates"][0]["id"] == 1 and "image" not in data["candidates"][0]


def memory_result(summary):
    return {"segment_summary": summary, "rolling_summary": summary, "long_term_memories": []}


async def test_archive_two_calls_anonymous_rollback_and_evidence(tmp_path):
    e = archives.env.__wrapped__(tmp_path)
    prompts = []

    def handler(req):
        payload = json.loads(json.loads(req.content)["messages"][1]["content"])
        prompts.append(payload)
        return reply(
            {
                **memory_result("讨论出游"),
                "long_term_memories": [
                    {
                        "topic": "出游",
                        "summary": "周五出游",
                        "category": "event",
                        "participants": ["群友1"],
                        "evidence_seqs": [1 if len(prompts) < 3 else 999],
                    }
                ],
            }
        )

    e.archive.hybrid = attach(e.s, e.db, handler)
    e.archive.hybrid.store.update(101, {"memory": True})
    for i in range(50):
        archives._offer(e, i + 1, "阿明和大家周五出游", name="阿明", at=e.now[0] - 200 + i)
    await e.archive.tick()
    assert "出游" in e.archive.get_summary(101)
    assert e.store.list_items(101)["items"][0]["participants"] == ["阿明"]
    assert not e.llm.complete.await_count
    e.now[0] += 135
    for i in range(10):
        archives._offer(e, i + 51, "大家谈论聚餐", name="阿明", at=e.now[0] - 100 + i)
    e.llm.complete.return_value = json.dumps(memory_result("周五聚餐"))
    await e.archive.tick()
    assert len(prompts) == 3 and prompts[1]["recent_segments"] == [] and prompts[2]["recent_segments"]
    assert "阿明" not in repr(prompts)
    assert "聚餐" in e.archive.get_summary(101)
    e.llm.complete.assert_awaited_once()
    e.archive.reset_member(101, 201)
    assert not e.archive.get_summary(101) and not e.store.has_memories(101)


async def test_local_memory_reset_inflight_disallows_fallback(tmp_path):
    e = archives.env.__wrapped__(tmp_path)

    async def reset(req):
        e.archive.reset_member(101, 201)
        return reply("malformed")

    e.archive.hybrid = attach(e.s, e.db, reset)
    e.archive.hybrid.store.update(101, {"memory": True})
    for i in range(50):
        archives._offer(e, i + 1, "不应残留", at=e.now[0] - 200 + i)
    await e.archive.tick()
    assert e.archive.status(101)["buffered_count"] == 0
    assert not e.archive.get_summary(101)
    e.llm.complete.assert_not_awaited()


@pytest.mark.parametrize("valid", [True, False])
async def test_learning_remaps_evidence_and_rejects_fabrication(tmp_path, valid):
    e = profiles.env.__wrapped__(tmp_path)
    prompts = []

    def handler(req):
        data = json.loads(json.loads(req.content)["messages"][1]["content"])
        prompts.append(data)
        return reply(
            {
                "items": [
                    {
                        "user_id": "member_1",
                        "topic": "兴趣",
                        "kind": "fact",
                        "text": "喜欢游泳",
                        "evidence": [{"message_id": "msg_1", "quote": "喜欢游泳" if valid else "伪造发言"}],
                    }
                ]
            }
        )

    e.learner.hybrid = attach(e.s, e.db, handler)
    e.learner.hybrid.store.update(101, {"learning": True})
    e.learner.offer(
        Request(
            800,
            201,
            "group",
            101,
            "我是测试成员，我喜欢游泳，abc@example.org",
            nickname="另一个名字",
            message_id="source-88",
            message_time=e.now[0],
        )
    )
    await e.learner.tick()
    assert len(prompts) == 1
    for name in ["测试成员", "另一个名字", "旧外号", "喜欢游戏", "source-88", "abc@example.org"]:
        assert name not in str(prompts)
    facts = e.m.detail(101, 201)["document"]["facts"]
    assert len(facts) == int(valid)
    if valid:
        assert facts[0]["evidence"][0]["message_id"] == "source-88"
    assert e.llm.complete.await_count == int(not valid)


async def test_history_compaction_keeps_local_data_minimal(tmp_path):
    e = profiles.env.__wrapped__(tmp_path)
    requests = []
    e.learner.hybrid = attach(
        e.s, e.db, lambda req: requests.append(req) or reply({"summary": "曾备战比赛。"})
    )
    e.learner.hybrid.store.update(101, {"history": True})
    profiles._seed_doc_facts(
        e,
        [
            {
                "id": "exp1",
                "topic": "比赛",
                "kind": "recent",
                "text": "测试成员曾备战比赛",
                "alias": "",
                "replaces": [],
                "source": "auto",
                "pinned": False,
                "status": "active",
                "evidence": [],
                "updated_at": e.now[0] - 40 * 86400,
                "expires_at": e.now[0] - 1,
            }
        ],
    )
    profiles.mutate(e, "upsert_fact", {"topic": "私密底稿", "kind": "fact", "text": "不发给外部"})
    await e.learner.tick()
    assert len(requests) == 1
    assert "测试成员" not in requests[0].content.decode() and "私密底稿" not in requests[0].content.decode()
    assert e.m.detail(101, 201)["document"]["history"]["summary"] == "曾备战比赛。"
    e.llm.complete.assert_not_awaited()


async def test_admin_authenticated_scope_tests_and_clear(tmp_path):
    e = admin.env.__wrapped__(tmp_path)
    requests = []

    def handler(req):
        requests.append(req)
        if req.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "Qwen-test"}]})
        return reply("OK")

    aux = attach(e.s, e.db, handler, e.router.hybrid)
    aux.store.clear_group(101)
    aux.flush()
    store = workspace(e.router)
    assert store.group(101)["hybrid"]["mode"] == "original"
    with pytest.raises(ProfileError):
        e.store.submit("reject-mode", "ui.group.hybrid", {"group": "101", "changes": {"mode": "hybrid"}})
    with pytest.raises(ProfileError):
        e.store.submit(
            "reject-input", "ui.group.hybrid", {"group": "101", "changes": {"api_key": "oops"}}, True
        )
    job = {
        "id": "test-hybrid-1",
        "action": "ui.group.hybrid",
        "params": {"group": "101", "changes": {"mode": "hybrid"}},
        "confirmed": True,
    }
    async with admin.client(e) as c:
        auth = await admin.login(c)
        assert (await c.post("/api/management/jobs", json=job)).status_code == 403
        assert (await c.post("/api/management/jobs", json=job, headers=auth)).status_code == 200
        await process(e.router)
        assert e.store.job(job["id"])["state"] == "done"
        for path in ("/api/workspace/global", "/api/workspace/groups/101"):
            output = (await c.get(path)).text
            assert KEY not in output and "Qwen-test" in output
    assert not requests
    assert store.group(102)["hybrid"]["mode"] == "original"
    for i, kind in enumerate(("models", "inference")):
        e.store.submit(f"probe-op-{i}", "ui.hybrid.check", {"kind": kind})
        await process(e.router)
        assert e.store.job(f"probe-op-{i}")["state"] == "done"
    assert len(requests) == 2 and "测试成员" not in requests[-1].content.decode()
    e.store.submit("disable-now", "ui.hybrid.enabled", {"enabled": False})
    await process(e.router)
    assert not store.global_view()["hybrid"]["enabled"]
    assert store.group(101)["hybrid"]["mode"] == "hybrid"
    aux.store.record(101, "url", elapsed=1.3)
    aux.flush()
    assert store.group(101)["hybrid"]["total"]["success"] == 1
    aux.store.record(101, "url", elapsed=1.1)
    e.router.set_group_access(101, False)
    aux.flush()
    assert aux.store.group(101)["mode"] == "original"
    assert not e.db.get_state("hybrid_stats", aux.store.key(101))
    assert KEY not in str(e.store.recent())


async def test_stats_idle_expiry_and_temporary_db_failure(env, monkeypatch):
    e = env
    assert await e.run() == "OK"
    with monkeypatch.context() as patch:

        def unavailable():
            raise RuntimeError("busy")

        patch.setattr(e.db, "transaction", unavailable)
        with pytest.raises(RuntimeError):
            e.st.flush()
    e.st.flush()
    assert e.st.view()["today"]["success"] == 1
    e.now[0] += 31 * 86400
    e.st.flush()
    assert e.db.get_state("hybrid_stats", e.st.key(101))["days"] == {}
    assert e.st.view()["total"]["success"] == 1


async def test_disabled_midflight_and_unconfigured_or_unsafe_inputs(env):
    e = env
    assert await e.run(content="密码是SYNTHETIC") == "cloud"
    assert not e.requests
    e.aux.local.url = "http://unencrypted.invalid/v1"
    assert await e.run() == "cloud"
    assert not e.requests
    e.aux.local.url = e.s.local_llm_base_url

    async def disable():
        e.st.set_enabled(False)
        return reply("OK")

    e.responses.append(disable)
    with pytest.raises(Revoked):
        await e.run()
    assert len(e.requests) == 1 and e.cloud.await_count == 2
    e.st.set_enabled(True)
    e.aux.local.key = SecretStr("")
    assert await e.run() == "cloud"
    assert len(e.requests) == 1


async def test_url_revoked_mid_inference_rechecks_before_fallback(tmp_path):
    e = urls.env.__wrapped__(tmp_path)
    sent = AsyncMock()

    async def disable(req):
        e.router.url_auto_summary.update(101, {"enabled": False})
        return httpx.Response(503)

    e.router.autoreply.set_enabled(101, True)
    attach(e.s, e.db, disable, e.router.hybrid)
    req = Request(800, 201, "group", 101, "大家看看这条新闻 https://example.org/post", addressed=False, message_id=1)
    assert await e.router.handle(req, send=sent) is None
    assert not sent.await_count and not e.llm.complete.await_count and not e.gpt_llm.complete.await_count


async def test_private_sticker_choice_never_uses_hybrid(tmp_path):
    e = stickers.env.__wrapped__(tmp_path)
    seen = []
    e.service.auto.hybrid = attach(e.s, e.db, lambda req: seen.append(req) or reply({"asset_id": 1}))
    stickers.decision(e, stickers.add(e))
    req = Request(800, 900, "private", 900, "我终于跑通啦", message_id=1)
    assert await e.service.auto.choose(req, "太棒啦", 8, {})
    assert len(seen) == 0
    e.llm.complete.assert_awaited_once()


@pytest.mark.parametrize("response,expected_calls,expected_pick", [("1",0,True), ("0",0,False), ("5",1,False)])
async def test_compact_sticker_only_allows_offered_choices(tmp_path, response, expected_calls, expected_pick):
    e = stickers.env.__wrapped__(tmp_path)
    sent = []
    e.service.auto.hybrid = attach(e.s, e.db, lambda req: sent.append(req) or reply(response))
    for color in ("red", "green", "blue", "yellow", "orange"):
        stickers.add(e, color)
    stickers.decision(e, None)
    item = await e.service.auto.choose(stickers.request(), "太棒了！", 10, {})
    assert bool(item) == expected_pick
    assert e.llm.complete.await_count == expected_calls
    assert len(json.loads(json.loads(sent[0].content)["messages"][1]["content"])["candidates"]) == 4

async def test_sticker_hybrid_indices_exclude_unapproved_images_before_ranking(tmp_path):
    e = stickers.env.__wrapped__(tmp_path)
    calls = []
    e.service.auto.hybrid = attach(e.s, e.db, lambda req: calls.append(req) or reply("1"))
    blocked = stickers.add(e, "blue")
    stickers.legacy_ui(e, blocked)
    assert not await e.service.auto.choose(stickers.request(), "太棒了！", "zero", {})
    assert calls == [] and not e.llm.complete.await_count
    approved = stickers.add(e)
    choice = await e.service.auto.choose(stickers.request(), "太棒了！", "approved", {})
    assert choice and choice.asset_id == approved
    data = json.loads(json.loads(calls[0].content)["messages"][1]["content"])
    assert len(data["candidates"]) == 1 and "这下可以庆祝了" not in str(data)
    assert e.llm.complete.await_count == 0
