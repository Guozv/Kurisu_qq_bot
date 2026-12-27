"""Offline checks for scoped long-term revisions and profile lifetimes."""

import json
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.router import Request
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_memory_store import SCHEMA, GroupMemoryStore
from packages.core.group_profiles import GroupProfileStore
from packages.core.profile_learning import ProfileLearner
from packages.core.profile_memory import empty_document

DAY = 86_400


@pytest.fixture
def env(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900, allowed_groups="101,102")
    db = Database(settings.database_path)
    now = [2_000_000_000.]
    profiles = GroupProfileStore(settings, db)
    profiles.import_bundle({"groups": {"101": {
        "enabled": True, "members": [{"user_id": 201, "nickname": "甲", "bio": "人工信息"}],
    }}})
    profiles.memory.clock = lambda: now[0]
    llm = SimpleNamespace(configured=True, complete=AsyncMock())
    learner = ProfileLearner(profiles.memory, llm, clock=lambda: now[0])
    return SimpleNamespace(db=db, profiles=profiles, memory=profiles.memory, learner=learner, llm=llm,
                           now=now, settings=settings, store=GroupMemoryStore(settings, db, clock=lambda: now[0]))


def decision(text="周六出发", uid=201, **values):
    return dict(topic="春游安排", category="decision", summary=text, event_key="春游出发",
                speakers=[uid, 205], publisher=uid, evidence_speakers=[uid], **values)


@pytest.mark.parametrize("publisher", [201, 900])
def test_authoritative_correction_replaces_instead_of_concatenating_and_is_erasable(env, publisher):
    m = env.store
    m.upsert_memories(101, [decision(keywords=["周六"])])
    m.upsert_memories(102, [decision()])
    first = m.list_items(101)["items"][0]
    env.now[0] += 9 * DAY
    m.upsert_memories(101, [{**decision("改为周日出发", publisher, correction=True), "topic": "春游时间"}])
    hits = m.search(101, "春游")
    assert [row["summary"] for row in hits] == ["改为周日出发"]
    assert m.search(101, "周六") == []
    latest, old = m.history(101, first["id"])
    assert latest["version"] == 2 and old["summary"] == "周六出发"
    assert latest["access_count"] == 1 and latest["last_accessed_at"] == env.now[0]
    assert m.history(102, first["id"]) == []
    m.record_access(101, [(first["id"], 1)])
    assert m.history(101, first["id"])[0]["access_count"] == 1
    assert m.reset_member(101, 201) == 1
    assert not m.has_memories(101) and m.has_memories(102)
    with closing(env.db.connect()) as conn:
        assert not conn.execute("SELECT 1 FROM group_long_term_versions WHERE gid=101").fetchone()


@pytest.mark.parametrize("action, expected", [("confirm", "周日出发"), ("invalidate", "周六出发")])
def test_dispute_review_current_version_and_joke_protection(env, action, expected):
    m = env.store
    m.upsert_memories(101, [decision()])
    assert not m.upsert_memories(101, [decision("改为周一出发，开玩笑的", correction=True)])
    assert not m.upsert_memories(101, [decision("周一出发", correction=True, joke=True)])
    m.upsert_memories(101, [decision("周日出发", 202, correction=True)])
    hits = m.search(101, "春游")
    assert len(hits) == 1 and hits[0]["summary"] == "周六出发" and hits[0]["conflict"]
    assert "待核对" in hits[0]["conflict_note"]
    alternative = next(i for i in m.list_items(101)["items"] if i["status"] == "pending")
    assert not m.manage_item(102, alternative["id"], action)
    assert m.manage_item(101, alternative["id"], action)
    hit, = m.search(101, "春游")
    assert hit["summary"] == expected and not hit["conflict"]
    assert m.delete_item(101, hit["id"])
    assert m.list_items(101)["total"] == 0
    with closing(env.db.connect()) as conn:
        assert not conn.execute("SELECT 1 FROM group_long_term_versions").fetchone()


