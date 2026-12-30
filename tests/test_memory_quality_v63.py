"""Held-out synthetic cases for the full extraction and retrieval design."""

import json
from types import SimpleNamespace
import pytest
from packages.core import compaction_protocol, memory_events, memory_lifecycle
from packages.core.chat import ConversationScope
from packages.core.group_memory_tool import GroupMemoryTool
from test_memory_v2 import env as env


def validate(said, result, *, person="小杨", subjects=None):
    item = {
        "topic": "群话题",
        "category": "fact",
        "summary": result,
        "evidence": [{"id": "M1", "quote": said}],
        "publisher_id": "M1",
    }
    if subjects is not None:
        item["subjects"] = subjects
    data = {"kind": "segment", "segment_summary": "大家在讨论。", "long_term_memories": [item]}
    messages = [dict(seq=1, text=said, speaker=person), dict(seq=2, text="收到", speaker="小吴")]
    entry = compaction_protocol.parse(
        json.dumps(data), "segment", True, (), 180, 700, {1, 2}, 2, isolate=True, messages=messages
    )[2][0]
    return isinstance(entry, dict) and not entry.get("conflict")


@pytest.mark.parametrize(
    "said,result",
    [
        ("我喜欢吃火锅", "小杨不喜欢吃火锅"),
        ("春游没有取消，还是照常出发。", "春游已经取消。"),
        ("我们明天再见", "我们今天再见"),
        ("例会改在下周三", "例会改在这周三"),
        ("校庆活动原定周二，改到周三。", "校庆活动定在周二。"),
        ("明天在教学楼东侧集合", "后天在教学楼东侧集合"),
        ("我喜欢打篮球", "小吴喜欢打篮球"),
        ("我不想报名游泳", "小吴不想报名游泳"),
        ("我准备参加春游", "小吴准备参加春游"),
        ("小杨计划于2027年2月8日到达", "小杨计划于2026年2月8日到达"),
    ],
)
def test_wrong_relative_times_attribution_or_reversed_polarity_are_not_saved(said, result):
    assert not validate(said, result)


@pytest.mark.parametrize(
    "said,result",
    [
        ("我喜欢吃火锅", "小杨喜欢吃火锅"),
        ("春游没有取消，还是照常出发。", "春游没有取消。"),
        ("我和小吴准备去春游", "小杨和小吴要去春游"),
        ("我们明天再见", "明天再见"),
        ("校庆活动原定周二，改到周三。", "校庆活动改到周三。"),
        ("我喜欢爬山，但不喜欢溜冰", "小杨不喜欢溜冰"),
        ("周三讨论出行方案", "周三有人讨论出行方案"),
    ],
)
def test_valid_mixed_statements_are_retained(said, result):
    assert validate(said, result)


def test_each_repeating_wrong_or_right_speaker_link_has_expected_outcome():
    accepted, wrong = 0, 0
    for game in ("羽毛球", "围棋", "骑行", "长跑", "游泳", "排球", "唱歌", "滑雪", "打球", "露营"):
        for verb in ("喜欢", "不喜欢", "想", "支持", "爱", "准备", "打算", "报名", "参加", "讨厌"):
            said = "我" + verb + game
            accepted += int(validate(said, "小杨" + verb + game, subjects=["小杨"]))
            wrong += int(validate(said, "小吴" + verb + game, subjects=["小吴"]))
    print(f"fact attribution valid={accepted}/100 wrong={wrong}/100")
    assert accepted >= 98 and wrong <= 2


def test_corrections_duplicates_history_and_isolation(env):
    # Names share a generic suffix. Speaker, current event and earlier version must agree per query.
    meta = SimpleNamespace(db=env.db, group_memory=env.store, settings=env.settings)
    scope = ConversationScope(800, "group", 101)
    labels = [
        team + sport + "安排"
        for team in "海星 松鼠 湖畔 竹林 风车 水杉 青石 小鹿 云端 星河".split()
        for sport in "羽毛球 跑步 乒乓球 桌游 开会 篮球 露营 研讨会 聚餐 出行".split()
    ]
    original = []
    changed = []
    for label in labels:
        key = dict(
            topic=label,
            category="decision",
            event_key=label,
            publisher=201,
            speakers=[201, 203],
            evidence_speakers=[201],
        )
        original.append(dict(key, summary=label + "原定明天上午九点。"))
        summary = label + "改为后天下午三点。"
        changed.append(
            dict(key, summary=summary, correction=True, proofs=[memory_lifecycle.fingerprint(summary)])
        )
    env.store.upsert_memories(101, original)
    env.store.upsert_memories(102, [dict(original[0], summary="隔壁群改到十点。")])
    env.now[0] += 30
    env.store.upsert_memories(101, changed)
    env.now[0] += 30
    env.store.upsert_memories(101, [dict(row, correction=False) for row in changed])
    latest = history = duplicates = 0
    for label in labels:
        tool = GroupMemoryTool(meta, scope, question=label + "原来怎么说的？", sender=201)
        hits = tool.call({"query": label}, name="get_group_event")
        assert hits["ok"] and "隔壁群" not in str(hits)
        if not hits["items"]:
            continue
        item = hits["items"][0]
        latest += int(len(hits["items"]) == 1 and "后天" in item["summary"] and "明天" not in str(hits))
        versions = tool.call({"id": item["id"]}, name="get_event_history")
        history += int(any("明天上午九点" in v["summary"] and v["topic"] == label for v in versions["items"]))
        duplicates += int(item["version"] > 2 or len(hits["items"]) > 1)
    print(f"corrected={latest}/100 history={history}/100 duplicate={duplicates}/100")
    assert latest >= 98 and history >= 90 and duplicates <= 3
    env.store.reset_member(101, 201)
    assert not env.store.has_memories(101) and env.store.has_memories(102)


def test_decimal_and_version_numbers_do_not_become_event_dates():
    for text in ("测试版本v6.3", "每人补贴7.5元", "购物清单2.5公斤"):
        assert not memory_events.day(text, 2_000_000_000.0)


def test_replay_of_the_same_correction_and_deliberate_further_move(env):
    base = dict(topic="项目计划", category="decision", publisher=201, speakers=[201], evidence_speakers=[201])
    env.store.upsert_memories(101, [dict(base, summary="原定今天九点到。")])
    new = "改到明天晚上八点出发"
    change = dict(base, summary=new, correction=True, proofs=[memory_lifecycle.fingerprint(new)])
    env.now[0] += 10
    env.store.upsert_memories(101, [change])
    (target,) = env.store.list_items(101)["items"]
    env.now[0] += 10
    env.store.upsert_memories(101, [dict(change, speakers=[201, 203])])
    (echoed,) = env.store.list_items(101)["items"]
    assert echoed["version"] == target["version"] and echoed["confirmed_at"] == target["confirmed_at"]
    env.now[0] += 10
    text = "改到明天晚上七点出发"
    env.store.upsert_memories(101, [dict(change, summary=text, proofs=[memory_lifecycle.fingerprint(text)])])
    (current,) = env.store.list_items(101)["items"]
    assert current["event"]["time"] == "19:00" and current["version"] == target["version"] + 1
    assert env.store.reset_member(101, 203) == 1
