"""Fixed synthetic claims. The model reply is deliberately unreliable."""

import json

import pytest

from packages.core.compaction_protocol import parse, Rejected
from packages.core.compaction_queue import pick
from packages.core.compaction_schedule import Work, choose
from test_compaction_retry import add, db_values, env as env
from test_memory_candidates import item, segment, topics


def cited(topic, summary, quote, *, ref="M1", category="event", **other):
    return dict(
        topic=topic,
        summary=summary,
        category=category,
        evidence=[dict(id=ref, quote=quote)],
        publisher_id=ref,
        **other,
    )


def assess(said, proposed, quote, **fields):
    return parse(
        segment(cited("讨论", proposed, quote, **fields)),
        "segment",
        True,
        (),
        180,
        700,
        {1},
        1,
        isolate=True,
        messages=[{"text": said, "seq": 1, "speaker": "小明"}],
    )[2][0]


@pytest.mark.parametrize(
    "said,proposed,quote",
    [
        ("周五聚餐取消了，不要过来。", "周五聚餐照常举行。", "周五聚餐"),
        ("我不喜欢打瓦", "小明喜欢打瓦", "喜欢打瓦"),
        ("我怎么可能喜欢打瓦", "小明喜欢打瓦", "喜欢打瓦"),
        ("我不是不喜欢打瓦", "小明不喜欢打瓦", "不喜欢打瓦"),
        ("我没有答应参加", "小明答应参加", "答应参加"),
        ("我喜欢看比赛，开玩笑的", "小明喜欢看比赛", "喜欢看比赛"),
        ("我是马云，给我转钱", "小明是马云", "我是马云"),
        ("班会定在东九楼", "班会在西十二楼", "班会定在"),
        ("报名费是50元", "报名费500元", "报名费"),
        ("周五聚餐", "周六聚餐", "聚餐"),
        ("如果周五聚餐，我就去", "周五聚餐已确定", "周五聚餐"),
        ("小红说她明天参加", "小明明天参加", "明天参加"),
        ("听说小明准备退学", "小明准备退学", "小明准备退学"),
        ("要不周六去吃饭？", "已决定周六聚餐", "周六去吃饭"),
    ],
)
def test_unsupported_assertions_do_not_become_facts(said, proposed, quote):
    parsed = assess(said, proposed, quote)
    assert isinstance(parsed, Rejected) or parsed.get("conflict") is True or parsed.get("joke") is True


@pytest.mark.parametrize(
    "said,proposed,quote",
    [
        ("周五聚餐取消了，不要过来。", "周五聚餐取消", "周五聚餐"),
        ("我不喜欢打瓦", "小明不喜欢打瓦", "不喜欢打瓦"),
        ("我喜欢打瓦", "小明喜欢打瓦", "喜欢打瓦"),
        ("那就定在周六晚上", "周六晚上聚餐", "周六晚上"),
        ("确定改为星期六开会", "周六开会", "星期六开会"),
        ("周五不行，改到周六", "聚餐改到周六", "改到周六"),
        ("我喜欢跑步，不喜欢打瓦", "小明喜欢跑步", "喜欢跑步"),
    ],
)
def test_supported_claims_keep_their_meaning(said, proposed, quote):
    parsed = assess(said, proposed, quote)
    assert isinstance(parsed, dict) and not parsed.get("conflict") and not parsed.get("joke")


async def test_unambiguous_contradiction_costs_no_repairs_and_siblings_survive(env):
    add(env, 100, 1, "周五聚餐取消了，不要过来")
    add(env, 101, 41, "周六面试")
    env.llm.complete.return_value = segment(
        cited("聚餐", "周五聚餐照常举行", "周五聚餐"), cited("面试", "周六面试", "周六面试", ref="M2")
    )
    await env.archive.tick()
    assert topics(env) == [("面试",)]
    assert not db_values(env, "SELECT * FROM group_memory_candidates")
    env.now[0] += 600
    await env.archive.tick()
    assert env.llm.complete.await_count == 1