def test_same_word_different_event_and_unverified_publisher_never_merge(env):
    m = env.store
    m.upsert_memories(101, [
        decision(),
        {**decision("周末徒步"), "event_key": "部门徒步"},
        {**decision("改为周日", 201, correction=True), "evidence_speakers": [205]},
    ])
    assert m.list_items(101)["total"] == 3
    assert {hit["summary"] for hit in m.search(101, "春游")} == {"周六出发", "周末徒步"}
    pending = next(i for i in m.list_items(101)["items"] if i["status"] == "pending")
    assert m.delete_item(101, pending["id"])
    assert not any(hit["conflict"] for hit in m.search(101, "春游"))


def test_migration_does_not_guess_identity_from_sources_and_reset_removes_versions(env, tmp_path):
    db = Database(tmp_path / "legacy.sqlite")
    db.execute_script(SCHEMA)
    with db.transaction() as conn:
        conn.execute("INSERT INTO group_long_term_memories"
                     "(bot,gid,topic,category,summary,speakers_json,start_at,end_at,created_at,updated_at) "
                     "VALUES(800,101,'旧事','event','讨论过散步','[201,205]',1,1,1,1)")
    m = GroupMemoryStore(env.settings, db)
    m.upsert_memories(101, [{**decision(), "subjects": [205], "direct_participants": [201],
                             "speakers": [201, 204, 205]}])
    with closing(db.connect()) as conn:
        old, new = conn.execute("SELECT * FROM group_long_term_memories ORDER BY id").fetchall()
        assert not m.is_related(old, 201)
        assert m.is_related(new, 201) and m.is_related(new, 205) and not m.is_related(new, 204)
    assert m.manage_item(101, old["id"], "pin")
    assert m.reset_member(101, 204) == 1
    m.reset_group(101)
    with closing(db.connect()) as conn:
        assert not conn.execute("SELECT 1 FROM group_long_term_versions").fetchone()


def test_capacity_ignores_expired_entries_and_prioritizes_pinned_and_important(env):
    m = env.store
    m.settings = SimpleNamespace(group_long_term_memory_max_items=2)
    m.upsert_memories(101, [dict(topic="置顶", summary="普通讨论", importance=0.)])
    pinned = m.list_items(101)["items"][0]["id"]
    assert m.manage_item(101, pinned, "pin")
    m.upsert_memories(101, [decision(expires_at=env.now[0] + 1, importance=1.)])
    env.now[0] += 2
    assert m.search(101, "春游") == []
    assert "expired" in {i["status"] for i in m.list_items(101)["items"]}
    m.upsert_memories(101, [dict(topic="项目文档", summary="写好提纲", importance=.9, confidence=.9)])
    m.upsert_memories(101, [dict(topic="随口一提", summary="大家寒暄", importance=.01, confidence=.1)])
    assert {i["topic"] for i in m.list_items(101)["items"]} == {"置顶", "项目文档"}
    assert m.manage_item(101, pinned, "unpin")
    assert m.manage_item(101, pinned, "invalidate")
    assert not m.search(101, "置顶")


@pytest.mark.parametrize("kind, value, ttl, days", [
    ("fact", "使用显卡", 10, None),
    ("fact", "喜欢看电影", 10, 180),
    ("preference", "偏好纯色", 5, 180),
    ("observation", "经常跑步", None, 90),
    ("joke", "群内玩梗", None, 90),
    ("recent", "准备考试", 1, 7),
    ("recent", "学习绘画", 365, 30),
    ("fact", "今天外出", None, 1),
    ("temporary", "去超市", None, 1),
])
def test_automatic_profile_lifetime_and_protected_owner(env, kind, value, ttl, days):
    payload = {"kind": kind, "text": value, "ttl_days": ttl, "pinned": False}
    fact = env.memory._fact(payload, source="auto")
    assert fact["expires_at"] == (env.now[0] + days * DAY if days else None)
    assert env.memory._fact(payload, source="owner")["expires_at"] is None


