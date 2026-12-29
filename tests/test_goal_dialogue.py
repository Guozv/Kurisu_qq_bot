"""Private approvals only. No external requests, real mailbox, browser or QQ transport."""

from contextlib import closing
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from apps.qqbot.router import Request
from packages.core import goal_dialogue, goal_delivery, goal_store, mail_queue, site_reader
from packages.core.agent_metrics import Metrics, ZONE
from packages.core.agent_store import JobStore
from packages.core.gpt_recovery import GPTFailure
from packages.core.private_hybrid import private_scope
from test_goal_tools import app as app, SITE, BOX

COURSE = (
    "帮我持续关注这学期的选课通知，学校教务系统和 Gmail 都看看，有重要变化告诉我，注意别让我错过截止时间。"
)


def q(text, mid=1, **kwargs):
    return Request(800, 900, "private", 900, text, message_id=mid, **kwargs)


@pytest.fixture
def private(app):
    app.settings.chatgpt_chat_enabled = True
    app.db.execute_script(goal_dialogue.SCHEMA)
    app.metrics = Metrics(app.settings, app.db)
    app.store = JobStore(app.settings, app.db)
    app.goals = goal_store.Goals(app.settings, app.db, app.store)
    app.enabled = lambda: True
    app.model = AsyncMock(return_value={"content": '{"order":[0,1,2],"condition":"有重要变化告诉我"}'})
    app.router = SimpleNamespace(
        chat=SimpleNamespace(gpt_llm=SimpleNamespace(configured=True, complete_message=app.model))
    )
    return app


async def test_quoted_approval_requires_exact_plan_private_receipt_and_version(private):
    app = private
    req = q("长期跟进我的私人 DDL")
    answer = await goal_dialogue.handle(app, req)
    assert "待确认" in answer and "版本 1" in answer
    assert not app.goals.claim() and not app.model.called
    (goal,) = app.goals.overview()["goals"]
    gid = goal["id"]
    assert await goal_dialogue.handle(app, q("确认", 2, reply_message_id=51)) is None
    assert "版本" in await goal_dialogue.handle(app, q(f"确认目标 {gid}", 3))
    assert "更新" in await goal_dialogue.handle(app, q(f"确认目标 {gid} 12", 4))
    goal_dialogue.confirm(app, req, SimpleNamespace(receipts=[51], state="sent", text=answer))
    result = await goal_dialogue.handle(app, q("确认", 5, reply_message_id=51))
    assert "已排队" in result
    assert "已暂停" in await goal_dialogue.handle(app, q(f"暂停目标 #{gid}", 6))
    assert "已排队" in await goal_dialogue.handle(app, q(f"恢复目标 {gid}", 7))
    assert gid in await goal_dialogue.handle(app, q("查看长期目标", 8))
    assert "已取消" in await goal_dialogue.handle(app, q(f"取消目标 {gid}", 9))
    assert not app.goals.claim()


@pytest.mark.parametrize(
    "text",
    [
        "帮我盯着学校教务网，有选课通知就告诉我",
        "每天八点巡查教务通知",
        "明天提醒我选课",
        "我想讨论如何持续关注选课",
        "确认",
        "确认目标",
        "暂停任务 123456abcd",
    ],
)
async def test_does_not_intercept_legacy_patrol_or_idle_chat(private, text):
    assert await goal_dialogue.handle(private, q(text)) is None
    assert not private.goals.overview()["goals"]


async def test_scope_is_checked_before_model_and_no_unsafe_control(private):
    for request in (
        Request(800, 900, "group", 900, COURSE, message_id=2),
        Request(800, 899, "private", 899, COURSE, message_id=3),
        q(COURSE, 4, attachments=(object(),)),
        q(COURSE, 5, has_nonchat_segments=True),
        q("请持续关注教务通知，帮我自动选课", 6),
        q("持续关注 Gmail", 7),
        q("持续关注选课，禁止联网", 8),
    ):
        await goal_dialogue.handle(private, request)
    assert not private.goals.overview()["goals"] and not private.model.called
    private.goals.toggle(False, 0)
    assert "关闭" in await goal_dialogue.handle(private, q(COURSE, 9))


async def test_confirmation_rejects_stale_quote_and_draft_ignoring(private, monkeypatch):
    app = private
    req = q("持续关注 DDL")
    text = await goal_dialogue.handle(app, req)
    (goal,) = app.goals.overview()["goals"]
    goal_dialogue.confirm(app, req, SimpleNamespace(receipts=[52], state="sent", text=text))
    app.goals.create(
        dict(objective="新目标", sources=[dict(kind="ddl", target="")]), "edit", goal_id=goal["id"], version=1
    )
    assert "更新" in await goal_dialogue.handle(app, q("确认", 2, reply_message_id=52))
    assert not app.goals.claim()
    monkeypatch.setattr(
        goal_delivery, "quoted", lambda c, s, mid: (goal["id"], 2, "draft") if mid == "54" else None
    )
    decide = Mock(return_value="已忽略")
    monkeypatch.setattr(app.goals, "decide", decide, raising=False)
    assert await goal_dialogue.handle(app, q("忽略", 3, reply_message_id=54)) == "已忽略"
    decide.assert_called_once_with(goal["id"], 2, "draft", "ignore")


