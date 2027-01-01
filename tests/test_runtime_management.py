"""Offline aggregate measurements, authorization and scoped control changes."""
import json
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from packages.core import chat_runtime, compaction_queue
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_context_history import SCHEMA as ARCHIVE
from packages.core.profile_memory import SCHEMA as PROFILES
from services.admin_web.chat_runtime import DAY, install

ALL = "/api/workspace/runtime"
ONE = "/api/workspace/groups/101/runtime"


@pytest.fixture
def env(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, allowed_groups="101,102", bot_qq=800, owner_qq=900)
    db = Database(settings.database_path)
    app = FastAPI()
    owner = [True]

    def authorize():
        if not owner[0]:
            raise HTTPException(401)

    install(app, settings, db, authorize)
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, db=db, owner=owner)


def test_disjoint_windows_percentiles_and_no_private_or_revoked_records(env):
    now = time.time()
    with env.db.transaction() as conn:
        for n in range(1, 21):
            chat_runtime.record(conn, 800, 101, "chat", "sent", ms=n*100, first_ms=n, usage=(15, 30))
        for bot, gid, age in [(800, 102, 0), (800, 0, 0), (801, 101, 0), (800, 103, 0),
                              (800, 101, 4), (800, 101, 15), (800, 101, 31)]:
            chat_runtime.record(conn, bot, gid, "chat", "failed", ms=777, now=now-age*DAY)
        for gid in [101, 102, 103, 0]:
            chat_runtime.record(conn, 800, gid, "qwen_judge", "timeout", ms=710, first_ms=30)
            chat_runtime.record(conn, 800, gid, "qwen_sticker", "busy")
            chat_runtime.record(conn, 800, gid, "qwen_url", "truncated", ms=40, usage=(10, 0))
            chat_runtime.record(conn, 800, gid, "qwen_url", "success", ms=30, usage=(30, 10))
        chat_runtime.record(conn, 800, 101, "compression", "done", n=58)
        chat_runtime.record(conn, 800, 101, "compression", "quiet_saved", n=2)
        chat_runtime.record(conn, 800, 101, "compression", "invalid_json", n=10)
        chat_runtime.record(conn, 800, 101, "buffer", "expired", n=27)
    body = env.client.get(ONE).json()
    item = body["stats"]["chat"]
    assert item["events"] == item["success"] == 20
    assert item["latency"] == {"p50": 1000, "p95": 1900, "samples": 20}
    assert item["first"] == {"p50": 10, "p95": 19, "samples": 20}
    assert (item["input"], item["output"]) == (300, 600)
    assert env.client.get(ONE+"?days=7").json()["stats"]["chat"]["events"] == 21
    assert env.client.get(ONE+"?days=30").json()["stats"]["chat"]["events"] == 22
    assert env.client.get(ONE+"?scope=all").json()["stats"]["chat"]["events"] == 21
    assert env.client.get(ALL+"?days=30").json()["stats"]["chat"]["events"] == 23
    routed = body["stats"]["qwen"]
    assert (routed["events"], routed["fallbacks"], routed["timeouts"], routed["truncated"]) == (4, 3, 1, 1)
    assert routed["latency"]["samples"] == 3 and routed["first"]["samples"] == 1
    assert (routed["usage"], routed["input"], routed["output"]) == (2, 40, 10)
    memory = body["stats"]["compression"]
    assert memory["events"] == 3 and memory["units"] == 70 and memory["success"] == 2
    assert memory["reasons"] == {"invalid_json": 1} and body["expired"] == 27
    assert memory["first"]["p95"] is None and memory["input"] is None
    env.db.set_state("access", "groups", [102])
    assert env.client.get(ALL).json()["stats"]["chat"]["events"] == 1


def test_backlog_is_current_active_overflow_per_scope(env):
    env.db.execute_script(ARCHIVE + compaction_queue.SCHEMA + PROFILES)
    now = time.time()
    with env.db.transaction() as conn:
        for gid, size in [(101, 50), (102, 12), (103, 100)]:
            conn.executemany(
                "INSERT INTO group_context_buffer VALUES(800,?,?,201,'敏感资料','user','消息正文',?,0)",
                [(gid, str(mid), now-(25*3600 if mid==0 else 23*3600)) for mid in range(size)],
            )
            conn.executemany(
                "INSERT INTO group_compaction_retry VALUES(800,?,?,'batch',0,1,?,'invalid_json')",
                [(gid, str(mid), now+100) for mid in range(4)],
            )
            conn.execute("INSERT INTO profile_inbox VALUES(800,?,'9',210,'姓名','消息正文',?,0,0)", (gid, now))
    result = env.client.get(ALL+"?days=30")
    backlog = result.json()["backlog"]
    assert backlog["pending"] == backlog["urgent"] == 9
    assert backlog["retry_rows"] == 6 and backlog["retry_batches"] == 2
    assert backlog["profiles"] == 2
    assert 23*3600 <= backlog["oldest_seconds"] < 23*3600+10
    assert "姓名" not in result.text and "消息正文" not in result.text and "敏感资料" not in result.text