def test_profile_short_lived_limit_and_topic_selection_reserve_manual_space(env):
    m = env.memory
    doc = empty_document()
    doc["facts"] = [m._fact({"kind": "recent", "text": f"测试状态{i}"}, source="auto") for i in range(23)]
    doc["facts"].append(m._fact({"text": "人工固定"}, source="owner"))
    assert m.archive_overflow(doc)
    assert sum(f["kind"] == "recent" for f in doc["facts"]) == 19
    assert len(doc["history"]["items"]) == 4
    doc["facts"].append(m._fact({"text": "偏好黑巧克力冰淇淋"}, source="auto"))
    env.now[0] += 1
    doc["facts"].extend(m._fact({"text": f"普通动态{i}" * 10}, source="auto") for i in range(30))
    with m.db.transaction() as conn:
        m._put(conn, 101, 201, doc)
    for compact in (True, False):
        context = env.profiles.render_context(101, SimpleNamespace(bot=800, members={201: "成员1"}),
                                               "最喜欢吃哪种冰淇淋", compact=compact)
        assert all(t in context for t in ("人工固定", "人工信息", "黑巧克力"))


async def test_profile_repeated_evidence_and_same_fact_under_other_topic(env):
    async def offer(mid, topic, value):
        quote = "最近喜欢排球"
        env.learner.offer(Request(800, 201, "group", 101, quote, addressed=False, message_id=mid,
                                  nickname="甲", message_time=env.now[0]))
        item = dict(user_id="member_1", topic=topic, kind="recent", text=value,
                    evidence=[{"message_id": str(mid), "quote": quote}])
        env.llm.complete.return_value = json.dumps({"items": [item, item]})
        await env.learner.tick()
        env.now[0] += DAY
        single, = env.memory.detail(101, 201)["document"]["facts"]
        return single

    assert (await offer(1, "运动爱好", "喜欢排球"))["kind"] == "recent"
    assert (await offer(1, "运动", "偏好排球。"))["kind"] == "recent"
    assert (await offer(2, "球类偏好", "喜爱排球"))["kind"] == "recent"
    fact = await offer(3, "排球运动", "喜欢排球")
    assert fact["kind"] == "preference" and len(fact["evidence"]) == 3
    assert fact["expires_at"] == env.now[0] + 179 * DAY


def test_management_checks_version_and_permission_under_lock(env):
    m = env.store
    m.upsert_memories(101, [decision()])
    item = m.list_items(101)["items"][0]
    assert m.manage_item(101, item["id"], "pin", expected_version=1)
    assert not m.manage_item(101, item["id"], "invalidate", expected_version=1)
    env.db.set_state("access", "groups", [102])
    assert not m.manage_item(101, item["id"], "invalidate", expected_version=2)


def test_expired_temporary_status_stays_out_of_prompt_and_summary(env):
    doc = empty_document()
    fact = env.memory._fact({"kind": "fact", "text": "今天看电影"}, source="auto")
    doc["facts"] = [fact]
    env.now[0] += DAY
    assert env.memory.archive_overflow(doc)
    history = doc["history"]
    assert history["items"][0]["text"] == "今天看电影"
    assert not history["needs_compact"] and not history["pending"]
    assert not env.memory.effective({"user_id": 201, "aliases": [], "bio": ""}, doc)["history_summary"]


def archive(env):
    from packages.core.group_context_history import GroupContextArchive

    return GroupContextArchive(env.settings, env.db, env.llm, memory_store=env.store, clock=lambda: env.now[0])


def put(env, group, mid, *, uid=201, name="甲", text="确认周六出发", age=18*3600):
    group.offer(Request(800, uid, "group", 101, text, addressed=False, message_id=mid, nickname=name,
                        message_time=env.now[0] - age))


def reply(*, summary="周六出发", **fields):
    data = dict(topic="春游安排", summary=summary, category="decision", participants=["甲"], subjects=["乙"],
                evidence_seqs=[1], publisher_seq=1, event_key="春游出发", **fields)
    return json.dumps(dict(segment_summary="确定行程", rolling_summary="商量春游", long_term_memories=[data]))


