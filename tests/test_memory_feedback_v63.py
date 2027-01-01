import json
from types import SimpleNamespace
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.router import Router, Request
from packages.core import memory_trace
from packages.core.chat import ConversationScope
from packages.core.group_history import GroupContext
from test_group_memory_tool import env as env
from test_memory_v2 import decision


def router(env):
    app = Router(env.s, env.db, llm=env.llm)
    app.chat.group_memory = env.store
    app.chat.interactions.clock = lambda: env.now[0]
    return app


def delivered(env, *, topic="游戏", text="我喜欢打CS", owner=201, uid=201, receipt="5555", other=None):
    claims = (
        [
            {
                "topic": topic,
                "summary": text,
                "category": "fact",
                "subjects": [owner],
                "publisher": owner,
                "speakers": [owner, 203],
                "evidence_speakers": [owner],
            }
        ]
        if not other
        else other
    )
    env.store.upsert_memories(101, claims)
    hits = tuple((i["id"], i["version"]) for i in env.store.list_items(101)["items"])
    draft = SimpleNamespace(memory_hits=hits, scope=ConversationScope(800, "group", 101), sender=uid)
    delivery = SimpleNamespace(id="d" + receipt, state="sent")
    with env.db.transaction() as conn:
        conn.execute(
            "INSERT INTO chat_deliveries(id,scope,sender,incoming,created_at,state,body_total,receipts)"
            "VALUES(?,'800:group:101',?,'8',?,'sent',1,?)",
            (delivery.id, uid, env.now[0] - 5, json.dumps([receipt])),
        )
        memory_trace.save(conn, draft, delivery, env.store)
    return hits


async def feedback(
    app, text="你记错了。", *, uid=201, gid=101, mid=300, reply=5555, action="wrong", target="F2", **extra
):
    req = Request(800, uid, "group", gid, text, message_id=mid, reply_message_id=reply, addressed=False, **extra)
    choice = {"action": action}
    if action not in {"chat", "clarify"}:
        choice.update(target=target, evidence=text)
    app.chat.llm.complete = AsyncMock(return_value=json.dumps(choice))
    await app.observe_group(req)
    return req.feedback


@pytest.mark.parametrize(
    "message,action",
    [("你记错了。", "wrong"), ("那是我开玩笑的。", "joke"), ("不是我说的，是小明说的。", "speaker")],
)
async def test_self_can_withdraw_only_own_item_without_attributing_to_a_third_party(env, message, action):
    app = router(env)
    key = delivered(env)[0][0]
    before = env.store.get_epoch(101)
    assert await feedback(app, message, action=action)
    assert (
        env.store.upsert_memories(101, [{"topic": "游戏", "summary": "过时的抽取"}], expected_epoch=before)
        == 0
    )
    assert not env.store.search(101, "游戏")
    assert "小明" not in str(env.store.history(101, key))
    assert len(env.store.history(101, key)) == 2
    await feedback(app, message)
    assert len(env.store.history(101, key)) == 2


async def test_other_member_cannot_invalidate_private_or_unrelated_facts(env):
    app = router(env)
    delivered(env)
    assert not await feedback(app, uid=203, reply=5566)
    assert not await feedback(app, gid=102, uid=203)
    assert "审核" in await feedback(app, uid=203)
    assert env.store.search(101, "游戏")
    assert await feedback(app, uid=900, mid=301)
    assert not env.store.search(101, "游戏")


async def test_cancellation_scoped_to_verified_event_and_version(env):
    app = router(env)
    delivered(env, other=[decision()])
    assert await feedback(app, "那个活动早就取消了。", action="cancel", uid=201)
    (row,) = env.store.search(101, "春游")
    assert row["event"]["state"] == "cancelled"
    assert not await feedback(app, "你记错了", uid=900, mid=400) or env.store.search(101, "春游")
    assert env.store.search(101, "春游")


async def test_preference_correction_preserves_history_and_changes_effective_value(env):
    app = router(env)
    key = delivered(env)[0][0]
    assert await feedback(app, "我现在已经不玩这个游戏了。", action="stopped")
    latest, old = env.store.history(101, key)
    assert "不再" in latest["summary"] and "喜欢打CS" not in latest["summary"]
    assert "喜欢打CS" in old["summary"]