def test_only_allowlisted_numeric_delivery_details_and_reasons(env):
    env.db.set_state("chat_controls", "800", {"thinking": "SECRET", "other": "SECRET"})
    with env.db.transaction() as conn:
        chat_runtime.record(conn, 800, 101, "compression", "SECRET")
        chat_runtime.record(conn, 800, 101, "SECRET", "SECRET")
        for n, scope in enumerate(("800:private:900", "800:group:101", "800:group:103", "801:group:101")):
            metrics = {"elapsed_ms": 120, "queue_ms": 0, "auto_reply": True,
                       "group_memory_searches": 1, "claims": ["SECRET"]}
            conn.execute("INSERT INTO chat_deliveries(id,scope,sender,created_at,state,body_total,metrics) "
                         "VALUES(?,?,123456789,?,'sent',1,?)", (str(n), scope, time.time(), json.dumps(metrics)))
    response = env.client.get(ALL)
    assert all(secret not in response.text for secret in ("SECRET","123456789", "800:private"))
    data = response.json()
    assert data["delivery"]["events"] == data["delivery"]["searches"] == 1
    assert data["delivery"]["queue"]["p95"] == 0
    assert data["stats"]["compression"]["reasons"] == {"other": 1}


def test_open_and_write_require_admin_recheck_and_supported_windows(env):
    env.owner[0] = False
    changes = {"changes": {"feedback": False}}
    for url in (ONE, ALL):
        assert env.client.get(url).status_code == 401
        assert env.client.post(url, json=changes).status_code == 401
    env.owner[0] = True
    for url in (ONE, ALL):
        assert env.client.get(url+"?days=8").status_code == 422
    assert env.client.get(ONE+"?scope=private").status_code == 422
    env.db.set_state("access", "groups", [])
    assert env.client.get(ONE+"?scope=all").status_code == 403
    assert env.client.post(ONE, json=changes).status_code == 403
    assert env.client.get(ALL).json()["groups"] == 0


def test_control_inheritance_and_parameter_limits(env):
    def save(url, **changes):
        return env.client.post(url, json={"changes": changes})

    assert save(ALL, progress=False, private_delay=60, judge_seconds=5).status_code == 200
    assert save(ONE, progress=True, thinking="none", context=32768).status_code == 200
    assert chat_runtime.controls(env.db, 800, 101)["progress"] is True
    assert chat_runtime.controls(env.db, 800, 102)["progress"] is False
    assert chat_runtime.controls(env.db, 800)["private_delay"] == 60
    assert "private_delay" not in env.client.get(ONE).json()["settings"]["values"]
    assert save(ONE, judge_seconds=10, sticker_seconds=20).status_code == 200
    for bad in [{"thinking": "SECRET"}, {"judge_input": True}, {"context": 8193}, {"progress": 1},
                {"private_delay": 10}, {"judge_seconds": 11}, {"sticker_seconds": 21},
                {"url_output": 12}, {"unknown": True}]:
        assert save(ONE, feedback=False, **bad).status_code == 422
    assert chat_runtime.controls(env.db, 800, 101)["feedback"] is True
    assert save(ONE, progress=None).json()["values"]["progress"] is False
    assert save(ALL, progress=True).status_code == 200
    assert chat_runtime.controls(env.db, 800, 101)["progress"] is True