async def test_quiet_memory_preserves_window_and_does_not_repeat_on_restart_or_overflow(env):
    a = archive(env)
    put(env, a, 1)
    put(env, a, 2, uid=202, name="乙")
    put(env, a, 3, uid=203, name="丙", age=10)
    env.llm.complete.return_value = reply(valid_days=3)
    before = a.status(101)
    await a.tick()
    assert a.status(101) == before
    payload = json.loads(env.llm.complete.call_args.args[0][1]["content"])
    assert payload["quiet_memory"] is True and len(payload["messages"]) == 2 and not payload["recent_segments"]
    first, = env.store.list_items(101)["items"]
    assert first["expires_at"] == env.now[0] - 18 * 3600 + 3 * DAY
    with closing(env.db.connect()) as conn:
        row = conn.execute("SELECT * FROM group_long_term_memories").fetchone()
        assert json.loads(row["evidence_speakers_json"]) == [201]
        assert json.loads(row["subjects_json"]) == [202]
        assert json.loads(row["direct_participants_json"]) == [201]
        assert row["publisher"] == 201 and not env.store.is_related(row, 203)
        assert conn.execute("SELECT count(*) FROM group_quiet_extracted").fetchone()[0] == 2
    a = archive(env)
    env.now[0] += 130
    await a.tick()
    assert env.llm.complete.await_count == 1
    for i in range(4, 43):
        put(env, a, i, age=1)
    await a.tick()
    assert env.llm.complete.await_count == 2
    assert not json.loads(env.llm.complete.call_args.args[0][1]["content"])["extract_long_term"]
    assert env.store.list_items(101)["items"] == [first]
    assert a.status(101)["buffered_count"] == 40 and a.get_summary(101) == "商量春游"
    with closing(env.db.connect()) as conn:
        assert not conn.execute("SELECT 1 FROM group_quiet_extracted").fetchone()


async def test_quiet_memory_gate_retry_and_expiry(env):
    a = archive(env)
    put(env, a, 1, age=18*3600-1)
    await a.tick()
    env.now[0] += 1
    env.db.set_state("chat_controls", "800:group:101", {"quiet_memory": False})
    await a.tick()
    assert env.llm.complete.await_count == 0
    env.db.set_state("chat_controls", "800:group:101", {"quiet_memory": True})
    env.llm.complete.side_effect = [TimeoutError(), reply()]
    await a.tick()
    assert not env.store.has_memories(101)
    with closing(env.db.connect()) as conn:
        assert conn.execute("SELECT 1 FROM group_compaction_retry").fetchone()
        assert not conn.execute("SELECT 1 FROM group_quiet_extracted").fetchone()
    env.now[0] += 121
    await a.tick()
    assert env.store.has_memories(101)
    env.now[0] += 6 * 3600
    await a.tick()
    assert not a.status(101)["buffered_count"]
    with closing(env.db.connect()) as conn:
        assert not conn.execute("SELECT 1 FROM group_compaction_retry").fetchone()
        assert not conn.execute("SELECT 1 FROM group_quiet_extracted").fetchone()


@pytest.mark.parametrize("change", ["reset", "pause", "member", "revoke", "expire"])
async def test_quiet_memory_revalidates_sources_and_permissions_before_commit(env, change):
    a = archive(env)
    put(env, a, 1)

    async def interrupt(*args, **kwargs):
        if change == "pause":
            env.db.set_state("chat_controls", "800:group:101", {"quiet_memory": False})
        elif change == "member":
            a.reset_member(101, 201)
        elif change == "reset":
            env.store.reset_group(101)
        elif change == "expire":
            env.now[0] += 6 * 3600 + 1
        elif change == "revoke":
            env.db.set_state("access", "groups", [102])
        return reply()

    env.llm.complete.side_effect = interrupt
    await a.tick()
    assert env.llm.complete.await_count == 1
    assert not env.store.has_memories(101)
    with closing(env.db.connect()) as conn:
        assert not conn.execute("SELECT 1 FROM group_quiet_extracted").fetchone()


