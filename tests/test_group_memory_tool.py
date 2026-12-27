"""Offline tests for the on-demand group long-term memory store, tool, and admin endpoints."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from apps.qqbot.router import Request, Router
from packages.core.chat import ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_context_history import GroupContextArchive
from packages.core.group_history import GroupContext
from packages.core.group_memory_store import GroupMemoryStore
from packages.core.group_memory_tool import GroupMemoryTool


@pytest.fixture
def env(tmp_path):
    now = [2_000_000_000.0]
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        bot_qq=800,
        owner_qq=900,
        allowed_groups="101,102",
        onebot_access_token="synthetic",
        websearch_enabled=False,
        websearch_auto=False,
        cs_enabled=False,
        sticker_enabled=False,
        refine_enabled=False,
        group_context_enabled=True,
        group_long_term_memory_max_items=50,
    )
    db = Database(settings.database_path)
    llm = SimpleNamespace(
        configured=True,
        complete=AsyncMock(return_value="收到。"),
        complete_message=AsyncMock(return_value={"role": "assistant", "content": "收到。"}),
    )
    store = GroupMemoryStore(settings, db, clock=lambda: now[0])
    archive = GroupContextArchive(settings, db, llm, memory_store=store, clock=lambda: now[0])
    return SimpleNamespace(s=settings, db=db, llm=llm, store=store, archive=archive, now=now, tmp_path=tmp_path)


def test_dedup_merge_cap_priority_and_no_qq_in_tool_output(env):
    env.store.upsert_memories(
        101,
        [
            {
                "topic": "周末烧烤约定",
                "category": "decision",
                "summary": "大家商量周六晚上在江边烧烤，阿明带炉子。",
                "keywords": ["烧烤", "周六"],
                "speakers": [201, 202],
                "speaker_names": ["阿明", "小红"],
                "start_at": env.now[0] - 3600,
                "end_at": env.now[0] - 3000,
            }
        ],
    )
    # Same topic within 7 days merges instead of duplicating
    env.store.upsert_memories(
        101,
        [
            {
                "topic": "周末烧烤约定",
                "category": "decision",
                "summary": "大家商量周六晚上在江边烧烤，阿明带炉子，小红买饮料。",
                "keywords": ["饮料"],
                "speakers": [202],
                "speaker_names": ["小红"],
                "start_at": env.now[0] - 2000,
                "end_at": env.now[0] - 1000,
            }
        ],
    )
    listed = env.store.list_items(101)
    assert listed["total"] == 1
    assert "小红买饮料" in listed["items"][0]["summary"]

    # Tool search result must NEVER expose raw QQ numbers (speakers_json)
    hits = env.store.search(101, "烧烤")
    assert len(hits) == 1
    assert "201" not in json.dumps(hits, ensure_ascii=False)
    assert "202" not in json.dumps(hits, ensure_ascii=False)
    assert hits[0]["participants"] == ["阿明", "小红"]

    # Cross-group isolation
    assert env.store.search(102, "烧烤") == []

    # Cap (50) evicts oldest discussion before decision/meme
    env.store.upsert_memories(
        101,
        [
            {
                "topic": f"普通讨论-{i}",
                "category": "discussion",
                "summary": f"随口聊的第 {i} 个话题",
                "keywords": ["讨论"],
                "speakers": [203],
                "speaker_names": ["路人"],
                "start_at": env.now[0] - 10000 + i,
                "end_at": env.now[0] - 9000 + i,
            }
            for i in range(55)
        ],
    )
    assert env.store.list_items(101)["total"] == 50
    assert len(env.store.search(101, "烧烤")) == 1  # decision survived eviction


def test_tool_limits_empty_gate_and_private_isolation(env):
    chat = SimpleNamespace(settings=env.s, db=env.db, group_memory=env.store)
    group_scope = ConversationScope(800, "group", 101)
    private_scope = ConversationScope(800, "private", 900)

    # Empty store -> disabled (saves tokens & keeps legacy tool sets intact)
    empty_tool = GroupMemoryTool(chat, group_scope)
    assert empty_tool.enabled is False

    # Seed 2 memories
    env.store.upsert_memories(
        101,
        [
            {"topic": "火锅聚餐", "category": "event", "summary": "群友去吃了重庆火锅。", "keywords": ["火锅"], "speakers": [201], "speaker_names": ["小明"]},
            {"topic": "显卡评测", "category": "discussion", "summary": "讨论了 RTX 评测。", "keywords": ["显卡"], "speakers": [202], "speaker_names": ["小红"]},
            {"topic": "老梗合集", "category": "meme", "summary": "下次一定。", "keywords": ["老梗"], "speakers": [201], "speaker_names": ["小明"]},
            {"topic": "团建决定", "category": "decision", "summary": "定在下周日。", "keywords": ["团建"], "speakers": [201], "speaker_names": ["小明"]},
        ],
    )
    assert GroupMemoryTool(chat, private_scope).enabled is False

    tool = GroupMemoryTool(chat, group_scope)
    assert tool.enabled is True
    r1 = tool.call({"query": "火锅"})
    assert r1["ok"] is True and r1["total"] == 1
    # Duplicate queries do not consume the per-turn quota
    assert tool.call({"query": "火锅"}) == r1
    assert tool.searches == 1
    assert tool.call({"query": "显卡"})["total"] == 1
    assert tool.call({"query": "老梗"})["total"] == 1
    assert tool.available is False
    r4 = tool.call({"query": "团建"})
    assert r4["ok"] is False and "上限" in r4["error"]


async def test_gpt_and_deepseek_do_not_inject_ltm_and_call_tool_on_demand(env):
    # Exercise the original tool-only mode for both groups. Default automatic recall is covered in test_group_turn.
    env.db.set_state("chat_controls", "800", {"recall": False})
    env.store.upsert_memories(
        101,
        [
            {
                "topic": "秘密暗号聚会",
                "category": "decision",
                "summary": "上个月大家约定暗号是蓝莓派。",
                "keywords": ["暗号", "蓝莓派", "聚会"],
                "speakers": [201],
                "speaker_names": ["阿明"],
            }
        ],
    )

    # 1. GPT channel: long-term memory is NOT injected in initial prompt, only fetched via tool (even with network_forbidden!)
    gpt_calls = []

    async def gpt_complete_message(messages, **kwargs):
        gpt_calls.append((list(messages), dict(kwargs)))
        if len(gpt_calls) == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "call_mem_1", "type": "function", "function": {"name": "search_group_memory", "arguments": json.dumps({"query": "聚会暗号"})}}
                ],
            }
        return {"role": "assistant", "content": "记得，大家定的暗号是蓝莓派。"}

    router = Router(env.s, env.db, llm=env.llm)
    router.chat.group_memory = env.store
    router.chat.group_archive = env.archive
    router.group_context_archive = env.archive
    router.group_history = SimpleNamespace(configured=True, fetch=AsyncMock(return_value=GroupContext("800:group:101", ())))
    router.chat.backends.set_group(101, "gpt")
    router.chat.gpt_llm = SimpleNamespace(
        configured=True,
        model="gpt-6.3-astra",
        complete=AsyncMock(return_value="蓝莓派"),
        complete_message=AsyncMock(side_effect=gpt_complete_message),
    )

    reply = await router.handle(Request(800, 201, "group", 101, "别联网，我们上次聚会暗号是什么", addressed=True, nickname="阿明", message_id=10))
    assert "蓝莓派" in reply
    first_prompt = "\n".join(m["content"] for m in gpt_calls[0][0] if isinstance(m.get("content"), str))
    assert "蓝莓派" not in first_prompt  # NEVER auto-injected!
    assert any(t["function"]["name"] == "search_group_memory" for t in gpt_calls[0][1]["tools"])
    tool_msg = next(m for m in gpt_calls[1][0] if m.get("role") == "tool")
    assert "蓝莓派" in tool_msg["content"]

    # 2. DeepSeek channel (integrated_group): use group 102 to avoid prior GPT turn in conversation history
    env.store.upsert_memories(
        102,
        [
            {
                "topic": "秘密暗号聚会",
                "category": "decision",
                "summary": "上个月大家约定暗号是草莓塔。",
                "keywords": ["暗号", "草莓塔", "聚会"],
                "speakers": [201],
                "speaker_names": ["阿明"],
            }
        ],
    )
    ds_calls = []

    async def ds_complete_message(messages, **kwargs):
        ds_calls.append((list(messages), dict(kwargs)))
        if len(ds_calls) == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "ds_mem_1", "type": "function", "function": {"name": "search_group_memory", "arguments": json.dumps({"query": "聚会暗号"})}}
                ],
            }
        return {"role": "assistant", "content": "暗号是草莓塔呀。"}

    router.chat.backends.set_group(102, "deepseek")
    router.group_history = SimpleNamespace(configured=True, fetch=AsyncMock(return_value=GroupContext("800:group:102", ())))
    router.chat.llm = SimpleNamespace(
        configured=True,
        complete=AsyncMock(return_value="暗号是草莓塔呀。"),
        complete_message=AsyncMock(side_effect=ds_complete_message),
    )
    ds_reply = await router.handle(Request(800, 201, "group", 102, "别联网，上次聚会暗号是什么", addressed=True, nickname="阿明", message_id=11))
    assert "草莓塔" in ds_reply
    ds_first_prompt = "\n".join(m["content"] for m in ds_calls[0][0] if isinstance(m.get("content"), str))
    assert "草莓塔" not in ds_first_prompt
    assert any(t["function"]["name"] == "search_group_memory" for t in ds_calls[0][1]["tools"])
    ds_second_prompt = "\n".join(m["content"] for m in ds_calls[1][0] if isinstance(m.get("content"), str))
    assert "草莓塔" in ds_second_prompt


def test_admin_workspace_memory_endpoints_no_llm(env):
    env.store.upsert_memories(
        101,
        [
            {"topic": "年度团建", "category": "event", "summary": "定在苏州阳澄湖。", "keywords": ["阳澄湖"], "speakers": [201], "speaker_names": ["小明"]},
            {"topic": "常见口头禅", "category": "meme", "summary": "这把绝对能赢。", "keywords": ["口头禅"], "speakers": [202], "speaker_names": ["小红"]},
        ],
    )
    from services.admin_web import workspace as ws_mod
    from fastapi import FastAPI, HTTPException

    def deny_auth():
        raise HTTPException(401, "未登录")

    unauth_app = FastAPI()
    ws_mod.install(unauth_app, env.s, env.db, deny_auth)
    assert TestClient(unauth_app).get("/api/workspace/groups/101/memories").status_code == 401

    test_app = FastAPI()
    ws_mod.install(test_app, env.s, env.db, lambda: True)
    authed = TestClient(test_app)

    # Forbidden unallowed group
    assert authed.get("/api/workspace/groups/999/memories").status_code == 403

    data = authed.get("/api/workspace/groups/101/memories?query=阳澄湖").json()
    assert data["long"]["total"] == 1
    mid = data["long"]["items"][0]["id"]

    assert authed.delete(f"/api/workspace/groups/101/memories/{mid}").json() == {"ok": True}
    assert authed.get("/api/workspace/groups/101/memories").json()["long"]["total"] == 1

    assert authed.post("/api/workspace/groups/101/memories/clear-short").json() == {"ok": True}
    assert authed.post("/api/workspace/groups/101/memories/clear-long").json() == {"ok": True}
    assert authed.get("/api/workspace/groups/101/memories").json()["long"]["total"] == 0
    assert env.llm.complete.await_count == 0


async def test_clear_long_aborts_inflight_ltm_writeback(env):
    for i in range(52):
        env.archive.offer(
            Request(800, 201, "group", 101, f"话题 {i}", addressed=False, message_id=i + 1, nickname="阿明", message_time=env.now[0] - 500 + i)
        )

    async def race(*args, **kwargs):
        # Owner clears ONLY long-term memory while compaction is in flight
        env.store.reset_group(101)
        return json.dumps({
            "segment_summary": "本批短期摘要保留。",
            "rolling_summary": "本批短期摘要保留。",
            "long_term_memories": [
                {"topic": "旧长期记忆", "category": "event", "summary": "清空后绝不能重新写入。", "keywords": ["旧"], "participants": ["阿明"]}
            ],
        })

    env.llm.complete.side_effect = race
    await env.archive.tick()
    assert env.store.has_memories(101) is False
    assert env.store.list_items(101)["total"] == 0


async def test_ltm_feature_switch_blocks_writes_inflight_and_tool_access(env):
    env.store.upsert_memories(
        101,
        [{"topic": "原有决定", "category": "decision", "summary": "原有内容。", "keywords": ["决定"], "speakers": [201], "speaker_names": ["阿明"]}],
    )
    chat = SimpleNamespace(settings=env.s, db=env.db, group_memory=env.store)
    group_scope = ConversationScope(800, "group", 101)
    assert GroupMemoryTool(chat, group_scope).enabled is True

    # Turning off persisted switch immediately disables tool AND prevents in-flight writes
    env.db.set_state("features", "group_long_term_memory", False)
    assert GroupMemoryTool(chat, group_scope).enabled is False

    for i in range(52):
        env.archive.offer(
            Request(800, 201, "group", 101, f"讨论 {i}", addressed=False, message_id=i + 1, nickname="阿明", message_time=env.now[0] - 500 + i)
        )
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "短期摘要。",
        "rolling_summary": "短期摘要。",
        "long_term_memories": [
            {"topic": "关闭期间不应写入", "category": "event", "summary": "开关关闭仍写入就错了。", "keywords": ["禁止"], "participants": ["阿明"]}
        ],
    })
    await env.archive.tick()
    assert env.store.list_items(101)["total"] == 1  # Only pre-existing item


def test_privacy_redaction_in_ltm_topic_keywords_participants_and_tool_output(env):
    env.store.upsert_memories(
        101,
        [
            {
                "topic": "联系QQ 123456789 讨论",
                "category": "event",
                "summary": "找 @987654321 和 123456789 确认细节。",
                "keywords": ["123456789", "QQ:987654321", "聚餐"],
                "speakers": [123456789, 987654321],
                "speaker_names": ["123456789", "阿明 987654321", "小红"],
                "start_at": env.now[0] - 100,
                "end_at": env.now[0] - 50,
            }
        ],
    )
    hits = env.store.search(101, "聚餐")
    assert len(hits) == 1
    dumped = json.dumps(hits, ensure_ascii=False)
    assert "123456789" not in dumped
    assert "987654321" not in dumped
    listed = env.store.list_items(101)
    assert "123456789" not in json.dumps(listed, ensure_ascii=False)
    assert "987654321" not in json.dumps(listed, ensure_ascii=False)


def test_ltm_tracks_all_participants_beyond_12_and_50_for_member_reset(env):
    # 60 distinct speakers (beyond old limit=50)
    speakers = [5000 + i for i in range(60)]
    names = [f"成员{i}" for i in range(60)]
    env.store.upsert_memories(
        101,
        [
            {
                "topic": "大型活动",
                "category": "event",
                "summary": "60 人参加活动。",
                "keywords": ["活动"],
                "speakers": speakers,
                "speaker_names": names,
                "start_at": env.now[0] - 100,
                "end_at": env.now[0] - 50,
            }
        ],
    )
    assert env.store.has_memories(101) is True
    # Reset the 59th participant (uid=5058, beyond old limit=50 and display limit=12!)
    removed = env.store.reset_member(101, 5058)
    assert removed == 1
    assert env.store.has_memories(101) is False


async def test_admin_web_delete_enforces_origin_and_csrf(env):
    import httpx
    from services.admin_web.auth import password_hash
    from services.admin_web.server import AdminConfig, create_app

    origin = "https://admin.example"
    password = "synthetic-admin-password"
    encoded = password_hash(password)
    app = create_app(
        env.tmp_path,
        AdminConfig(origin, encoded),
        settings=env.s,
        backend=SimpleNamespace(db=env.db),
        clock=lambda: env.now[0],
    )
    env.store.upsert_memories(
        101,
        [{"topic": "待删记忆", "category": "event", "summary": "CSRF 测试条目。", "keywords": ["CSRF"], "speakers": [201], "speaker_names": ["阿明"]}],
    )
    mid = env.store.list_items(101)["items"][0]["id"]
    path = f"/api/workspace/groups/101/memories/{mid}"

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
        login_res = await client.post("/api/login", json={"password": password}, headers={"Origin": origin})
        assert login_res.status_code == 200
        csrf = login_res.json()["csrf_token"]

        # Missing Origin -> 403
        assert (await client.delete(path, headers={"X-CSRF-Token": csrf})).status_code == 403
        # Wrong Origin -> 403
        assert (await client.delete(path, headers={"Origin": "https://evil.example", "X-CSRF-Token": csrf})).status_code == 403
        # Missing CSRF -> 403
        assert (await client.delete(path, headers={"Origin": origin})).status_code == 403
        # Wrong CSRF -> 403
        assert (await client.delete(path, headers={"Origin": origin, "X-CSRF-Token": "wrong"})).status_code == 403
        # Memory still intact
        assert env.store.list_items(101)["total"] == 1

        # Valid Origin + valid CSRF -> 200
        ok = await client.delete(path, headers={"Origin": origin, "X-CSRF-Token": csrf})
        assert ok.status_code == 200
        assert ok.json() == {"ok": True}
        assert env.store.list_items(101)["total"] == 0


def test_long_term_memory_merge_preserves_both_old_and_new_details(env):
    old_detail = "周六晚上在江边烧烤，阿明负责带炭火和炉子，大家六点在地铁口集合"
    new_detail = "小红临时补充负责买饮料和冰块，另外怕下雨准备了备用室内的烧烤店方案"
    env.store.upsert_memories(
        101,
        [{"topic": "周末烧烤计划", "category": "decision", "summary": old_detail, "keywords": ["烧烤"], "speakers": [201], "speaker_names": ["阿明"], "start_at": env.now[0] - 3600, "end_at": env.now[0] - 3000}],
    )
    # Second summary is slightly longer, previously overwriting old_detail entirely!
    env.store.upsert_memories(
        101,
        [{"topic": "周末烧烤计划", "category": "decision", "summary": new_detail, "keywords": ["饮料"], "speakers": [202], "speaker_names": ["小红"], "start_at": env.now[0] - 2000, "end_at": env.now[0] - 1000}],
    )
    merged = env.store.list_items(101)["items"][0]["summary"]
    assert "阿明负责带炭火和炉子" in merged
    assert "小红临时补充负责买饮料和冰块" in merged


async def test_ltm_associates_all_mentioned_and_evidenced_members_for_reset_me(env):
    # Case 1: summary mentions both 阿明 and 小红, model omits 小红 from participants
    env.archive.offer(Request(800, 201, "group", 101, "周末去东湖骑行吗", addressed=False, message_id=1, nickname="阿明", message_time=env.now[0] - 500))
    env.archive.offer(Request(800, 202, "group", 101, "可以呀，我带头盔", addressed=False, message_id=2, nickname="小红", message_time=env.now[0] - 499))
    for i in range(50):
        env.archive.offer(Request(800, 203, "group", 101, f"无关闲聊 {i}", addressed=False, message_id=10 + i, nickname="老张", message_time=env.now[0] - 400 + i))

    env.llm.complete.return_value = json.dumps({
        "segment_summary": "阿明和小红商量东湖骑行。",
        "rolling_summary": "阿明和小红商量东湖骑行。",
        "long_term_memories": [
            {
                "topic": "东湖骑行约定",
                "category": "decision",
                "summary": "阿明和小红商量周末去东湖骑行。",
                "keywords": ["东湖", "骑行"],
                "participants": ["阿明"],
                "evidence_seqs": [1],
            }
        ],
    })
    await env.archive.tick()
    assert env.store.has_memories(101) is True
    # Resetting 小红 (202) MUST delete the memory even though LLM omitted 小红 from participants & evidence_seqs!
    env.archive.reset_member(101, 202)
    assert env.store.has_memories(101) is False

    # Case 2: full source batch human speakers drive reset linkage; display names stay model-confirmed only
    env.now[0] += 130
    env.archive.reset_group(101, clear_long_term=True)
    env.archive.offer(Request(800, 201, "group", 101, "我买了一辆新公路车", addressed=False, message_id=101, nickname="阿明", message_time=env.now[0] - 500))
    for i in range(50):
        env.archive.offer(Request(800, 203, "group", 101, f"今天天气真好 {i}", addressed=False, message_id=110 + i, nickname="老张", message_time=env.now[0] - 400 + i))

    env.llm.complete.return_value = json.dumps({
        "segment_summary": "阿明买了公路车。",
        "rolling_summary": "阿明买了公路车。",
        "long_term_memories": [
            {
                "topic": "阿明新车",
                "category": "event",
                "summary": "阿明买了一辆新公路车。",
                "keywords": ["公路车"],
                "participants": ["阿明"],
                "evidence_seqs": [1],
            }
        ],
    })
    await env.archive.tick()
    items = env.store.list_items(101)["items"]
    assert len(items) == 1
    assert items[0]["participants"] == ["阿明"]
    # Outsider not in the compacted batch does not clear the memory
    env.archive.reset_member(101, 204)
    assert env.store.has_memories(101) is True
    # Any human member in the compacted source batch clears derived LTM
    env.archive.reset_member(101, 203)
    assert env.store.has_memories(101) is False


def test_repeated_search_rechecks_expiration_without_charging_again(env):
    env.store.upsert_memories(101, [
        {"topic": "短暂活动", "summary": "限时集合", "expires_at": env.now[0]+1},
        {"topic": "普通聚会", "summary": "地点在江边"},
    ])
    tool = GroupMemoryTool(SimpleNamespace(settings=env.s, db=env.db, group_memory=env.store),
                           ConversationScope(800, "group", 101))
    assert tool.call({"query": "短暂活动"})["total"] == 1
    env.now[0] += 2
    assert tool.call({"query": "短暂活动"})["total"] == 0
    assert tool.searches == tool.hits == 1


def test_group_memory_tool_cache_invalidates_after_delete_while_other_memories_remain(env):
    env.store.upsert_memories(
        101,
        [
            {"topic": "火锅聚餐", "category": "event", "summary": "周六去吃了火锅。", "keywords": ["火锅"], "speakers": [201], "speaker_names": ["阿明"]},
            {"topic": "烧烤决定", "category": "decision", "summary": "下周去烧烤。", "keywords": ["烧烤"], "speakers": [202], "speaker_names": ["小红"]},
        ],
    )
    items = env.store.list_items(101)["items"]
    hotpot_id = next(i["id"] for i in items if i["topic"] == "火锅聚餐")

    chat = SimpleNamespace(settings=env.s, db=env.db, group_memory=env.store)
    tool = GroupMemoryTool(chat, ConversationScope(800, "group", 101))
    first = tool.call({"query": "火锅"})
    assert first["ok"] is True and first["total"] == 1

    # Delete ONLY hotpot while BBQ remains in DB
    assert env.store.delete_item(101, hotpot_id) is True
    assert env.store.has_memories(101) is True

    second = tool.call({"query": "火锅"})
    assert second["ok"] is True and second["total"] == 0


async def test_ltm_single_char_nickname_and_display_name_consistency_on_reset(env):
    # Case A: single-char CJK nickname "龙" and single-char ASCII nickname "K" mentioned in summary, omitted from participants
    env.archive.offer(Request(800, 201, "group", 101, "周末去打球吗", addressed=False, message_id=1, nickname="龙", message_time=env.now[0] - 500))
    env.archive.offer(Request(800, 202, "group", 101, "算我一个", addressed=False, message_id=2, nickname="K", message_time=env.now[0] - 499))
    for i in range(50):
        env.archive.offer(Request(800, 203, "group", 101, f"闲聊 {i}", addressed=False, message_id=10 + i, nickname="阿明", message_time=env.now[0] - 400 + i))

    env.llm.complete.return_value = json.dumps({
        "segment_summary": "龙和K约好打球。",
        "rolling_summary": "龙和K约好打球。",
        "long_term_memories": [
            {
                "topic": "周末打球",
                "category": "decision",
                "summary": "龙和K约好周末去打球。",
                "keywords": ["打球"],
                "participants": [],
                "evidence_seqs": [1],
            }
        ],
    })
    await env.archive.tick()
    assert env.store.has_memories(101) is True
    # Resetting K (202) MUST remove the memory even though K is a single-char nickname & omitted from participants/evidence_seqs!
    env.archive.reset_member(101, 202)
    assert env.store.has_memories(101) is False

    # Case A2: resetting single-char CJK nickname "龙" (201) when omitted from participants/evidence_seqs
    env.now[0] += 130
    env.archive.reset_group(101, clear_long_term=True)
    env.archive.offer(Request(800, 201, "group", 101, "周末去打球吗", addressed=False, message_id=201, nickname="龙", message_time=env.now[0] - 500))
    env.archive.offer(Request(800, 202, "group", 101, "好呀", addressed=False, message_id=202, nickname="K", message_time=env.now[0] - 499))
    for i in range(50):
        env.archive.offer(Request(800, 203, "group", 101, f"闲聊 {i}", addressed=False, message_id=210 + i, nickname="阿明", message_time=env.now[0] - 400 + i))
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "龙和K约球。",
        "rolling_summary": "龙和K约球。",
        "long_term_memories": [
            {
                "topic": "约球计划",
                "category": "decision",
                "summary": "龙和K周日打球。",
                "keywords": ["打球"],
                "participants": [],
                "evidence_seqs": [2],
            }
        ],
    })
    await env.archive.tick()
    assert env.store.has_memories(101) is True
    env.archive.reset_member(101, 201)
    assert env.store.has_memories(101) is False

    # Case B: display list must NOT fall back to batch_names[:8] when no name matches
    env.now[0] += 130
    env.archive.reset_group(101, clear_long_term=True)
    env.archive.offer(Request(800, 201, "group", 101, "分享一个工具链接", addressed=False, message_id=301, nickname="", message_time=env.now[0] - 500))
    for i in range(50):
        env.archive.offer(Request(800, 202, "group", 101, f"无关消息 {i}", addressed=False, message_id=310 + i, nickname="小红", message_time=env.now[0] - 400 + i))
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "有人分享了工具。",
        "rolling_summary": "有人分享了工具。",
        "long_term_memories": [
            {
                "topic": "工具链接",
                "category": "knowledge",
                "summary": "有人分享了一个效率工具链接。",
                "keywords": ["工具"],
                "participants": [],
                "evidence_seqs": [1],
            }
        ],
    })
    await env.archive.tick()
    items = env.store.list_items(101)["items"]
    assert len(items) == 1
    assert items[0]["participants"] == []

    # Case C: incomplete evidence_seqs + empty participants -> conservative speaker link, NO misleading display fallback
    env.now[0] += 130
    env.archive.reset_group(101, clear_long_term=True)
    env.archive.offer(Request(800, 201, "group", 101, "神秘讨论", addressed=False, message_id=401, nickname="", message_time=env.now[0] - 500))
    for i in range(50):
        env.archive.offer(Request(800, 202, "group", 101, f"其他消息 {i}", addressed=False, message_id=410 + i, nickname="小红", message_time=env.now[0] - 400 + i))
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "神秘讨论。",
        "rolling_summary": "神秘讨论。",
        "long_term_memories": [
            {
                "topic": "神秘话题",
                "category": "discussion",
                "summary": "出现了一段神秘讨论。",
                "keywords": ["神秘"],
                "participants": [],
                "evidence_seqs": [],
            }
        ],
    })
    await env.archive.tick()
    items = env.store.list_items(101)["items"]
    assert len(items) == 1
    assert items[0]["participants"] == []
    env.archive.reset_member(101, 202)
    assert env.store.has_memories(101) is False


@pytest.mark.parametrize("bad_participants", [[], "阿明", None])
async def test_ltm_empty_participants_with_partial_evidence_uses_conservative_link(env, bad_participants):
    # Two members discuss together; model cites only seq 1, uses pronoun for member 2, omits/corrupts participants.
    env.archive.offer(Request(800, 201, "group", 101, "周末去爬山吗", addressed=False, message_id=1, nickname="阿明", message_time=env.now[0] - 500))
    env.archive.offer(Request(800, 202, "group", 101, "我也去，带点干粮", addressed=False, message_id=2, nickname="小红", message_time=env.now[0] - 499))
    for i in range(50):
        env.archive.offer(Request(800, 203, "group", 101, f"闲聊 {i}", addressed=False, message_id=10 + i, nickname="路人", message_time=env.now[0] - 400 + i))

    payload = {
        "segment_summary": "阿明和另一位群友约好爬山。",
        "rolling_summary": "阿明和另一位群友约好爬山。",
        "long_term_memories": [
            {
                "topic": "周末爬山约定",
                "category": "decision",
                "summary": "阿明和另一位群友约好周末去爬山。",
                "keywords": ["爬山"],
                "participants": bad_participants,
                "evidence_seqs": [1],
            }
        ],
    }
    env.llm.complete.return_value = json.dumps(payload)
    await env.archive.tick()
    items = env.store.list_items(101)["items"]
    assert len(items) == 1
    assert items[0]["participants"] == []
    # Resetting the second member (202, referred to only by pronoun) MUST erase the memory!
    env.archive.reset_member(101, 202)
    assert env.store.has_memories(101) is False


async def test_ltm_separates_batch_reset_linkage_from_display_participants(env):
    for j in range(50):
        env.archive.offer(
            Request(
                800,
                202 if j == 1 else 201,
                "group",
                101,
                "我负责订票" if j == 1 else "周五出发",
                addressed=False,
                message_id=j + 1,
                nickname="红" if j == 1 else "小明",
                message_time=env.now[0] - 100 + j,
            )
        )
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "周五出发，红负责订票",
        "rolling_summary": "周五出发，红负责订票",
        "long_term_memories": [
            {
                "topic": "安排",
                "category": "decision",
                "summary": "小明周五出发，另一位负责订票",
                "participants": ["小明"],
                "evidence_seqs": [1],
                "keywords": ["订票"],
            }
        ],
    })
    await env.archive.tick()
    items = env.store.list_items(101)["items"]
    assert len(items) == 1
    assert items[0]["participants"] == ["小明"]
    assert len(env.store.search(101, "订票")) == 1

    # Non-batch member reset leaves memory intact
    env.archive.reset_member(101, 299)
    assert len(env.store.search(101, "订票")) == 1

    # Batch member omitted via pronoun MUST be cleared on reset me
    env.archive.reset_member(101, 202)
    assert env.store.search(101, "订票") == []
    assert env.store.has_memories(101) is False


async def test_ltm_cross_batch_reset_clears_inherited_member_with_isolation(env):
    router = Router(env.s, env.db, llm=env.llm)
    # Seed an independent memory for the same member (202) in another group (102)
    env.store.upsert_memories(
        102,
        [
            {
                "topic": "二群计划",
                "category": "decision",
                "summary": "小红下周在二群组织聚餐",
                "keywords": ["二群", "小红"],
                "speakers": [202],
                "speaker_names": ["小红"],
            }
        ],
    )

    # Batch 1 in group 101: 202 ("小红") + 201 ("小明")
    for i in range(50):
        first = i < 10
        env.archive.offer(
            Request(
                800,
                202 if first else 201,
                "group",
                101,
                "我来订票" if first else "就按她说的办，周五出发",
                addressed=False,
                message_id=i + 1,
                nickname="小红" if first else "小明",
                message_time=env.now[0] - 100 + i,
            )
        )
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "小红提议自己订票",
        "rolling_summary": "小红提议自己订票",
        "long_term_memories": [],
    })
    await env.archive.tick()

    # Batch 2 in group 101: ONLY 201 ("小明"); LLM inherits "小红" from recent_segments
    env.now[0] += 130
    for j in range(10):
        env.archive.offer(
            Request(
                800,
                201,
                "group",
                101,
                "周五出发",
                addressed=False,
                message_id=j + 60,
                nickname="小明",
                message_time=env.now[0] - 100 + j,
            )
        )

    async def reply(messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        assert {m["speaker"] for m in payload["messages"]} == {"小明"}
        previous = "".join(s["summary"] for s in payload.get("recent_segments", []))
        agreed = "周五出发" + ("，小红负责订票" if "小红" in previous else "")
        return json.dumps({
            "segment_summary": "小明确认周五出发",
            "rolling_summary": agreed,
            "long_term_memories": [
                {
                    "topic": "出行安排",
                    "summary": agreed,
                    "category": "decision",
                    "keywords": ["出发"],
                    "participants": ["小明"],
                    "evidence_seqs": [1],
                }
            ],
        })

    env.llm.complete.side_effect = reply
    await env.archive.tick()

    items = env.store.list_items(101)["items"]
    assert len(items) == 1
    # Display list remains strictly model-confirmed only
    assert items[0]["participants"] == ["小明"]
    assert len(env.store.search(101, "小红")) == 1

    # Non-source member reset leaves memory untouched
    env.archive.reset_member(101, 209)
    assert len(env.store.search(101, "小红")) == 1
    assert env.store.has_memories(101) is True

    # Cross-batch member reset via #memory reset me clears both LTM and short-term summary in 101
    await router.handle(Request(800, 202, "group", 101, "#memory reset me", addressed=True, message_id=999))
    assert env.store.search(101, "小红") == []
    assert env.store.search(101, "周五") == []
    assert env.store.has_memories(101) is False
    assert "小红" not in env.archive.get_summary(101)

    # Group 102 remains isolated and untouched
    assert env.store.has_memories(102) is True
    assert len(env.store.search(102, "小红")) == 1


async def test_ltm_cross_batch_inflight_compaction_discarded_on_concurrent_member_reset(env):
    # Batch 1: 202 ("小红") + 201 ("小明")
    for i in range(50):
        first = i < 10
        env.archive.offer(
            Request(
                800,
                202 if first else 201,
                "group",
                101,
                "我来订票" if first else "就按她说的办",
                addressed=False,
                message_id=i + 1,
                nickname="小红" if first else "小明",
                message_time=env.now[0] - 100 + i,
            )
        )
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "小红提议自己订票",
        "rolling_summary": "小红提议自己订票",
        "long_term_memories": [],
    })
    await env.archive.tick()

    # Batch 2: ONLY 201 ("小明")
    env.now[0] += 130
    for j in range(10):
        env.archive.offer(
            Request(
                800,
                201,
                "group",
                101,
                "周五出发",
                addressed=False,
                message_id=j + 60,
                nickname="小明",
                message_time=env.now[0] - 100 + j,
            )
        )

    async def race_reset(messages, **kwargs):
        env.archive.reset_member(101, 202)
        return json.dumps({
            "segment_summary": "小明确认周五出发",
            "rolling_summary": "周五出发，小红负责订票",
            "long_term_memories": [
                {
                    "topic": "出行安排",
                    "summary": "周五出发，小红负责订票",
                    "category": "decision",
                    "keywords": ["出发"],
                    "participants": ["小明"],
                    "evidence_seqs": [1],
                }
            ],
        })

    env.llm.complete.side_effect = race_reset
    await env.archive.tick()

    # Stale in-flight compaction must be rejected
    assert env.store.has_memories(101) is False
    assert env.store.search(101, "小红") == []
    assert "小红" not in env.archive.get_summary(101)
    assert env.archive.status(101)["buffered_count"] == 50

    # Subsequent compaction runs cleanly without any historical "小红" segment
    env.now[0] += 130
    async def clean_reply(messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        assert payload.get("recent_segments") == []
        return json.dumps({
            "segment_summary": "小明确认周五出发",
            "rolling_summary": "小明确认周五出发",
            "long_term_memories": [
                {
                    "topic": "出行安排",
                    "summary": "小明确认周五出发",
                    "category": "decision",
                    "keywords": ["出发"],
                    "participants": ["小明"],
                    "evidence_seqs": [1],
                }
            ],
        })

    env.llm.complete.side_effect = clean_reply
    await env.archive.tick()
    assert env.store.has_memories(101) is True
    assert env.store.search(101, "小红") == []
    assert len(env.store.search(101, "周五")) == 1
    assert "小红" not in env.archive.get_summary(101)


async def test_ltm_and_short_summary_do_not_reappear_across_multiple_batches_after_reset(env):
    router = Router(env.s, env.db, llm=env.llm)

    # Batch 1: 202 ("小红") + 201 ("小明")
    for i in range(50):
        first = i < 10
        env.archive.offer(
            Request(
                800,
                202 if first else 201,
                "group",
                101,
                "我来订票" if first else "就按她说的办，周五出发",
                addressed=False,
                message_id=i + 1,
                nickname="小红" if first else "小明",
                message_time=env.now[0] - 100 + i,
            )
        )
    env.llm.complete.return_value = json.dumps({
        "segment_summary": "小红提议自己订票",
        "rolling_summary": "小红提议自己订票",
        "long_term_memories": [],
    })
    await env.archive.tick()

    # Adversarial LLM copies "小红" into segment_summary, rolling_summary, AND LTM
    # whenever "小红" appears in recent_segments.
    captured_recent: list[str] = []

    async def adversarial_reply(messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        assert {m["speaker"] for m in payload["messages"]} == {"小明"}
        previous = "".join(s["summary"] for s in payload.get("recent_segments", []))
        captured_recent.append(previous)
        agreed = "周五出发" + ("，小红负责订票" if "小红" in previous else "")
        return json.dumps({
            "segment_summary": agreed,
            "rolling_summary": agreed,
            "long_term_memories": [
                {
                    "topic": "出行安排",
                    "summary": agreed,
                    "category": "decision",
                    "keywords": ["出发"],
                    "participants": ["小明"],
                    "evidence_seqs": [1],
                }
            ],
        })

    env.llm.complete.side_effect = adversarial_reply

    # Batch 2: ONLY 201 ("小明")
    env.now[0] += 130
    for j in range(10):
        env.archive.offer(
            Request(
                800,
                201,
                "group",
                101,
                "周五出发",
                addressed=False,
                message_id=60 + j,
                nickname="小明",
                message_time=env.now[0] - 100 + j,
            )
        )
    await env.archive.tick()

    # Stored segment 2 MUST be source-isolated (no "小红", no uid 202)
    with env.db.connect() as conn:
        segs = json.loads(
            conn.execute(
                "SELECT segments_json FROM group_context_archives WHERE bot=? AND gid=?",
                (800, 101),
            ).fetchone()["segments_json"]
        )
    assert len(segs) == 2
    assert "小红" not in segs[1]["text"]
    assert "周五出发" in segs[1]["text"]
    assert 202 not in segs[1]["speakers"]

    items = env.store.list_items(101)["items"]
    assert len(items) == 1
    assert items[0]["participants"] == ["小明"]
    assert "小红" in items[0]["summary"]

    # Member 202 executes #memory reset me
    await router.handle(Request(800, 202, "group", 101, "#memory reset me", addressed=True, message_id=999))
    assert env.store.search(101, "小红") == []
    assert env.store.has_memories(101) is False
    short_after_reset = env.archive.get_summary(101)
    assert "小红" not in short_after_reset
    assert "周五出发" in short_after_reset

    # Continue compacting 3 more batches (Batches 3, 4, 5): "小红" must NEVER reappear
    for batch_idx in range(3):
        captured_recent.clear()
        env.now[0] += 130
        base_id = 100 + batch_idx * 20
        for j in range(10):
            env.archive.offer(
                Request(
                    800,
                    201,
                    "group",
                    101,
                    f"第{batch_idx + 3}次确认周五出发",
                    addressed=False,
                    message_id=base_id + j,
                    nickname="小明",
                    message_time=env.now[0] - 100 + j,
                )
            )
        await env.archive.tick()
        assert all("小红" not in prev for prev in captured_recent)
        assert env.store.search(101, "小红") == []
        assert "小红" not in env.archive.get_summary(101)
        assert len(env.store.search(101, "周五")) == 1
        with env.db.connect() as conn:
            segs = json.loads(
                conn.execute(
                    "SELECT segments_json FROM group_context_archives WHERE bot=? AND gid=?",
                    (800, 101),
                ).fetchone()["segments_json"]
            )
        assert all("小红" not in s["text"] for s in segs)
        assert all(202 not in s.get("speakers", []) for s in segs)



def memory_client(env):
    from fastapi import FastAPI
    from services.admin_web import workspace as ws

    app = FastAPI()
    ws.install(app, env.s, env.db, lambda: True)
    return TestClient(app)


def test_memory_layers_filter_shared_provenance_not_names_or_current_chats(env):
    import time
    from packages.core.admin_workspace import WorkspaceStore
    from packages.core.profile_memory import empty_document

    work = WorkspaceStore(env.s, env.db)
    work.cached("members:101", [{"id": "203", "name": "暂无画像"}])
    work.profiles.import_bundle({"groups": {
        "101": {"enabled": True, "members": [
            {"user_id": 201, "nickname": "重名", "bio": "人工资料", "aliases": ["小点"]},
            {"user_id": 202, "nickname": "重名", "bio": "另一位的资料"},
        ]},
        "102": {"enabled": True, "members": [{"user_id": 201, "nickname": "别群昵称", "bio": "别群资料"}]},
    }})
    doc = empty_document()
    fact = dict(text="喜欢咖啡", kind="fact", pinned=False, updated_at=1, source="self",
                status="active", evidence=[{"quote": "不应展示证据原文"}])
    doc["facts"] = [fact, dict(fact, status="deleted", text="删除内容"), dict(fact, text="已过期", expires_at=2),
                    dict(fact, status="candidate", text="未确认内容")]
    doc["history"].update(summary="以前喜欢喝茶。", items=[dict(fact, id="h", text="从前爱看电影")])
    now = time.time()
    segments = [
        {"speakers": [201], "start_at": now-90000, "end_at": now-20, "text": "过期分段"},
        {"speakers": [202], "end_at": now-90, "text": "无关分段"},
        {"speakers": [201, 202], "end_at": now-45, "text": "共享郊游安排", "speaker_names": ["重名"]},
    ]
    with env.db.transaction() as conn:
        conn.execute("INSERT INTO profile_documents VALUES(800,101,201,?)", (json.dumps(doc),))
        conn.execute("INSERT INTO profile_documents VALUES(999,101,201,?)", (json.dumps(empty_document()),))
        conn.execute("INSERT INTO group_context_archives(bot,gid,summary,segments_json) VALUES(800,101,?,?)",
                     ("全群汇总", json.dumps(segments)))
        conn.execute("INSERT INTO group_context_buffer(bot,gid,message_id,speaker_id,speaker_name,role,text,at) "
                     "VALUES(800,101,'a',201,'重名','user','最近发言原文',?)", (now,))
    env.store.upsert_memories(101, [
        dict(topic="共同计划", summary="周六出发", speakers=[201,202], speaker_names=["其他人"], category="decision"),
        dict(topic="另一项目", summary="肖像画", speakers=[202], speaker_names=["重名"]),
        dict(topic="历史来源", summary="暑假行程", speakers=[2010], speaker_names=[]),
    ])
    env.store.upsert_memories(102,[dict(topic="别群计划", summary="不显示", speakers=[201])])
    client = memory_client(env)
    path = "/api/workspace/groups/101/memories"
    all_rows = client.get(path).json()
    assert all_rows["members"]["count"] == 4
    assert all_rows["long"]["total"] == 3
    assert len(all_rows["short"]["segments"]) == 2
    assert "最近发言原文" not in str(all_rows)
    found = client.get(path, params={"member_query": "小点"}).json()["members"]
    assert found["total"] == 1 and found["items"][0]["id"] == "201"
    assert found["items"][0]["short_count"] == found["items"][0]["long_count"] == 1
    view = client.get(path, params={"member": "201"}).json()
    assert view["member"]["id"] == "201" and "members" not in view
    assert view["profile"]["bio"] == "人工资料"
    assert [a["text"] for a in view["profile"]["active"]] == ["喜欢咖啡"]
    assert view["profile"]["history_summary"] == "以前喜欢喝茶。"
    assert view["profile"]["history"][0]["text"] == "从前爱看电影"
    assert not view["short"]["summary"]
    assert [a["text"] for a in view["short"]["segments"]] == ["共享郊游安排"]
    assert [a["topic"] for a in view["long"]["items"]] == ["共同计划"]
    for value in ("别群", "全群汇总", "无关分段", "过期分段", "删除内容", "未确认内容", "已过期",
                  "另一位的资料", "不应展示证据原文", "最近发言原文", "speakers", "evidence"):
        assert value not in str(view)
    assert client.get(path+"?member=2010").json()["long"]["total"] == 1
    empty = client.get(path+"?member=203").json()
    assert not empty["short"]["segments"] and not empty["long"]["items"] and not empty["profile"]["active"]
    assert client.get(path+"?member=998").status_code == 404
    assert client.get(path+"?member=0").status_code == 400
    assert client.get(path+"?member=bad").status_code == 400
    assert client.get(path+"?member_offset=-1").status_code == 400
    assert client.get("/api/workspace/groups/102/memories?member=201").json()["profile"]["bio"] == "别群资料"
    env.db.set_state("access", "groups", [102])
    assert client.get(path+"?member=201").status_code == 403
    env.llm.complete.assert_not_awaited()
    env.llm.complete_message.assert_not_awaited()


def test_memory_member_filter_precedes_pagination_search_and_reset(env):
    env.store.upsert_memories(101, [
        dict(topic=f"会议{i}", summary="重要议题", category="event", speakers=[201, 202])
        for i in range(35)
    ] + [dict(topic="会议讨论", summary="另一批次", category="event", speakers=[202])])
    client = memory_client(env)
    path = "/api/workspace/groups/101/memories"
    page = client.get(path+"?member=201&category=event&offset=30").json()["long"]
    assert page["total"] == 35 and len(page["items"]) == 5
    assert client.get(path+"?member=201&query=另一批次").json()["long"]["total"] == 0
    assert client.get(path+"?member=201&category=meme").json()["long"]["total"] == 0
    env.archive.reset_member(101,201)
    assert client.get(path+"?member=201").status_code == 404
    assert client.get(path+"?member=202").json()["long"]["total"] == 1