async def test_ambiguous_correction_and_disabled_feedback_do_not_apply(env):
    app = router(env)
    delivered(env, other=[decision(), {"topic": "其他", "summary": "其他内容"}])
    assert "哪" in await feedback(app, action="clarify")
    assert len(env.store.list_items(101)["items"]) == 2
    env.db.set_state("chat_controls", "800:group:101", {"feedback": False})
    assert not await feedback(app, "那个活动早就取消了", mid=301)
    assert not await feedback(app, "你记错了", mid=302, forward_ids=("x",))


async def test_member_and_group_erasure_remove_provenance_and_pending_reviews(env):
    app = router(env)
    delivered(env)
    await feedback(app, uid=203)
    with closing(env.db.connect()) as c:
        assert c.execute("SELECT count(*) FROM group_memory_traces").fetchone()[0] == 1
        assert c.execute("SELECT count(*) FROM group_memory_reviews").fetchone()[0] == 1
        env.archive.reset_member(101, 203)
        assert c.execute("SELECT count(*) FROM group_memory_traces").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM group_memory_reviews").fetchone()[0] == 0


async def test_tool_refs_recorded_only_after_real_delivery(env):
    app = router(env)
    app.chat.backends.set_group(101, "gpt")
    app.group_history = SimpleNamespace(
        configured=True,
        fetch=AsyncMock(return_value=GroupContext("800:group:101", earlier_summary="这段讨论严禁存入诊断")),
    )
    env.db.set_state("chat_controls", "800", {"recall": False})
    env.store.upsert_memories(101, [decision()])
    app.chat.gpt_llm = SimpleNamespace(
        configured=True,
        model="gpt-test",
        complete=AsyncMock(),
        complete_message=AsyncMock(
            side_effect=[
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "t1",
                            "type": "function",
                            "function": {
                                "name": "get_group_event",
                                "arguments": json.dumps({"query": "春游"}),
                            },
                        }
                    ],
                },
                {"role": "assistant", "content": "春游定在周六了。"},
            ]
        ),
    )
    sent = []

    async def send(*args, **kwargs):
        sent.append(1)
        return {"message_id": 4444}

    req = Request(800, 201, "group", 101, "春游什么时候？", message_id=10)
    await app.handle(req, send=send)
    assert sent
    with closing(env.db.connect()) as conn:
        row = conn.execute("SELECT * FROM group_memory_traces").fetchone()
        assert row and "event" in row["refs"] and row["short_at"]
        assert "春游" not in repr(tuple(row)) and "这段讨论" not in repr(tuple(row))


async def test_unquoted_correction_never_reaches_past_a_different_reply(env):
    app = router(env)
    delivered(env)
    with env.db.transaction() as c:
        c.execute(
            "INSERT INTO chat_deliveries(id,scope,sender,incoming,created_at,state,body_total,receipts)"
            "VALUES('other','800:group:101',201,'9',?,'sent',1,'[888]')",
            (env.now[0] - 3,),
        )
    assert not await feedback(app, reply=None)
    assert env.store.has_memories(101)


async def test_owner_review_requires_current_version(env):
    from packages.core import memory_feedback
    from packages.core.profile_memory import ProfileError

    app = router(env)
    hit = delivered(env)[0]
    assert "审核" in await feedback(app, uid=203)
    assert env.store.manage_item(101, hit[0], "pin")
    with pytest.raises(ProfileError), env.db.transaction() as c:
        memory_feedback.review(c, env.store, 101, 1, True)
    assert env.store.has_memories(101)


async def test_ambiguous_receipt_with_other_untraced_delivery_is_not_actionable(env):
    app = router(env)
    delivered(env)
    with env.db.transaction() as conn:
        conn.execute(
            "INSERT INTO chat_deliveries(id,scope,sender,incoming,created_at,state,body_total,receipts) "
            "VALUES('other','800:group:101',201,'9',?,'sent',1,'[5555]')",
            (env.now[0] - 3,),
        )
    await feedback(app)
    assert env.store.has_memories(101)