async def test_correction_requires_original_statement_and_not_ambiguous_display_names(env):
    a = archive(env)
    env.store.upsert_memories(101, [decision()])
    env.now[0] += DAY
    put(env, a, 10, text="听说改为周日了吗", name="乙")
    put(env, a, 11, uid=202, name="乙")
    env.llm.complete.return_value = reply(summary="改为周日", correction=True)
    await a.tick()
    assert env.store.search(101, "春游")[0]["summary"] == "周六出发"
    with closing(env.db.connect()) as conn:
        pending = conn.execute("SELECT * FROM group_long_term_memories WHERE status='pending'").fetchone()
        assert not json.loads(pending["subjects_json"])
    env.now[0] += DAY
    put(env, a, 12, text="更正，改为周日")
    await a.tick()
    assert env.store.search(101, "春游")[0]["summary"] == "改为周日"
    assert not env.store.search(101, "周六")


async def test_revoke_group_clears_all_sources_revisions_and_quiet_markers(env):
    from apps.qqbot.router import Router

    a = archive(env)
    put(env, a, 1)
    env.llm.complete.return_value = reply()
    await a.tick()
    m = env.store
    mid = m.list_items(101)["items"][0]["id"]
    m.manage_item(101, mid, "pin")
    m.upsert_memories(102, [decision()])
    router = Router(env.settings, env.db, llm=env.llm)
    router.set_group_access(101, False)
    router.set_group_access(101, True)
    assert not m.history(101, mid) and m.has_memories(102)
    with closing(env.db.connect()) as conn:
        for table in ("group_long_term_versions", "group_long_term_memories", "group_context_archives",
                      "group_context_buffer", "group_quiet_extracted", "group_compaction_retry"):
            assert not conn.execute(f"SELECT 1 FROM {table} WHERE gid=101").fetchone()


async def test_old_quiet_summary_never_generates_a_duplicate_from_later_synthesis(env):
    a = archive(env)
    put(env, a, 1)
    env.llm.complete.return_value = reply()
    await a.tick()
    first = env.store.list_items(101)["items"][0]
    env.now[0] += 121
    for mid in range(2, 42):
        put(env, a, mid, age=100, text="随口聊聊")
    await a.tick()
    env.now[0] += 121
    for mid in range(42, 52):
        put(env, a, mid, age=1, text="无关消息")
    calls = []

    async def complete(messages, **kwargs):
        payload = json.loads(messages[-1]["content"])
        calls.append(payload["extract_long_term"])
        if payload["recent_segments"]:
            return reply()
        return json.dumps(dict(segment_summary="普通聊聊", rolling_summary="无关", long_term_memories=[]))

    env.llm.complete.side_effect = complete
    await a.tick()
    assert calls == [True, False]
    assert env.store.list_items(101)["items"] == [first]


@pytest.mark.parametrize("case", ["bot", "unknown", "discussion"])
async def test_quiet_memory_requires_human_evidence_for_a_fact_or_event(env, case):
    from packages.core.chat import ConversationScope

    a = archive(env)
    if case == "bot":
        a.offer_bot_reply(ConversationScope(800, "group", 101), 1, "假设周六出游", at=env.now[0]-22*3600)
    put(env, a, 2, text="没有确定过出发日期")
    payload = json.loads(reply())
    proposed = payload["long_term_memories"][0]
    if case == "unknown":
        proposed.update(evidence_seqs=[501], publisher_seq=501)
    if case == "discussion":
        proposed.update(category="discussion")
    env.llm.complete.return_value = json.dumps(payload)
    await a.tick()
    assert not env.store.has_memories(101)


