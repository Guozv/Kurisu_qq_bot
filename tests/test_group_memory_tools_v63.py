"""Integrated group-only tool loops and version-bounded, read-only history."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from apps.qqbot.router import Request, Router
from packages.core.chat import ConversationScope
from packages.core.group_history import GroupContext
from packages.core.group_memory_tool import GroupMemoryTool
from test_group_memory_tool import env as env
from test_memory_v2 import decision


def service(env):
    router = Router(env.s, env.db, llm=env.llm)
    router.chat.group_memory = env.store
    router.chat.group_archive = router.group_context_archive = env.archive
    router.group_history = SimpleNamespace(
        configured=True, fetch=AsyncMock(return_value=GroupContext("800:group:101"))
    )
    router.chat.profiles.import_bundle(
        {
            "groups": {
                "101": {
                    "enabled": True,
                    "members": {
                        "201": {"nickname": "阿明", "bio": "喜欢咖啡，联系 QQ 123456789。"},
                        "202": {"nickname": "阿明", "bio": "不应混同"},
                        "203": {"nickname": "晓红", "bio": "喜欢排球"},
                    },
                },
                "102": {"enabled": True, "members": {"203": {"nickname": "晓红", "bio": "隔壁资料"}}},
            }
        }
    )
    return router


def tools(e, question="上次春游改过几次？"):
    return GroupMemoryTool(
        service(e).chat, ConversationScope(800, "group", 101), question=question, sender=201
    )


def names(t):
    return {spec["function"]["name"] for spec in t.schemas()}


def test_group_tools_scoped_history_and_combined_quota(env):
    env.store.upsert_memories(101, [decision("周五春游")])
    env.store.upsert_memories(101, [decision("周六春游", correction=True)])
    env.store.upsert_memories(102, [decision("隔壁春游")])
    t = tools(env)
    assert names(t) == {
        "get_member_profile",
        "get_group_event",
        "get_event_history",
        "search_group_timeline",
        "search_group_memory",
    }
    assert not t.call({"query": "春游", "gid": 102}, name="get_group_event")["ok"]
    assert not t.call({"id": True}, name="get_event_history")["ok"]
    r = t.call({"query": "春游"}, name="get_group_event")
    assert r["ok"] and "周六春游" in str(r) and "周五春游" not in str(r)
    key = r["items"][0]["id"]
    old = t.call({"id": key}, name="get_event_history")
    assert old["ok"] and "周五春游" in str(old) and "隔壁" not in str(old)
    assert "历史版本" in str(old)
    assert t.call({"id": key}, name="get_event_history") == old
    assert t.call({"query": "春游", "days": 1}, name="search_group_timeline")["total"] == 1
    assert t.searches == 3 and not t.available
    assert not t.call({"name": "我"}, name="get_member_profile")["ok"]


def test_expired_only_does_not_pollute_current_but_explicit_history_works(env):
    env.store.upsert_memories(101, [decision(expires_at=env.now[0] + 1)])
    env.now[0] += 2
    regular = tools(env, "明天有活动吗")
    assert not names(regular).intersection({"get_group_event", "search_group_memory"})
    assert not regular.call({"id": 1}, name="get_group_event")["ok"]
    past = tools(env, "上次春游是什么时候")
    assert names(past) == names(regular) and {"get_event_history", "search_group_timeline"} <= names(past)
    result = past.call({"query": "春游"}, name="search_group_timeline")
    assert result["total"] == 1 and "expired" in str(result)
    assert "周六" in str(past.call({"id": 1}, name="get_event_history"))
    env.store.reset_group(101)
    assert "周六" not in str(past.call({"id": 1}, name="get_event_history"))


def test_member_profile_no_raw_ids_no_ambiguous_member_or_disabled_scope(env):
    t = tools(env, "我和晓红的爱好")
    assert not t.call({"name": "阿明"}, name="get_member_profile")["ok"]
    assert not t.call({"name": "203"}, name="get_member_profile")["ok"]
    me = t.call({"name": "我"}, name="get_member_profile")
    assert me["ok"] and "咖啡" in str(me)
    assert not any(word in str(me) for word in ("123456789", "user_id", "201", "不应混同"))
    person = t.call({"name": "晓红"}, name="get_member_profile")
    assert "排球" in str(person) and "隔壁" not in str(person)
    t.chat.profiles.set_enabled(101, False)
    assert not t.call({"name": "我"}, name="get_member_profile")["ok"]
    env.db.set_state("access", "groups", [102])
    assert not t.schemas()
    private = GroupMemoryTool(t.chat, ConversationScope(800, "private", 900), question="上次聚餐")
    assert not private.schemas()


@pytest.mark.parametrize("backend", ["gpt", "deepseek"])
async def test_both_models_can_chain_tools_without_web_budget_or_cross_group_access(env, backend):
    router = service(env)
    env.db.set_state("chat_controls", "800", {"recall": False})
    env.store.upsert_memories(101, [decision("周五春游"), decision("周日改为周六春游", correction=True)])
    env.store.upsert_memories(102, [decision("隔壁不发送")])
    key = env.store.list_items(101)["items"][0]["id"]
    seen = []

    async def complete(messages, **kwargs):
        seen.append((json.dumps(messages, ensure_ascii=False), kwargs.get("tools", [])))
        n = len(seen)
        if n > 2:
            return {"role": "assistant", "content": "春游原定周五，后来改成周六。"}
        call = ("get_group_event", {"query": "春游"}) if n == 1 else ("get_event_history", {"id": key})
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call" + str(n),
                    "type": "function",
                    "function": {"name": call[0], "arguments": json.dumps(call[1])},
                }
            ],
        }

    router.chat.backends.set_group(101, backend)
    if backend == "gpt":
        router.chat.gpt_llm = SimpleNamespace(
            configured=True, model="gpt-test", complete=AsyncMock(), complete_message=complete
        )
    else:
        env.llm.complete_message.side_effect = complete
    result = await router.handle(
        Request(800, 201, "group", 101, "别联网，我们上次春游改过几次？", message_id=501)
    )
    assert "周五" in str(result) and len(seen) >= 3
    assert "周五春游" not in seen[0][0] and "周五春游" not in seen[1][0]
    assert "周五春游" in seen[2][0] and "隔壁不发送" not in str(seen)
    assert {s["function"]["name"] for s in seen[0][1]} >= {"get_group_event", "get_event_history"}


async def test_time_intent_same_for_serial_and_batched_read(env):
    import asyncio
    from packages.core.semantic_memory import SemanticMemory

    store = env.store
    store.upsert_memories(
        101,
        [
            dict(
                topic="课程讨论" + str(i),
                summary=title,
                category="discussion",
                start_at=env.now[0] - 86400 * i,
                end_at=env.now[0] - 86400 * i,
            )
            for i, title in enumerate(("高数作业", "代数课本", "算法题解"))
        ],
    )
    mem = SemanticMemory(store)
    try:
        scope = ConversationScope(800, "group", 101)
        query = "昨天课程讨论了什么"
        serial = await mem.recall(scope, query)
        batch = await asyncio.gather(*(mem.recall(scope, query + str(i) + "？") for i in range(5)))
        for text in [serial, *batch]:
            assert "代数课本" in text and "高数作业" not in text and "算法题解" not in text
    finally:
        mem.close()


async def test_profile_dialogue_resolves_local_labels_without_disclosing_accounts(env):
    from packages.core.profile_dialogue import handle_profile_request

    app = service(env)

    async def show(messages, **_):
        payload = json.loads(messages[-1]["content"])
        assert payload["actor"] in payload["members"]
        assert not any(s in str(payload) for s in ("123456789", "201", "203", "900", "user_id"))
        target = next(k for k, v in payload["members"].items() if v["effective"]["nickname"] == "晓红")
        assert target in payload["request"]
        return json.dumps({"action": "show", "user_id": target, "evidence": payload["request"]})

    app.llm.complete = AsyncMock(side_effect=show)
    req = Request(800, 900, "group", 101, "看看 203 的画像", message_id=435)
    shown = await handle_profile_request(app, req)
    assert shown and "喜欢排球" in shown and "晓红" in shown


def test_questions_about_event_day_and_announcement_day_are_distinct(env):
    env.store.upsert_memories(101, [decision("明天春游出发")])
    from datetime import datetime, timedelta
    from packages.core.memory_events import ZONE
    today = datetime.fromtimestamp(env.now[0], ZONE).date()
    tomorrow = today + timedelta(days=1)
    t = tools(env, "今天明天都有些什么安排呢")
    for value in ("明天", None, "2025-02-30"):
        assert not t.call({"query": "春游", "event_date": value}, name="get_group_event")["ok"]
    assert t.call({"query": "春游", "event_date": str(today)}, name="get_group_event")["total"] == 0
    assert t.call({"query": "春游", "event_date": str(tomorrow)}, name="get_group_event")["total"] == 1
    assert t.call({"query": "春游", "discussion_date": str(today)}, name="search_group_timeline")["total"] == 1
    assert tools(env, "今天有什么活动").call({"query": "春游"}, name="get_group_event")["total"] == 1


def test_trace_keeps_read_revision_and_is_not_inherited_by_next_message(env):
    from packages.core import memory_trace

    t = tools(env, "晓红喜欢什么")
    recorded = memory_trace.Trace(800, 101)
    token = memory_trace.bind(SimpleNamespace(trace=recorded))
    try:
        assert t.call({"name": "晓红"}, name="get_member_profile")["ok"]
        assert recorded.profiles == {203: 0}
        t.chat.profiles.memory.mutate(
            101,
            203,
            "upsert_fact",
            {"topic": "爱好", "text": "爱好阅读。"},
            actor=900,
            expected_revision=0,
            operation_id="trace-test-edit",
        )
        assert not recorded.valid(env.store)
    finally:
        memory_trace.reset(token)
    memory_trace.profile(t.chat.profiles.memory, 101, {215: 9})
    assert recorded.profiles == {203: 0}