async def test_delayed_event_cancellation_cannot_revive_expired_event(env):
    from packages.core import memory_feedback
    from packages.core.profile_memory import ProfileError

    app = router(env)
    delivered(env, other=[decision(expires_at=env.now[0] + 1)])
    assert "审核" in await feedback(app, "那个活动早就取消了。", action="cancel", uid=203)
    env.now[0] += 2
    assert not env.store.has_memories(101)
    with pytest.raises(ProfileError), env.db.transaction() as conn:
        memory_feedback.review(conn, env.store, 101, 1, True)
    assert not env.store.has_memories(101)


async def test_stale_sibling_cannot_disambiguate_a_generic_correction(env):
    app = router(env)
    delivered(env, other=[decision(), {"topic": "其他", "summary": "其他内容"}])
    other = next(r for r in env.store.list_items(101)["items"] if r["topic"] == "其他")
    assert env.store.manage_item(101, other["id"], "pin")
    assert not await feedback(app, "你记错了", uid=900)
    assert env.store.search(101, "春游")


async def test_first_person_feedback_cannot_offer_someone_elses_preference_for_review(env):
    chat = router(env)
    delivered(env)
    result = await feedback(chat, "我现在已经不玩这个游戏了。", uid=203, action="stopped")
    assert not result or "审核" not in result
    with closing(env.db.connect()) as conn:
        assert conn.execute("SELECT count(*) FROM group_memory_reviews").fetchone()[0] == 0
    assert env.store.search(101, "游戏")


async def test_daily_snapshot_excludes_ephemeral_links_and_pending_corrections(env, tmp_path):
    import sqlite3
    from packages.core.maintenance import backup

    app = router(env)
    delivered(env)
    assert "审核" in await feedback(app, uid=203)
    with env.db.transaction() as conn:
        conn.execute(
            "INSERT INTO group_context_buffer VALUES(800,101,'10',201,'A','user','原文',?,0)", (env.now[0],)
        )
        conn.execute("INSERT INTO group_topic_edges VALUES(800,101,'10','original-reference')")
        assert conn.execute("SELECT count(*) FROM group_memory_traces").fetchone()[0] == 1
    copy = backup(env.db, tmp_path / "isolated", "sample")
    with closing(sqlite3.connect(copy)) as conn:
        for table in (
            "group_topic_edges",
            "group_memory_traces",
            "group_memory_reviews",
            "group_context_buffer",
        ):
            assert conn.execute("SELECT count(*) FROM " + table).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM group_long_term_memories").fetchone()[0] == 1
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    with closing(env.db.connect()) as conn:
        assert conn.execute("SELECT count(*) FROM group_memory_traces").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM group_memory_reviews").fetchone()[0] == 1


async def test_background_maintenance_expires_chat_edges_and_audit_without_model(env):
    import time
    from packages.core import maintenance

    env.now[0] = time.time() - 31 * 86400
    app = router(env)
    delivered(env)
    assert "审核" in await feedback(app, uid=203)
    with env.db.transaction() as conn:
        conn.executemany(
            "INSERT INTO group_context_buffer VALUES(800,101,?,201,'A','user','原文',?,0)",
            [("old", time.time() - 86460), ("fresh", time.time() - 60)],
        )
        conn.executemany("INSERT INTO group_topic_edges VALUES(800,101,?,'opaque')", [("old",), ("fresh",)])
    tick, *_ = maintenance.task(env.s, env.db)
    assert await tick() == "ok"
    with closing(env.db.connect()) as c:
        assert [r[0] for r in c.execute("SELECT message_id FROM group_context_buffer")] == ["fresh"]
        assert [r[0] for r in c.execute("SELECT message_id FROM group_topic_edges")] == ["fresh"]
        assert c.execute("SELECT count(*) FROM group_memory_traces").fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM group_memory_reviews").fetchone()[0] == 0
    env.llm.complete.assert_awaited_once()  # Only the earlier feedback judge, never maintenance.


