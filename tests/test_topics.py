"""Topics use bounded, already authorized group messages, independent of media retention."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.core.topics import TopicTracker


def group(gid=101, kind="group"):
    return SimpleNamespace(bot_id=800, target_id=gid, kind=kind, key=f"800:{kind}:{gid}")


def msg(mid, text, uid=201, reply=None, stamp=9_990):
    return dict(message_id=str(mid), text=text, speaker_id=uid, time=stamp, role="user",
                reply_to_message_id=str(reply) if reply else "")


@pytest.fixture
def tracker():
    return TopicTracker(clock=lambda: 10_000)


async def test_explicit_chain_beats_speaker_and_shared_words(tracker):
    rows = [
        msg(1, "明天几点踢足球", 202), msg(2, "明天还有代码评审"), msg(3, "操场晚上七点", 203, 1),
        msg(4, "午餐吃面", 204), msg(5, "刚才好热", 205), msg(6, "团购有人要吗", 206),
        msg(7, "代码评审说下细节", 201),
    ]
    focus = await tracker.select(group(), rows, query="那代码评审呢", sender=201, reply_id=3)
    assert focus.related == [rows[0], rows[2]]
    assert len(focus.recent) == 5 and focus.recent[0] == rows[0]
    assert len(rows) == 7 and rows[0]["text"] == "明天几点踢足球"
    assert not (await tracker.select(group(), rows, query="那代码评审呢", sender=201, reply_id=99)).related
    tracker.clear(group())
    assert not tracker._links


async def test_continuation_and_keyword_selection(tracker):
    rows = [msg(1, "数据库升级定周三"), msg(2, "天气转凉", 202), msg(3, "健身房续费", 203)]
    follow = await tracker.select(group(), rows, query="然后呢", sender=201, message_id=4)
    assert follow.related == [rows[0]]
    match = await tracker.select(group(), rows, query="健身房几点关门", sender=201)
    assert match.related == [rows[2]]
    other = await tracker.select(group(102), [], query="然后呢", sender=201)
    assert not other.related and not other.topic
    private = await tracker.select(group(kind="private"), rows, query="健身房", sender=201)
    assert not private.recent


async def test_expiration_window_limit_and_explicit_parent(tracker):
    rows = [msg(1, "旧报表", stamp=9_100), msg(2, "水稻播种时间"),
            *[msg(i, name, i + 200) for i, name in enumerate(
                ("高山", "作业", "邮局", "折纸", "钱包", "网球", "地铁", "课程"), 3)]]
    assert not (await tracker.select(group(), rows, query="旧报表", sender=201)).related
    assert not (await tracker.select(group(), rows, query="水稻播种", sender=201)).related
    assert len(set(tracker._links[group().key][1].values())) <= 8
    explicit = await tracker.select(group(), rows, query="继续", sender=201, reply_id=2)
    assert explicit.related == [rows[1]]
    long = rows + [msg(i, "哈哈") for i in range(20, 60)]
    assert not (await tracker.select(group(), long, query="继续", sender=201, reply_id=2)).related


async def test_semantic_match_only_after_stronger_signals():
    encoder = SimpleNamespace(ready=True, similarities=AsyncMock(return_value=[.83, .38]))
    tracker = TopicTracker(encoder, clock=lambda: 10_000)
    rows = [msg(1, "还缺两名队员", 202), msg(2, "电池续航如何", 203)]
    focus = await tracker.select(group(), rows, query="人手够不够", sender=201)
    assert focus.related == [rows[0]]
    assert (await tracker.select(group(), rows, query="人手够不够", sender=201, reply_id=2)).related == [rows[1]]
    encoder.similarities.assert_awaited_once()


async def test_cancel_solved_answered_or_switched_but_keep_direct(tracker):
    focus = await tracker.select(group(), [], query="比赛门票怎么买", sender=201, message_id=8)
    for news in (
        [msg(9, "已经解决了")], [msg(9, "官网有售", 202, 8)], [msg(9, "换个话题，晚上吃啥")],
        [msg(9, "门票可以用小程序买", 203)],
        [msg(9, "天气冷了", 202), msg(10, "穿件外套", 203), msg(11, "羽绒服还没收", 202)],
    ):
        assert tracker.review(focus, news) == "cancel"
        assert tracker.review(focus, news, direct=True) == "keep"
    assert tracker.review(focus, [msg(9, "已经解决了", 202, 7)]) == "keep"
    assert tracker.review(focus, [msg(9, "算了", 202)]) == "keep"
    assert tracker.review(focus, [msg(9, "你也要买吗？", 202, 8)]) == "keep"


async def test_only_one_retry_for_a_correction(tracker):
    focus = await tracker.select(group(), [], query="比赛门票怎么买", sender=201, message_id=8)
    update = [msg(9, "补充，是学生票")]
    assert tracker.review(focus, update) == "retry"
    assert tracker.review(focus, update, retried=True) == "keep"
    assert tracker.review(focus, update + [msg(10, "不用了")]) == "cancel"


async def test_focused_summary_has_no_identifiers_secrets_or_unrelated_content(tracker):
    import json

    rows = [
        {**msg(1, "测试小红，烧烤几点集合？QQ 12345678"), "speaker_name": "测试小红"},
        msg(2, " unrelated text", 205),
        msg(3, "密码是secret", 202, 1),
        msg(4, "最终决定在江边六点集合 https://example.org/?token=fake", 202, 1),
        msg(5, "烧烤谁带炉子？", 201, 4),
    ]
    focus = await tracker.select(group(), rows, query="继续", sender=201, reply_id=5)
    data = json.loads(focus.summary)
    for secret in ("测试小红", "12345678", "unrelated", "secret", "example", "fake"):
        assert secret not in focus.summary
    assert "北京时间" in data["时间"] and "本群" in data["来源"]
    assert "江边六点" in data["结论"] and data["未决问题"] == ["烧烤谁带炉子？"]
    assert data["状态"] == "待回答"
    assert "烧烤" not in repr(tracker._links)
    tracker.clock = lambda: 11_000
    old = await tracker.select(group(), rows, query="继续", sender=201, reply_id=5)
    assert not old.summary and not old.topic


async def test_robot_and_unconfirmed_replies_are_not_facts(tracker):
    import json

    messages = [msg(1, "集合时间定在周六"), msg(2, "实际还没定", 202, 1),
                msg(3, "结论是周一", 800, 2)]
    focus = await tracker.select(group(), messages, query="是吗", sender=201, reply_id=3)
    summary = json.loads(focus.summary)
    assert summary["状态"] == "待核对" and summary["结论"] == "暂无明确结论"


@pytest.mark.parametrize("comment", [
    "同问", "我也不知道", "我也想知道答案", "我也不清楚", "我也是", "求解", "还没解决", "我也没找到",
    "是不是去官网买？", "我试试再来回复？", "啊？", "呵呵",
])
async def test_quote_is_not_proof_of_an_answer(tracker, comment):
    focus = await tracker.select(group(), [], query="比赛门票怎么买", sender=201, message_id=8)
    assert tracker.review(focus, [msg(9, comment, 202, 8)]) == "keep"
    assert tracker.review(focus, [msg(9, comment, 202, 8), msg(10, "官网有售", 203, 8)]) == "cancel"