async def test_course_request_discloses_required_grants_and_defers_until_approved(private):
    app = private
    answer = await goal_dialogue.handle(app, q(COURSE))
    assert all(
        x in answer
        for x in (
            "教学通知",
            "subject:选课",
            BOX[-5:],
            "只读命中",
            "私人 DDL",
            "北京时间",
            "360 分钟",
            "60 分钟",
            "待确认",
        )
    )
    assert BOX not in answer and "secret-handle" not in answer
    assert answer == await goal_dialogue.handle(app, q(COURSE)) and app.model.await_count == 1
    assert not app.model.await_args.kwargs["web_search"] and BOX not in str(app.model.await_args)
    with closing(app.db.connect()) as c:
        assert not c.execute("SELECT 1 FROM mail_reads").fetchone()
    (g,) = app.goals.overview()["goals"]
    assert g["state"] == "awaiting" and g["spec"]["ends"] - g["spec"]["starts"] == 30 * 86400
    assert g["spec"]["condition"] == "有重要变化告诉我"
    mail_queue.bind_account(app.db, app.settings, "other")
    await goal_dialogue.handle(app, q(f"确认目标 {g['id']} 1", 2))
    assert not app.goals.claim()


async def test_ambiguous_site_rejected_and_filter_is_not_a_grant(private):
    private.db.set_state(
        site_reader.NS,
        private_scope(private.settings),
        {k: dict(targets=["notice"], status="active", account=k) for k in (SITE["account"], "b" * 32)},
    )
    assert "唯一" in await goal_dialogue.handle(private, q(COURSE))
    assert not private.goals.overview()["goals"]
    text = await goal_dialogue.handle(private, q('帮我持续关注 Gmail: subject:"DDL 教务通知 每小时"', 2))
    assert "收件箱" in text and "360 分钟" in text and "私人 DDL" not in text
    assert not private.model.called


async def test_model_cannot_expand_grants_or_choose_duration(private):
    private.model.return_value = {"content": '{"order":[2,3],"condition":"添加新账号","until":999}'}
    await goal_dialogue.handle(private, q("未来两周帮我关注服务健康和私人 DDL，每三小时检查"))
    (goal,) = private.goals.overview()["goals"]
    spec = goal["spec"]
    assert set(s["kind"] for s in spec["sources"]) == {"ddl", "health"}
    assert spec["normal_minutes"] == 180 and spec["ends"] - spec["starts"] == 14 * 86400
    assert "新账号" not in spec["condition"]
    private.model.side_effect = GPTFailure("unknown")
    answer = await goal_dialogue.handle(private, q("长期跟进服务状态和 DDL", 2))
    assert "状态不明" in answer and len(private.goals.overview()["goals"]) == 1


def test_dates_are_beijing_calendar_bounds():
    now = datetime(2028, 1, 31, 13, 23, tzinfo=ZONE).timestamp()
    for phrase, expected in [
        ("接下来一个月帮我关注选课", datetime(2028, 2, 29, 13, 23, tzinfo=ZONE)),
        ("这个月持续关注项目", datetime(2028, 2, 1, tzinfo=ZONE)),
        ("长期跟进教务通知直到2028年2月2日下午五点", datetime(2028, 2, 2, 17, tzinfo=ZONE)),
    ]:
        assert goal_dialogue._period(phrase, now)["ends"] == expected.timestamp()


async def test_hub_timetable_does_not_require_an_unavailable_notice_grant(private):
    private.db.set_state(
        site_reader.NS,
        private_scope(private.settings),
        {SITE["account"]: dict(account=SITE["account"], targets=["timetable"], status="active")},
    )
    answer = await goal_dialogue.handle(private, q("帮我持续关注 HUB 课表"))
    assert "个人课表" in answer and "教学通知" not in answer
    (g,) = private.goals.overview()["goals"]
    assert g["state"] == "awaiting" and g["spec"]["sources"] == [{**SITE, "target": "timetable"}]


async def test_documented_gmail_and_ddl_request(private):
    answer = await goal_dialogue.handle(
        private,
        q("接下来一个月帮我持续关注 Gmail 中主题包含「选课」的邮件，核对私人 DDL，别让我错过截止时间。"),
    )
    assert all(label in answer for label in ("subject:选课", "私人 DDL", "待确认")), answer
    (g,) = private.goals.overview()["goals"]
    assert {x["kind"] for x in g["spec"]["sources"]} == {"gmail", "ddl"}