@pytest.mark.parametrize(
    "publisher,kind,expected",
    [
        (201, "preference", "active"),
        (203, "preference", "active"),
        (None, "preference", "deleted"),
        (None, "fact", "active"),
    ],
)
async def test_feedback_does_not_redirect_a_game_correction_to_a_different_record(
    env, publisher, kind, expected
):
    app = router(env)
    app.chat.profiles.import_bundle(
        {"groups": {"101": {"enabled": True, "members": {"201": {"nickname": "甲甲"}}}}}
    )
    memory = app.chat.profiles.memory
    with env.db.transaction() as conn:
        doc = memory._doc(conn, 101, 201)
        fact = "我喜欢玩原神" if kind == "preference" else "我做过原神的游戏评测"
        doc["facts"].append(memory._fact(dict(topic="游戏", text=fact, kind=kind), source="auto"))
        memory._version(conn, 101, 201, doc, "auto", "learn")
    trace = memory_trace.Trace(800, 101)
    token = memory_trace.bind(SimpleNamespace(trace=trace))
    try:
        context = app.chat.profiles.render_context(
            101,
            SimpleNamespace(members={201: "甲甲"}, bot=800),
            "我还玩什么游戏",
            active_uids=[201],
        )
        assert 201 in trace.profiles and "原神" in context
    finally:
        memory_trace.reset(token)
    if publisher:
        env.store.upsert_memories(
            101,
            [
                dict(
                    topic="CS2",
                    summary="我喜欢打CS2",
                    category="fact",
                    subjects=[publisher],
                    publisher=publisher,
                    speakers=[publisher],
                    evidence_speakers=[publisher],
                )
            ],
        )
    hits = tuple((item["id"], item["version"]) for item in env.store.list_items(101)["items"])
    draft = SimpleNamespace(
        scope=ConversationScope(800, "group", 101), sender=201, memory_trace=trace, memory_hits=hits
    )
    with env.db.transaction() as conn:
        conn.execute(
            "INSERT INTO chat_deliveries(id,scope,sender,incoming,created_at,state,body_total,receipts) "
            "VALUES('d1','800:group:101',201,'8',?,'sent',1,'[5555]')",
            (env.now[0] - 5,),
        )
        memory_trace.save(conn, draft, SimpleNamespace(id="d1", state="sent"), env.store)
    await feedback(app, "我不玩这个游戏了", action="stopped")
    if publisher:
        current = env.store.history(101, hits[0][0])[0]["summary"]
        assert ("不再" in current) == (publisher == 201)
    assert memory.detail(101, 201)["document"]["facts"][0]["status"] == expected


