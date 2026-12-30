import json
from unittest.mock import AsyncMock

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from packages.core.llm import LLMClient
from services.admin_web.chat_runtime import install
from test_compaction_retry import add, db_values, env
from test_memory_candidates import partial, segment, item, topics

ROOT = "/api/workspace/groups/101/runtime"
RETRY = ROOT + "/memory-retry"


def client(env, monkeypatch, auth):
    import services.admin_web.chat_runtime as api
    from types import SimpleNamespace

    monkeypatch.setattr(api, "time", SimpleNamespace(time=lambda: env.now[0]))

    def check():
        if not auth[0]:
            raise HTTPException(401)

    app = FastAPI()
    install(app, env.s, env.db, check)
    return TestClient(app)


async def test_counts_distinguish_pending_claims_from_messages_and_attempts(env, monkeypatch):
    await partial(env)
    auth = [True]
    with client(env, monkeypatch, auth) as web:
        data = web.get(ROOT).json()
        assert data["backlog"]["pending"] == data["backlog"]["retry_rows"] == 0
        assert data["backlog"]["unprocessed"] == 40
        report = data["memory"]
        assert report["pending"] == 1 and report["proposed"] == 3 and report["accepted"] == 2
        assert report["first_rate"] == 66.7 and report["short_rate"] == 100
        assert "周六" not in json.dumps(data, ensure_ascii=False)
        assert not web.get(ROOT + "?scope=all").json()["memory"]["jobs"]
        assert not web.get(ROOT.replace("101", "102")).json()["memory"]["pending"]
        ticket = {"ticket": report["jobs"][0]["ticket"]}
        auth[0] = False
        assert web.post(RETRY, json=ticket).status_code == 401
        auth[0] = True
        assert web.post(RETRY.replace("101", "102"), json=ticket).status_code == 409
        assert web.post(RETRY.replace("101", "103"), json=ticket).status_code == 403
        interval = {"changes": {"memory_processing": False}}
        assert web.post(ROOT, json=interval).status_code == 200
        assert web.post(RETRY, json=ticket).status_code == 409
        interval["changes"]["memory_processing"] = True
        assert web.post(ROOT, json=interval).status_code == 200
        assert web.post(RETRY, json=ticket).json()["queued"]
        assert web.post(RETRY, json=ticket).status_code == 409
        env.llm.complete.return_value = segment(item("周六聚餐", 2))
        await env.archive.tick()
        assert len(topics(env)) == 3
        assert web.post(RETRY, json=ticket).status_code == 409
        now = web.get(ROOT).json()
        assert now["memory"]["pending"] == 0 and now["memory"]["recovered"] == 1
        assert now["memory"]["repair_attempts"] == 1
        assert now["stats"]["memory_call"]["events"] == 2


async def test_pause_cannot_be_bypassed_by_an_inflight_response(env, monkeypatch):
    add(env, 10, 41, "周日")
    with client(env, monkeypatch, [True]) as web:

        def switch(enabled):
            assert web.post(ROOT, json={"changes": {"memory_processing": enabled}}).status_code == 200

        async def respond(*args, **kwargs):
            switch(False)
            return segment(item("周日", 1))

        env.llm.complete.side_effect = respond
        await env.archive.tick()
        env.now[0] += 121
        await env.archive.tick()
        assert env.llm.complete.await_count == 1
        assert not topics(env)
        assert env.archive.status(101)["buffered_count"] == 41
        switch(True)
        env.llm.complete = AsyncMock(return_value=segment(item("周日", 1)))
        await env.archive.tick()
        assert topics(env) == [("周日",)]


async def test_provider_usage_is_reported_without_text(env, monkeypatch):
    add(env, 10, 41, "私密样本")
    env.s.llm_model = "local-test"
    env.s.llm_base_url = "https://example.invalid/v1"

    def handler(req):
        return httpx.Response(
            200,
            json={
                "usage": {"prompt_tokens": 102, "completion_tokens": 33},
                "choices": [{"message": {"content": segment()}}],
            },
        )

    env.archive.llm = LLMClient(env.s, transport=httpx.MockTransport(handler))
    await env.archive.tick()
    with client(env, monkeypatch, [True]) as web:
        data = web.get(ROOT)
        assert "私密样本" not in data.text
        calls = data.json()["stats"]["memory_call"]
        assert (calls["input"], calls["output"], calls["usage"]) == (102, 33, 1)
        assert not db_values(env, "SELECT * FROM group_memory_candidates")
