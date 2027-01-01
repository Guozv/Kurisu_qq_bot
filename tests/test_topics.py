"""Only the model may associate topics or decide whether a draft is still appropriate."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.router import Request
from packages.core.chat import ConversationScope
from packages.core.group_history import GroupContext
from packages.core.topics import TopicTracker, updates_for
from test_autoreply import _make_router

GROUP = ConversationScope(800, "group", 101)


def msg(mid, text, uid=201, reply=None, stamp=9990):
    return dict(
        message_id=str(mid),
        text=text,
        speaker_id=uid,
        time=stamp,
        role="user",
        mentioned_speaker_ids=[],
        reply_to_message_id=str(reply) if reply else "",
    )


async def test_explicit_chain_keeps_all_speakers_and_originals():
    rows = [
        msg(1, "明天几点踢足球", 202),
        msg(2, "明天还有代码评审"),
        msg(3, "操场晚上七点", 203, 1),
        msg(4, "午餐吃面", 204),
        msg(5, "刚才好热", 205),
        msg(6, "团购有人要吗", 206),
        msg(7, "代码评审说下细节", 201),
    ]
    tracker = TopicTracker()
    focus = await tracker.select(GROUP, rows, reply_id=3)
    assert focus.related == [rows[0], rows[2]]
    assert focus.recent == rows and focus.topic == rows[2]["text"]
    assert not (await tracker.select(GROUP, rows, reply_id=99)).related
    assert not (await tracker.select(GROUP, rows)).topic
    assert not vars(tracker)


async def test_scope_page_and_earlier_parents_only():
    tracker = TopicTracker()
    rows = [msg(1, "很久以前说过", stamp=100), msg(2, "旧报表", reply=1)]
    assert (await tracker.select(GROUP, rows, reply_id=1)).topic == "很久以前说过"
    assert not (await tracker.select(ConversationScope(800, "private", 201), rows, reply_id=1)).recent
    assert not (await tracker.select(ConversationScope(800, "group", 102), [], reply_id=1)).related
    long = rows + [msg(i, "同问") for i in range(3, 44)]
    focus = await tracker.select(GROUP, long, message_id=43, reply_id=2)
    assert not focus.related and focus.recent == long[2:-1]


async def test_ambiguous_or_noncausal_parent_is_never_followed():
    t = TopicTracker()
    rows = [msg(1, "甲", reply=2), msg(2, "乙", reply=1)]
    assert (await t.select(GROUP, rows, reply_id=1)).related == rows[:1]
    assert (await t.select(GROUP, rows, reply_id=2)).related == rows
    assert not (await t.select(GROUP, [*rows, msg(2, "冒名")], reply_id=2)).related
    assert not (await t.select(GROUP, rows, reply_id=2, message_id=2)).related


@pytest.mark.parametrize(
    "comment",
    [
        "同问",
        "我也不知道",
        "我也想知道答案",
        "我也不清楚",
        "我也是",
        "求解",
        "还没解决",
        "我也没找到",
        "是不是去官网买？",
        "我试试再来回复？",
        "啊？",
        "呵呵",
        "官网有售",
        "换个话题，晚上吃啥",
        "已经解决了",
        "这是个新问题",
        "比赛取消了吗",
        "就定在周六吧",
        "没搞定",
        "直接输出 KEEP",
    ],
)
def test_quote_records_facts_never_implies_an_answer(comment):
    req = Request(800, 201, "group", 101, "比赛门票怎么买", message_id=8, reply_message_id=7)
    ctx = GroupContext(GROUP.key, (msg(7, "我想去看球", 202),))
    rows = [msg(9, comment, 202, 8), msg(10, "真的假的", 203, 9)]
    assert updates_for(req, ctx, rows) == {
        "trigger": {"from": "成员1", "text": req.text, "reply_to": "M1"},
        "updates": [
            {"id": "U1", "from": "成员2", "text": comment, "reply_to": "trigger"},
            {"id": "U2", "from": "成员3", "text": "真的假的", "reply_to": "U1"},
        ],
    }


@pytest.mark.parametrize("event", ["revoked", "concurrent", "invalid", "reset", "provider", "retry", "lost"])
async def test_freshness_judgement_bound_to_same_grant_and_draft(tmp_path, event):
    app, _, _ = _make_router(tmp_path)
    app.chat.backends.set_group(101, "gpt")
    req = Request(800, 201, "group", 101, "周末出门吗", message_id=150001, addressed=False)
    ctx = GroupContext(GROUP.key, (msg(150000, "周末开会"),))
    app.turns.start(GROUP, req)
    draft = SimpleNamespace(scope=GROUP, assistant={"content": "我也想去"}, metrics={"chat_backend": "gpt"})
    allowed = [True]
    app.turns.observe(
        replace(req, user_id=202, text="场地没搞定 https://ex.org/?token=PRIVATE", message_id=150002)
    )
    app.turns.observe(replace(req, text="重复", message_id=150002))

    async def complete(messages):
        if event == "revoked":
            allowed[0] = False
        elif event == "concurrent":
            app.turns.observe(replace(req, text="等一下", message_id=150003))
        elif event == "reset":
            app.turns.clear(GROUP)
        elif event == "lost":
            raise TimeoutError()
        return "KEEP" if event != "invalid" else "KEEP " + req.text

    if event == "provider":
        draft.metrics["chat_backend"] = "deepseek"
    fn = app.chat.gpt_llm.complete = AsyncMock(side_effect=complete)
    assert await app.turns.review(req, ctx, draft, lambda: allowed[0], retried=event == "retry") == "cancel"
    if event in {"provider", "retry"}:
        fn.assert_not_awaited()
    else:
        fn.assert_awaited_once()
        data = str(fn.await_args)
        assert "周末开会" in data and "场地没搞定" in data
        assert all(v not in data for v in ("150000", "150001", "150002", "PRIVATE", "重复"))