@pytest.mark.parametrize(
    "change",
    [
        "learn",
        "compact_history",
        "both",
        "edit_then_learn",
        "member_reset",
        "group_reset",
        "disable_enable",
        "blacklist",
        "missing_version",
        "withdraw",
    ],
)
async def test_inflight_profile_refresh_keeps_only_safe_replies(env, change):
    app = router(env)
    app.chat.backends.set_group(101, "gpt")
    profiles = app.chat.profiles
    profiles.import_bundle(
        {
            "groups": {
                "101": {
                    "enabled": True,
                    "members": {
                        "201": {"nickname": "甲甲", "bio": "喜欢天文摄影"},
                    },
                }
            }
        }
    )
    memory = profiles.memory
    app.group_history = SimpleNamespace(
        configured=True,
        fetch=AsyncMock(return_value=GroupContext("800:group:101")),
    )
    env.db.set_state("chat_controls", "800", {"recall": False})
    prompts = []

    async def generate(*args, **kwargs):
        prompts.append(str((args, kwargs)))
        # Commit a concurrent writer between rendering the prompt and returning GPT's result.
        if change == "member_reset":
            memory.reset(101, 201)
        elif change == "group_reset":
            memory.reset(101)
        elif change == "disable_enable":
            profiles.set_enabled(101, False)
            profiles.set_enabled(101, True)
        elif change == "blacklist":
            app.blacklist.add(201, 101)
        elif change == "edit_then_learn":
            memory.edit_base(101, 201, lambda base: base.update(bio=""))
        with env.db.transaction() as conn:
            doc = memory._doc(conn, 101, 201)
            if change == "withdraw":
                memory._version(conn, 101, 201, doc, "self:201", "withdraw_game_preference")
            if change != "compact_history":
                memory._version(conn, 101, 201, doc, "learner", "learn")
            if change in {"compact_history", "both", "missing_version"}:
                memory._version(conn, 101, 201, doc, "learner", "compact_history")
            if change == "missing_version":
                conn.execute("DELETE FROM profile_versions WHERE gid=101 AND uid=201 AND revision=1")
        return {"role": "assistant", "content": "今晚看看星星吧。"}

    model = AsyncMock(side_effect=generate)
    app.chat.gpt_llm = SimpleNamespace(
        configured=True, model="gpt-test", complete=AsyncMock(), complete_message=model
    )
    send = AsyncMock(return_value={"message_id": 4444})
    req = Request(800, 201, "group", 101, "今晚做什么？", message_id=10)
    await app.handle(req, send=send)
    assert len(prompts) == 1 and "天文摄影" in prompts[0]
    if change not in {"learn", "compact_history", "both"}:
        send.assert_not_awaited()
        return
    send.assert_awaited_once()
    assert "看看星星" in str(send.await_args)
    with closing(env.db.connect()) as conn:
        row = conn.execute("SELECT profiles FROM group_memory_traces WHERE recipient=201").fetchone()
        assert row and json.loads(row[0]) == {"201": 0}
    await app.handle(req, send=send)
    assert send.await_count == model.await_count == 1


@pytest.mark.parametrize("text", ["我开玩笑的", "比赛取消了", "我换显卡了", "以后别这么叫我"])
async def test_discussion_does_not_become_feedback_even_with_a_real_receipt(env, text):
    app = router(env)
    delivered(env)
    assert not await feedback(app, text, action="chat")
    sent = app.chat.llm.complete.await_args.args[0]
    payload = json.loads(sent[-1]["content"])
    assert payload["current"] == text and payload["direct_quote"]
    assert "我喜欢打CS" in payload["candidates"]["F2"]["text"]
    assert all(token not in str(sent) for token in ("5555", "800:group", "201", "300"))
    assert env.store.search(101, "游戏") and not app.chat.interactions.view(101)["feedback"]


@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        "[]",
        '{"action":"cancel","target":"F2","evidence":"不对"}',
        '{"action":"wrong","target":"F0","evidence":"不对"}',
        '{"action":"wrong","target":"F2","evidence":"其他人的话"}',
        '{"action":"wrong","target":"F2","evidence":"不对","uid":201}',
        '{"action":"not_sticker","target":"F1","evidence":"不对"}',
    ],
)
async def test_malformed_mismatched_and_unsupported_choices_do_not_write(env, bad):
    app = router(env)
    delivered(env)
    req = Request(800, 201, "group", 101, "不对", message_id=301, reply_message_id=5555, addressed=False)
    env.llm.complete.return_value = bad
    await app.observe_group(req)
    assert not req.feedback and not req.addressed and req.feedback_unverified
    assert env.store.search(101, "游戏") and app.chat.interactions.view(101)["total"] == 0


@pytest.mark.parametrize(
    "change", ["revoke", "edit", "blacklist", "disabled", "superseded", "reset", "timeout"]
)
async def test_model_decision_must_still_have_authority_and_exact_targets(env, change):
    app = router(env)
    key = delivered(env)[0][0]

    async def judge(*args, **kwargs):
        if change == "revoke":
            env.db.set_state("access", "groups", [102])
        elif change == "edit":
            env.store.manage_item(101, key, "pin")
        elif change == "blacklist":
            app.blacklist.add(201, 101)
        elif change == "disabled":
            app.chat.interactions.set_enabled(101, "feedback", False)
        elif change == "superseded":
            with env.db.transaction() as conn:
                conn.execute("UPDATE chat_deliveries SET state='uncertain'")
        elif change == "reset":
            env.db.set_state("group_member_reset", "800:group:101:201", {"at": env.now[0]})
        else:
            raise TimeoutError()
        return json.dumps({"action": "wrong", "target": "F2", "evidence": "完全不对"})

    env.llm.complete.side_effect = judge
    req = Request(800, 201, "group", 101, "完全不对", message_id=301, reply_message_id=5555, addressed=False)
    await app.observe_group(req)
    env.llm.complete.assert_awaited_once()
    assert not req.feedback
    with closing(env.db.connect()) as conn:
        assert not conn.execute("SELECT * FROM group_memory_reviews").fetchall()
        assert conn.execute("SELECT status FROM group_long_term_memories").fetchone()[0] == "active"