async def test_stable_preference_requires_independent_evidence_and_full_message_joke_check(env):
    for mid, message in enumerate(("我喜欢打排球", "我喜欢打排球，开玩笑的", "我喜欢打排球"), 1):
        env.learner.offer(Request(800, 201, "group", 101, message, message_id=mid, message_time=env.now[0]))
        item = dict(user_id="member_1", topic="球类项目", kind="preference", text="喜欢打排球",
                    evidence=[{"message_id": str(mid), "quote": "我喜欢打排球"}])
        env.llm.complete.return_value = json.dumps({"items": [item]})
        await env.learner.tick()
        env.now[0] += 301
        detail = env.memory.detail(101, 201)
        assert ("打排球" in detail["effective"]["bio"]) == (mid == 3)
    fact, = detail["document"]["facts"]
    assert [e["message_id"] for e in fact["evidence"]] == ["1", "3"]


def test_legacy_temporary_facts_do_not_resurface_in_history(env):
    doc = empty_document()
    old = env.memory._fact({"kind": "fact", "text": "今天去机场"}, source="auto")
    doc["facts"] = [dict(old, kind="fact", expires_at=None)]
    env.now[0] += DAY
    assert env.memory.archive_overflow(doc)
    assert not doc["history"]["needs_compact"]
    assert not env.memory.effective({"user_id": 201, "bio": "", "aliases": []}, doc)["history_summary"]


def test_future_eligibility_expiring_dispute_and_genuine_reconfirmation(env):
    m = env.store
    start = env.now[0] + 60
    m.upsert_memories(101, [decision(start_at=start, end_at=start, expires_at=start+180)])
    assert not m.has_memories(101)
    assert m.list_items(101)["items"][0]["status"] == "scheduled"
    env.now[0] = start
    m.upsert_memories(101, [decision("改为周日", 202, correction=True, expires_at=start+60)])
    assert m.search(101, "春游")[0]["conflict"]
    env.now[0] += 60
    assert not m.search(101, "春游")[0]["conflict"]
    env.now[0] += DAY
    assert not m.has_memories(101)
    m.upsert_memories(101, [decision(expires_at=env.now[0]+DAY)])
    assert m.search(101, "春游")[0]["summary"] == "周六出发"


async def test_proposed_corrected_value_must_be_supported_by_cited_statement(env):
    a = archive(env)
    env.store.upsert_memories(101, [decision()])
    env.now[0] += DAY
    put(env, a, 1, text="我的本地文件名改为新名字")
    env.llm.complete.return_value = reply(summary="改为周日出发", correction=True)
    await a.tick()
    item, = env.store.search(101, "春游")
    assert item["summary"] == "周六出发" and item["conflict"]


def test_internal_source_pointers_deduplicate_without_leaking_evidence(env):
    m = env.store
    m.upsert_memories(101, [decision(evidence_ids=["private-mid-1"], source_segments=["private-seg-1"])])
    m.upsert_memories(101, [decision(evidence_ids=["private-mid-1", "private-mid-2"])])
    item, = m.list_items(101)["items"]
    assert item["support_count"] == 2
    assert "private-" not in str(m.history(101, item["id"]))
    with closing(env.db.connect()) as conn:
        row = conn.execute("SELECT * FROM group_long_term_memories").fetchone()
        assert json.loads(row["evidence_ids_json"]) == ["private-mid-1", "private-mid-2"]
        assert json.loads(row["source_segments_json"]) == ["private-seg-1"]


def test_personal_facts_with_same_display_name_and_topic_do_not_merge_across_members(env):
    m = env.store
    shared = dict(category="fact", topic="小明的显卡", speakers=[201, 202, 203], speaker_names=["小明"],
                  event_key="小明的显卡", publisher=203, evidence_speakers=[203])
    m.upsert_memories(101, [
        dict(shared, subjects=[201], summary="使用甲型号"),
        dict(shared, subjects=[202], summary="使用乙型号"),
        dict(shared, subjects=[], summary="另有一块旧卡"),
        dict(shared, subjects=[201], summary="已改为丙型号", correction=True),
    ])
    items = m.search(101, "显卡")
    assert {item["summary"] for item in items} == {"使用乙型号", "另有一块旧卡", "已改为丙型号"}
    assert m.reset_member(101, 202) == 3  # The entire batch still participates in privacy erasure.