def test_live_coverage_feedback_sticker_and_judge_activity(env):
    from packages.core.group_memory_store import GroupMemoryStore
    from packages.core.interaction import SCHEMA as INTERACTION
    from packages.core.semantic_memory import DIM, MODEL
    from packages.core.semantic_memory import SCHEMA as VECTORS

    now = time.time()
    settings = Settings(_env_file=None, bot_qq=800, owner_qq=900, allowed_groups="101,102")
    store = GroupMemoryStore(settings, env.db)
    store.upsert_memories(101, [
        {"topic": "测试一", "summary": "内部摘要一"},
        {"topic": "测试二", "summary": "内部摘要二"},
        {"topic": "测试三", "summary": "过期", "expires_at": now-10},
        {"topic": "测试四", "summary": "待定", "conflict": True},
    ])
    store.upsert_memories(102, [{"topic": "另一个群", "summary": "内部资料"}])
    env.db.execute_script(INTERACTION+VECTORS)
    with env.db.transaction() as conn:
        for mid, model in [(1, MODEL), (2, "legacy"), (3, MODEL), (4, MODEL)]:
            conn.execute("INSERT INTO group_memory_vectors VALUES(800,101,?,?,1,?)",
                         (mid, model, bytes(4*DIM)))
        for gid in (0, 101, 102, 103):
            for outcome in ("judge_skip", "judge_pass", "judge_pass", "retry", "cancel", "sent"):
                chat_runtime.record(conn, 800, gid, "auto", outcome)
            for outcome in ("hit", "miss", "miss"):
                chat_runtime.record(conn, 800, gid, "recall", outcome, ms=3)
            for outcome in ("sent", "skipped", "failed", "uncertain"):
                chat_runtime.record(conn, 800, gid, "sticker", outcome, ms=222)
            chat_runtime.record(conn, 800, gid, "sticker_review", "blocked", n=8)
            for i, kind in enumerate(("meme", "gpu", "no_name", "not_sticker", "restrained", "meme")):
                conn.execute(
                    "INSERT INTO interaction_feedback "
                    "(bot,gid,mid,actor,recipient,receipt,kind,asset,at,status,authority) "
                    "VALUES(800,?,?,201,202,?,?,0,?,'pending','member')", (gid, str(i), str(i), kind, now-i*DAY/4)
                )
    response = env.client.get(ONE)
    assert "内部摘要" not in response.text
    result = response.json()
    assert result["auto"] == {"judged": 3, "judge_skip": 1, "judge_pass": 2, "retry": 1, "cancel": 1, "sent": 1}
    assert result["stats"]["recall"]["success_rate"] == 33.3
    assert result["stats"]["recall"]["latency"]["p95"] == 3
    assert result["stats"]["sticker"]["success_rate"] == 25
    assert result["stats"]["sticker"]["latency"]["p50"] == 222
    assert result["sticker_blocked"] == 8
    assert result["index"] == {"indexed": 1, "active": 2, "coverage": 50}
    assert result["feedback"]["positive"] == 1 and result["feedback"]["negative"] == 3
    assert result["feedback"]["pending"] == 6
    all_groups = env.client.get(ALL+"?days=7").json()
    assert all_groups["index"]["coverage"] == 33.3
    assert all_groups["feedback"]["positive"] == 4 and all_groups["feedback"]["negative"] == 8
    assert all_groups["feedback"]["pending"] == 12


async def test_admin_site_csrf_scope_and_live_controls(tmp_path):
    from unittest.mock import AsyncMock

    import httpx
    from apps.qqbot.router import Request, Router
    from services.admin_web.auth import password_hash
    from services.admin_web.server import AdminConfig, create_app

    settings = Settings(_env_file=None, data_dir=tmp_path, allowed_groups="101,102", bot_qq=800, owner_qq=900)
    db = Database(settings.database_path)
    router = Router(settings, db, llm=SimpleNamespace(configured=False))
    origin = "https://console.example"
    password = "synthetic-console-passphrase"
    app = create_app(tmp_path, AdminConfig(origin, password_hash(password)), settings=settings,
                     backend=SimpleNamespace(db=db, status=AsyncMock(return_value={})))
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO chat_deliveries(id,scope,sender,incoming,created_at,state,body_total,receipts) "
            "VALUES('d','800:group:101',201,'17',?,'sent',1,'[\"5555\"]')", (time.time()-5,),
        )
    req = Request(800, 201, "group", 101, "这句话没必要接", message_id=19, reply_message_id=5555,
                  addressed=False)
    router.chat.llm = SimpleNamespace(configured=True, complete=AsyncMock(return_value=json.dumps(
        {"action": "restrained", "target": "F1", "evidence": req.text}
    )))
    assert "审核" in await router.handle(req)
    discussion = "/api/workspace/groups/101/interaction"
    change = {"changes": {"feedback": False}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
        for path in (ONE, ALL, discussion):
            assert (await client.get(path)).status_code == 401
        response = await client.post("/api/login", headers={"Origin": origin}, json={"password": password})
        headers = {"Origin": origin, "X-CSRF-Token": response.json()["csrf_token"]}
        item, = (await client.get(discussion)).json()["feedback"]
        review = discussion+"/feedback/"+str(item["id"])
        for path, body in ((ONE, change), (ALL, change), (review, {"action": "approve"})):
            assert (await client.post(path, headers={"Origin": origin}, json=body)).status_code == 403
            assert (await client.post(path, headers={**headers, "Origin": "https://other.example"},
                                      json=body)).status_code == 403
        assert (await client.post(review, headers=headers, json={"action": "approve"})).status_code == 200
        assert router.chat.interactions.restrained(101)
        assert (await client.post(ONE, headers=headers, json=change)).status_code == 200
        assert not router.chat.interactions.restrained(101)
        assert (await client.get(discussion)).json()["controls"]["feedback"] is False
        router.set_group_access(101, False)
        for path in (ONE, discussion):
            assert (await client.get(path)).status_code == 403
