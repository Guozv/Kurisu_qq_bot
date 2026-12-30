"""Executable, synthetic event and three-layer correction scenarios."""

import json
from contextlib import closing


from test_memory_v2 import env as env, decision, archive, put
from packages.core.profile_memory import empty_document


def event(text, **fields):
    return dict(
        topic="项目例会",
        category="event",
        summary=text,
        event_key="研发例会",
        speakers=[201, 202],
        publisher=201,
        evidence_speakers=[201],
        **fields,
    )


def test_same_event_place_or_amount_change_is_disputed_not_concatenated(env):
    for gid, before, after in (
        (101, "会议在东九楼。", "会议在西十二楼。"),
        (102, "报名费50元", "报名费80元"),
    ):
        env.store.upsert_memories(gid, [event(before), event(after)])
        (hit,) = env.store.search(gid, "项目例会")
        assert hit["summary"] == before and hit["conflict"]
        (alternative,) = [i for i in env.store.list_items(gid)["items"] if i["status"] == "pending"]
        assert alternative["event"]["state"] == "disputed"
        assert env.store.manage_item(gid, alternative["id"], "confirm")
        (final,) = env.store.search(gid, "例会")
        assert final["summary"] == after and not final["conflict"]


def test_incremental_place_change_preserves_time_and_participants(env):
    m = env.store
    m.upsert_memories(
        101, [event("项目例会定在周六晚上六点，地点在光谷广场", speaker_names=["小明", "小红"])]
    )
    (first,) = m.search(101, "项目例会")
    assert first["event"]["place"] == "光谷广场"
    assert first["event"]["time"] == "18:00" and first["event"]["date"] == "2033-05-21"
    env.now[0] += 10
    m.upsert_memories(101, [event("地点改为街道口", correction=True)])
    (current,) = m.search(101, "例会")
    assert current["event"]["place"] == "街道口"
    assert current["event"]["time"] == "18:00" and current["event"]["date"] == "2033-05-21"
    assert current["participants"] == ["小明", "小红"]
    assert "光谷广场" not in json.dumps(current, ensure_ascii=False)
    assert not m.search(101, "光谷广场")
    assert m.history(101, current["id"])[1]["event"]["place"] == "光谷广场"
    assert not m.search(102, "项目例会")


def test_different_sessions_stay_separate_and_ambiguous_correction_needs_review(env):
    m = env.store
    m.upsert_memories(101, [event("第一场项目例会在东九楼"), event("第二场项目例会在西十二楼")])
    assert len(m.search(101, "项目例会")) == 2
    m.upsert_memories(101, [event("改到街道口", correction=True)])
    assert all("街道口" not in i["summary"] for i in m.search(101, "项目例会"))
    assert any(i["status"] == "pending" for i in m.list_items(101)["items"])


def test_dated_event_finishes_and_expired_event_stays_in_timeline(env):
    m = env.store
    m.upsert_memories(101, [event("明天中午12点开项目例会")])
    (current,) = m.search(101, "例会")
    assert current["event"]["state"] == "confirmed"
    env.now[0] += 86400 * 3
    assert not m.search(101, "例会")
    (old,) = m.list_items(101)["items"]
    assert old["event"]["state"] in {"completed", "expired"}