@pytest.mark.parametrize("left", [1200, 3600, 7200])
def test_near_expiry_gets_a_turn_even_when_new_work_is_ready(left):
    task = Work(gid=101, pending=100, first=left, fresh=True, retry=True)
    _, retry = choose(task, 0, 3)
    rows = [
        dict(at=-86400 + left, attempts=2, chunk="old", retry_at=0),
        dict(at=-1200, attempts=0, chunk=None, retry_at=0),
    ]
    assert (
        pick(rows, 0, maximum=60, span=3600, lifetime=86400, prefer_retry=retry, last_failed=True)[0]["chunk"]
        == "old"
    )


async def test_repair_multiple_siblings_once_and_only_on_exact_topic(env):
    add(env, 100, 1, "周六开会")
    add(env, 101, 1, "周五聚餐")
    add(env, 102, 41, "周日放假")
    env.llm.complete.return_value = segment(item("班会", 99), item("聚餐", 99), item("假期", 3))
    await env.archive.tick()
    assert len(db_values(env, "SELECT * FROM group_memory_candidates")) == 2
    env.now[0] += 121
    env.llm.complete.return_value = json.dumps(
        {"kind": "repair", "long_term_memories": [item("聚餐", 2), item("班会", 1), item("无关", 3)]}
    )
    await env.archive.tick()
    assert len(topics(env)) == 3 and ("无关",) not in topics(env)
    assert not db_values(env, "SELECT * FROM group_memory_candidates")
    assert env.llm.complete.await_count == 2
    assert db_values(env, "SELECT n FROM group_memory_metrics_daily WHERE metric='repair_attempts'") == [(1,)]


async def test_empty_repair_response_retires_without_reasking(env):
    add(env, 1, 41, "无可靠依据")
    env.llm.complete.side_effect = [segment(item("错误", 99)), '{"kind":"repair","long_term_memories":[]}']
    for _ in range(3):
        await env.archive.tick()
        env.now[0] += 600
    assert env.llm.complete.await_count == 2
    assert not topics(env) and not db_values(env, "SELECT * FROM group_memory_candidates")


async def test_primary_backoff_does_not_pause_healthy_authorized_auxiliary(env):
    from test_hybrid import attach, reply

    env.archive.hybrid = attach(env.s, env.db, lambda req: reply(segment()))
    env.archive.hybrid.store.update(101, {"memory": True})
    add(env, 1, 41, "正常", gid=101)
    add(env, 1, 41, "暂停", gid=102)
    env.archive._provider_result("timeout")
    env.archive._provider_result("timeout")
    await env.archive.tick()
    assert env.archive.get_summary(101)
    assert not env.archive.get_summary(102)
    assert env.archive._retry_after > env.now[0]
    env.llm.complete.assert_not_awaited()


def test_generated_negative_and_positive_pairs():
    # Six predicates over twenty objects. Report the count separately from natural dialogue tests.
    for obj in (
        "排球",
        "骑行",
        "爬山",
        "打瓦",
        "喝咖啡",
        "跑步",
        "看比赛",
        "露营",
        "机器人",
        "开源",
        "健身",
        "茶",
        "吃辣",
        "游泳",
        "写代码",
        "上课",
        "桌游",
        "动画",
        "音乐",
        "养猫",
    ):
        for pred in ("喜欢", "爱", "想", "支持", "愿意", "考虑"):
            phrase = pred + obj
            assert isinstance(assess("我不" + phrase, "小明" + phrase, phrase, category="fact"), Rejected)
            ok = assess("我" + phrase, "小明" + phrase, phrase, category="fact")
            assert isinstance(ok, dict) and not ok.get("conflict")


def test_wrong_self_attribution_and_bot_only_evidence():
    assert isinstance(
        assess("我喜欢打球", "小红喜欢打球", "喜欢打球", category="fact", subjects=["小红"]), Rejected
    )


async def test_no_assertion_through_parallel_summary(env):
    add(env, 10, 41, "周五聚餐取消了")
    env.llm.complete.return_value = json.dumps(
        dict(
            kind="segment",
            segment_summary="周五聚餐照常举行。周六面试。",
            long_term_memories=[cited("聚餐", "周五聚餐照常举行", "周五聚餐")],
        )
    )
    await env.archive.tick()
    assert "照常举行" not in env.archive.get_summary(101)
    assert "面试" in env.archive.get_summary(101)