async def test_unquoted_explicit_mention_can_select_older_traced_reply_only(env):
    app = router(env)
    first = delivered(env, topic="书架", text="书架放在窗边", receipt="5555")[0][0]
    env.now[0] += 10
    with env.db.transaction() as conn:
        conn.execute("UPDATE chat_deliveries SET incoming='7'")
    delivered(env, topic="耳机", text="耳机放在桌上", receipt="6666")
    for msg, kwargs in enumerate(
        ({}, {"reply_message_id": 1111}, {"explicit_at": True, "user_id": 202}), 101
    ):
        who = kwargs.pop("user_id", 201)
        await app.observe_group(Request(800, who, "group", 101, "你记错了", message_id=msg, **kwargs))
    env.llm.complete.assert_not_awaited()

    async def choose(messages, **kwargs):
        data = json.loads(messages[-1]["content"])
        assert not data["direct_quote"]
        candidates = data["candidates"]
        assert any("耳机" in c["text"] for c in candidates.values())
        key = next(k for k, c in candidates.items() if "书架" in c["text"])
        return json.dumps({"action": "wrong", "target": key, "evidence": data["current"]})

    env.llm.complete.side_effect = choose
    req = Request(
        800, 201, "group", 101, "书架靠窗那一条记录弄反了，作废吧", explicit_at=True, message_id=107
    )
    await app.observe_group(req)
    env.llm.complete.assert_not_awaited()
    assert req.feedback_targets
    env.s.chatgpt_chat_enabled = True
    app.chat.backends.set_group(101, "gpt")
    app.chat.gpt_llm = SimpleNamespace(configured=True, complete=env.llm.complete, complete_message=AsyncMock(
        return_value={"tool_calls": [{"id": "fb1", "type": "function", "function":
                     {"name": "review_reply_feedback", "arguments": "{}"}}]}))
    receipt = await app.handle(req)
    assert "review_reply_feedback" in str(app.chat.gpt_llm.complete_message.await_args.kwargs)
    env.llm.complete.assert_awaited_once()
    assert "失效" in req.feedback and receipt == req.feedback
    assert env.store.history(101, first)[0]["status"] == "invalid"
    assert env.store.search(101, "耳机")


async def test_model_can_select_one_specific_event_from_a_multi_source_answer(env):
    app = router(env)
    delivered(env, other=[decision(), {"topic": "午餐", "summary": "有午餐"}])

    async def choose(messages, **kwargs):
        data = json.loads(messages[-1]["content"])
        key = next(k for k, c in data["candidates"].items() if "春游" in c["text"])
        return json.dumps({"action": "cancel", "target": key, "evidence": data["current"]})

    env.llm.complete.side_effect = choose
    req = Request(
        800, 201, "group", 101, "春游那件事，组织方决定不办了", reply_message_id=5555, message_id=404, addressed=False
    )
    await app.observe_group(req)
    assert "已取消" in req.feedback
    assert env.store.search(101, "春游")[0]["event"]["state"] == "cancelled"
    assert next(r for r in env.store.list_items(101)["items"] if r["topic"] == "午餐")["status"] == "active"


async def test_feedback_redelivery_cannot_apply_a_second_action(env):
    app = router(env)
    delivered(env)
    assert "生效" in await feedback(app, "就别再喊我的名字啦", action="no_name", target="F1")
    assert "处理过" in await feedback(app, "这条记得不对", action="wrong", target="F2")
    env.llm.complete.assert_not_awaited()
    assert env.store.search(101, "游戏")