async def test_cancel_only_with_human_authority_and_stale_layers_suppressed(env):
    m = env.store
    a = archive(env)
    doc = empty_document()
    doc["facts"] = [
        env.memory._fact({"kind": "recent", "text": "项目例会周五在东九楼"}, source="auto"),
        env.memory._fact({"kind": "fact", "text": "喜欢散步"}, source="auto"),
    ]
    with env.db.transaction() as conn:
        env.memory._put(conn, 101, 201, doc)
        conn.execute(
            "INSERT INTO group_context_archives(bot,gid,summary,segments_json) VALUES(800,101,?,?)",
            (
                "项目例会周五在东九楼",
                json.dumps(
                    [
                        {
                            "start_at": env.now[0] - 60,
                            "end_at": env.now[0] - 1,
                            "text": "项目例会周五在东九楼。比赛另约。",
                            "speakers": [201],
                        }
                    ]
                ),
            ),
        )
    m.upsert_memories(101, [event("项目例会周五在东九楼")])
    env.now[0] += 1
    m.upsert_memories(101, [event("项目例会改到周六在西十二楼", correction=True)])
    assert "东九楼" not in a.get_summary(101) and "比赛另约" in a.get_summary(101)
    assert "周五" not in a.status(101)["segments"][0]["text"]
    effective = env.memory.detail(101, 201)["effective"]["bio"]
    assert "周五" not in effective and "人工信息" in effective and "喜欢散步" in effective
    m.upsert_memories(101, [event("项目例会取消了", correction=True)])
    (hit,) = m.search(101, "项目例会")
    assert hit["event"]["state"] == "cancelled"
    assert "取消" in hit["summary"]
    m.reset_member(101, 201)
    assert not m.list_items(101)["items"]
    with closing(env.db.connect()) as conn:
        assert not conn.execute("SELECT * FROM group_long_term_versions").fetchall()


async def test_unsupported_location_from_model_does_not_replace(env):
    a = archive(env)
    env.store.upsert_memories(101, [decision("春游定在光谷广场")])
    env.now[0] += 1
    put(env, a, 15, text="春游改在东九楼", age=18 * 3600)
    env.llm.complete.return_value = json.dumps(
        dict(
            kind="quiet",
            long_term_memories=[
                {
                    "category": "decision",
                    "topic": "春游安排",
                    "event_key": "春游出发",
                    "summary": "春游改在西十二楼",
                    "evidence": [{"id": "M1", "quote": "春游改在"}],
                    "publisher_id": "M1",
                    "correction": True,
                }
            ],
        )
    )
    await a.tick()
    (hit,) = env.store.search(101, "春游")
    assert hit["summary"] == "春游定在光谷广场"


async def test_proposal_to_confirmation_with_explicit_evidence(env):
    from test_memory_evidence_v63 import cited

    a = archive(env)

    def answer(text):
        return json.dumps(
            {
                "kind": "quiet",
                "long_term_memories": [cited("茶话会", text, text, category="event", event_key="五月茶话会")],
            }
        )

    put(env, a, 1, text="要不周六喝茶吗")
    env.llm.complete.return_value = answer("要不周六喝茶吗")
    await a.tick()
    (proposal,) = env.store.list_items(101)["items"]
    assert proposal["status"] == "pending" and proposal["event"]["state"] == "proposed"
    assert not env.store.search(101, "茶话会")
    env.now[0] += 180
    put(env, a, 2, text="就定在周六晚上六点")
    env.llm.complete.return_value = answer("就定在周六晚上六点")
    await a.tick()
    (hit,) = env.store.search(101, "茶话会")
    assert hit["event"]["state"] == "confirmed"
    assert hit["event"]["time"] == "18:00" and hit["id"] == proposal["id"]


def test_incremental_correction_ignores_bystander_and_old_source(env):
    m = env.store
    m.upsert_memories(101, [event("项目例会定在东九楼")])
    env.now[0] += 10
    m.upsert_memories(
        101, [{**event("改到西十二楼", correction=True), "publisher": 202, "evidence_speakers": [202]}]
    )
    (only,) = m.search(101, "项目例会")
    assert only["conflict"] and only["event"]["place"] == "东九楼"
    m.upsert_memories(101, [event("地点改为街道口", correction=True)])
    m.upsert_memories(101, [event("地点改回东九楼", correction=True, end_at=env.now[0] - 10)])
    (only,) = m.search(101, "项目例会")
    assert not only["conflict"] and only["event"]["place"] == "街道口"
    assert not m.history(102, only["id"])


def test_explicit_calendar_uses_shanghai_and_valid_input():
    from datetime import datetime
    from packages.core.memory_events import day, ZONE

    stamp = datetime(2026, 12, 31, 23, 59, tzinfo=ZONE).timestamp()
    assert day("明天会议", stamp).isoformat() == "2027-01-01"
    assert day("下周一", stamp).isoformat() == "2027-01-04"
    assert day("2027年1月3日", stamp).isoformat() == "2027-01-03"
    assert day("2月31日", stamp) is None
