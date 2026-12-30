"""Evidence independence, finite automatic lifetimes and human overrides."""

import json
from contextlib import closing

import pytest

from apps.qqbot.router import Request
from packages.core.compaction_source import Source
from packages.core.group_memory_store import GroupMemoryStore
from test_memory_v2 import env as env, archive, DAY, decision


def learn(e, mid, uid, text, *, category="knowledge", topic="公共日历", summary="校历已公布", other=()):
    source = Source(
        archive(e),
        101,
        [dict(speaker_id=uid, speaker_name="成员", role="user", text=text, message_id=str(mid), at=e.now[0])],
        [],
    )
    entries, _ = source.resolve(
        [
            dict(
                topic=topic,
                category=category,
                summary=summary,
                publisher_seq=1,
                evidence_seqs=[1],
                confidence=1,
            )
        ],
        False,
        [],
    )
    entries[0]["speakers"].extend(other)
    e.store.upsert_memories(101, entries)
    return next(i for i in e.store.list_items(101)["items"] if i["topic"] == topic)


def test_duplicate_or_repeated_forward_does_not_raise_support_or_reset_clock(env):
    old = learn(env, 1, 201, "校历已经公布")
    env.now[0] += 60
    replay = learn(env, 2, 202, "转发：校历已经公布。")
    assert old["support_count"] == replay["support_count"] == 1
    assert old["confirmed_at"] == replay["confirmed_at"]
    assert replay["confidence"] <= old["confidence"] < 1
    env.now[0] += 60
    current = learn(env, 3, 203, "我也在学校官网查到了新的校历")
    assert current["support_count"] == 2 and current["confidence"] > replay["confidence"]
    for _ in range(10):
        env.store.search(101, "校历")
    assert env.store.list_items(101)["items"][0]["confidence"] == current["confidence"]
    assert env.store.reset_member(101, 202) == 1  # Conservative erasure survives evidence dedup.
    assert not env.store.has_memories(101)


def test_verified_self_report_stronger_than_generic_observation_and_model_score(env):
    report = learn(env, 1, 201, "我在用 ThinkPad", topic="电脑", summary="使用 ThinkPad", category="fact")
    indirect = learn(env, 2, 203, "他用的是联想电脑", topic="学校", summary="使用联想", category="fact")
    assert report["origin"] == "self" and report["confidence"] > indirect["confidence"]
    assert report["confidence"] < 1 and indirect["confidence"] < 1


def test_decay_only_applies_to_automatic_facts_and_meme_can_be_renewed(env):
    discussion = learn(env, 1, 201, "社区正在讨论改名", topic="社区", category="discussion")
    assert env.now[0] + 30 * DAY <= discussion["expires_at"] <= env.now[0] + 90 * DAY
    old = learn(env, 2, 201, "经典老梗来了", topic="群内名梗", category="meme", summary="经典梗")
    env.now[0] += 25 * DAY
    assert env.store.search(101, "群内名梗")
    fresh = learn(env, 3, 202, "今天又想起这个经典老梗", topic="群内名梗", category="meme", summary="经典梗")
    assert fresh["id"] == old["id"] and fresh["expires_at"] > old["expires_at"]
    env.now[0] += 70 * DAY
    assert not env.store.search(101, "社区")
    assert env.store.search(101, "群内名梗")


def test_uncertain_info_expires_and_manual_identity_does_not(env):
    env.store.upsert_memories(101, [{**decision(), "conflict": True, "uncertainty": "hearsay"}])
    assert not env.store.search(101, "春游")
    uncertain = env.store.list_items(101)["items"][0]
    assert uncertain["expires_at"] <= env.now[0] + 7 * DAY
    me = learn(env, 4, 201, "我是数学专业", topic="专业", category="fact", summary="数学专业")
    assert env.store.manage_item(101, me["id"], "confirm")
    env.now[0] += 500 * DAY
    identity = env.store.history(101, me["id"])[0]
    assert identity["origin"] == "owner" and identity["confidence"] == 1 and identity["status"] == "active"


def test_unmigrated_rows_have_no_fabricated_support_and_no_raw_payload(env):
    with env.db.transaction() as conn:
        conn.execute(
            "INSERT INTO group_long_term_memories(bot,gid,topic,category,summary,start_at,end_at,created_at,updated_at) "
            "VALUES(800,101,'旧条目','fact','只作参考',1,1,1,1)"
        )
    m = GroupMemoryStore(env.settings, env.db, clock=lambda: env.now[0])
    old = m.list_items(101)["items"][0]
    assert old["support_count"] == 0 and old["origin"] == "legacy"
    learn(env, 12, 201, "这是一段很长的消息正文测试", topic="资料")
    with closing(env.db.connect()) as c:
        assert "消息正文" not in str([tuple(r) for r in c.execute("SELECT * FROM group_long_term_memories")])


async def profile(env, mid, body, proposal, quote, kind="preference"):
    env.learner.offer(
        Request(800, 201, "group", 101, body, message_id=mid, nickname="甲", message_time=env.now[0])
    )
    claim = dict(
        user_id="member_1",
        topic="游戏",
        kind=kind,
        text=proposal,
        evidence=[dict(message_id=str(mid), quote=quote)],
    )
    env.llm.complete.return_value = json.dumps(dict(items=[claim]))
    await env.learner.tick()
    env.now[0] += 301
    return env.memory.detail(101, 201)


async def test_profile_echoes_and_tilt_cannot_change_stable_preference(env):
    x = await profile(env, 1, "我喜欢玩CS", "喜欢CS", "喜欢玩CS")
    assert "喜欢CS" not in x["effective"]["bio"]
    x = await profile(env, 2, "我喜欢玩CS", "喜欢CS", "喜欢玩CS")
    assert "喜欢CS" not in x["effective"]["bio"]
    x = await profile(env, 3, "我一直喜欢打CS", "喜欢CS", "喜欢打CS")
    assert "喜欢CS" in x["effective"]["bio"]
    x = await profile(env, 4, "刚刚输了一把，再也不玩CS了", "不再玩CS", "再也不玩CS了")
    assert "喜欢CS" in x["effective"]["bio"] and "不再玩" not in x["effective"]["bio"]


@pytest.mark.parametrize("source", ["小红说她喜欢玩CS", "我不喜欢玩CS", "我怎么可能喜欢玩CS"])
async def test_attribution_guard_also_protects_profiles(env, source):
    x = await profile(env, 1, source, "喜欢CS", "喜欢玩CS", "fact")
    assert not x["document"]["facts"]
