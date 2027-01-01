"""First-pass replay uses synthetic input only and has no live delivery or business effects."""

from contextlib import closing
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scripts import replay_reasoning as replay
from services.admin_web import reasoning
from test_admin_management import env as env, client, login


def turn(text, scope="private", context="plain"):
    return dict(text=text, scope=scope, context=context)


def call(name, arguments="{}"):
    return {"id": "proposal", "type": "function", "function": {"name": name, "arguments": arguments}}


@pytest.mark.parametrize(
    "row,route",
    [
        (turn("请认真分析这个报错"), "explicit"),
        (turn("记住我更喜欢简短回复"), "operation"),
        (turn("记一下我在用台式机"), "operation"),
        (turn("今天吃啥", "auto", "image"), "skipped"),
    ],
)
async def test_shortcuts_do_not_generate(row, route):
    llm = SimpleNamespace(complete_message=AsyncMock())
    result = await replay.replay_one(row, llm)
    assert result["route"] == route and result["ms"] is None
    llm.complete_message.assert_not_called()


@pytest.mark.parametrize(
    "scope,context,tool,expected",
    [
        ("auto", "quote", call("request_deep_reasoning"), "question"),
        ("auto", "plain", call("skip_group_reply"), "casual"),
        ("group", "plain", call("skip_group_reply"), "failed"),
        ("group", "plain", call("request_deep_reasoning", '{"malformed":42}'), "failed"),
        ("private", "plain", call("manage_ddl", '{"action":"list"}'), "operation"),
        ("private", "plain", None, "casual"),
    ],
)
async def test_single_real_decision_only(scope, context, tool, expected, monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LLM_API_KEY", "not-a-real-credential")

    async def respond(messages, **kwargs):
        assert kwargs["reasoning_effort"] == "medium" and not kwargs["web_search"]
        assert "not-a-real-credential" not in str(messages)
        assert "request_deep_reasoning" in {x["function"]["name"] for x in kwargs["tools"]}
        return dict(role="assistant", content="reply sentinel", tool_calls=[tool] if tool else [])

    llm = SimpleNamespace(complete_message=AsyncMock(side_effect=respond))
    query = "帮我查一下下周有哪些提醒" if expected == "operation" else "帮我看看"
    result = await replay.replay_one(turn(query, scope, context), llm)
    assert result["predicted"] == expected and result["ms"] is not None
    assert "sentinel" not in str(result) and not list(tmp_path.iterdir())
    assert llm.complete_message.await_count == 1


@pytest.mark.parametrize("decision,expected", [(None,"ordinary"),(call("request_deep_reasoning"),"tool")])
async def test_replay_followup_is_the_models_decision(decision,expected):
    result = {"role":"assistant","content":"回答","tool_calls":[decision] if decision else []}
    llm = SimpleNamespace(complete_message=AsyncMock(return_value=result))
    sample = await replay.replay_one(turn("然后呢", "group", "follow"), llm)
    assert sample["route"] == expected and sample["ms"] is not None
    llm.complete_message.assert_awaited_once()


async def test_model_error_is_not_a_casual_answer(caplog):
    llm = SimpleNamespace(complete_message=AsyncMock(side_effect=RuntimeError("sentinel")))
    result = await replay.replay_one(turn("嘿"), llm)
    assert result["predicted"] == "failed" and result["ms"] is not None
    assert "sentinel" not in caplog.text + str(result)


async def test_subset_export_checkpoint_resume_and_revision_guard(env, tmp_path, monkeypatch):
    base = "/api/workspace/reasoning/review/"
    version, key, items = reasoning._blind_set(env.s)
    subset = {k: "casual" for k, row in items if row["text"] in {"赢麻了兄弟们！", "请优化代码的内存占用"}}
    assert len(subset) == 2
    env.db.set_state(reasoning._REVIEW_NS, key, {"revision": 7, "choices": subset})
    llm = SimpleNamespace(
        configured=True,
        model="test",
        close=AsyncMock(),
        complete_message=AsyncMock(return_value={"role": "assistant", "content": "MODEL_SENTINEL"}),
    )
    monkeypatch.setattr(replay, "ChatGPTLLMClient", lambda *args, **kwargs: llm)
    path = tmp_path / "decisions.json"
    params = {"version": version, "revision": 7, "partial": True}
    async with client(env) as c:
        assert (await c.get(base + "labels.json", params=params)).status_code == 401
        headers = await login(c)
        assert (await c.get(base + "labels.json", params=params)).json() == subset
        assert (await c.get(base + "labels.json", params={"partial": True})).status_code == 422
        assert (await c.get(base + "labels.json", params={**params, "revision": 6})).status_code == 409
        before = await replay.run(env.s, path)
        assert before["samples"] == 2 and before["model_calls"] == 1
        assert before["errors"][0]["text"] == "请优化代码的内存占用"
        assert before["errors"][0]["predicted"] == "question"
        assert await replay.run(env.s, path) == before
        assert llm.complete_message.await_count == 1
        assert path.stat().st_mode & 0o077 == 0
        assert "MODEL_SENTINEL" not in path.read_text()
        assert (await c.get(base + "items")).json()["report"] is None
        assert await replay.run(env.s, path, publish_only=True) == before
        assert (await c.get(base + "items")).json()["report"] == before
        assert env.db.get_state(reasoning._REVIEW_NS, key)["choices"] == subset
        assert len(json.loads(path.read_text())["decisions"]) == 2
        with closing(env.db.connect()) as db:
            for table in ("outbox", "gpt_tier_turns", "conversations", "ddl_reminders"):
                assert db.execute("select count(*) from " + table).fetchone()[0] == 0
        original = env.s.owner_qq
        env.s.owner_qq = 902
        assert (await c.get(base + "items")).json()["report"] is None
        with pytest.raises(ValueError):
            await replay.run(env.s, path, publish_only=True)
        env.s.owner_qq = original
        saved = await c.post(
            base + "items",
            headers=headers,
            json={"index": 1, "version": version, "revision": 7, "choice": "question"},
        )
        assert saved.status_code == 200
        assert (await c.get(base + "items")).json()["report"] is None
        with pytest.raises(ValueError):
            await replay.run(env.s, path, publish_only=True)
        assert llm.complete_message.await_count == 1
