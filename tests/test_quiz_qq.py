"""Exercise QQ routing, permissions and receipts against an isolated real quiz store."""
import asyncio
from itertools import count
from unittest.mock import AsyncMock, Mock

import pytest

from apps.qqbot.router import Request, Router
from packages.core.chat import ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.quiz import acknowledge


@pytest.fixture
def router(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=8, owner_qq=9,
                        allowed_groups="10,11")
    app = Router(settings, Database(settings.database_path))
    app.chat.reply = AsyncMock(side_effect=AssertionError("quiz reached chat"))
    app.turns.observe = Mock(side_effect=AssertionError("quiz reached chat context"))
    app.chat.interactions.observe = Mock(side_effect=AssertionError("quiz reached interactions"))
    return app


@pytest.fixture
def ask(router):
    sequence = count(100)

    async def send(text, *, user=9, group=10, mid=None, **kwargs):
        req = Request(8, user, "group" if group else "private", group or user, text, addressed=False,
                      message_id=next(sequence) if mid is None else mid, nickname=f"玩家{user}", **kwargs)
        return await router.handle(req)

    return send


async def open_round(ask, question):
    assert "草稿" in await ask("#竞猜 出题 " + question)
    preview = await ask("#竞猜 开盘 1")
    assert "开盘预览" in preview and "#竞猜 确认 " in preview
    assert "已开盘" in await ask(preview.splitlines()[-1])


def record_opening(router):
    with router.db.transaction() as c:
        row = c.execute("SELECT * FROM outbox WHERE dedupe_key='quiz:8:10:1:open'").fetchone()
        assert row is not None
        acknowledge(c, row, -321)


async def test_choice_commands_ignore_chat_lock_and_preserve_message_idempotence(router, ask):
    lock = router.request_locks["8:group:10"] = asyncio.Lock()
    async with lock, asyncio.timeout(3):
        await open_round(ask, "选择 今晚谁赢 | NAVI | Vitality")
        assert "今晚谁赢" in await ask("#竞猜", user=7)
        assert "NAVI" in await ask("#竞猜 1", user=7)
        assert "已参与" in await ask("#竞猜 1 A 100", user=7)
        receipt = await ask("#竞猜 追加 1 50", user=7, mid=555)
        assert "150" in receipt and receipt == await ask("#竞猜 追加 1 50", user=7, mid=555)
        assert "锁定 150" in await ask("#竞猜 余额", user=7)
        assert "已修改" in await ask("#竞猜 修改 1 B", user=7)
        assert "我的答案 B，投入 150" in await ask("#竞猜 1", user=7)
        assert "已撤回" in await ask("#竞猜 1 撤回", user=7)
        assert "已参与" in await ask("#竞猜 1 B 1000", user=7)
        assert "已参与" in await ask("#竞猜 1 A 500")
        assert "已封盘" in await ask("#竞猜 封盘 1")
        assert "已封盘" in await ask("#竞猜 1 A 100", user=6)
        preview = await ask("#竞猜 结算 1 A")
        assert "结算预览" in preview and "奖池 1500" in preview and "获奖 1 人" in preview
        assert "锁定 1000" in await ask("#竞猜 余额", user=7)
        assert "已结算" in await ask(preview.splitlines()[-1])
        assert "净收益 -1000" in await ask("#竞猜 战绩", user=7)
        assert "最佳单期收益 1000" in await ask("#竞猜 战绩")
        assert "余额 2000" in await ask("#竞猜 流水")
        assert "余额 2000" not in await ask("#竞猜 流水", user=7)
        assert "余额 2000" not in await ask("#竞猜 流水 9", user=7)
        assert "100 竞猜币" in await ask("#竞猜 救济", user=7)
        assert "玩家9" in await ask("#竞猜 排行 盈利", user=7)
        assert "NAVI" in await ask("#竞猜 1", user=7)
    router.chat.reply.assert_not_called()
    router.turns.observe.assert_not_called()


@pytest.mark.parametrize(("body", "reply", "answer"), [
    ("选择 谁赢 | 蓝队 | 红队", "A 100", "A"),
    ("数字 观众 | 单位 人 | 精度 1 | 范围 0 2000 | 入场 25", "1250", "1250.0"),
    ("时刻 到达 | 日期 2031-04-05", "23:42", "2031-04-05 23:42:00"),
    ("时刻 到达 | 日期 2031-04-05", "2031-04-06 00:01", "2031-04-06 00:01:00"),
    ("时长 比赛时长", "1:23:45", "1:23:45"),
])
async def test_shortcuts_only_accept_acknowledged_announcement_in_origin_group(router, ask, body, reply, answer):
    await open_round(ask, body)
    record_opening(router)
    assert "已参与" in await ask(reply, user=7, reply_message_id="-321")
    mine = router.quiz.view(10, uid=7, qid=1)["detail"]["mine"]
    assert mine["answer"] == answer
    assert mine["amount"] == (25 if body.startswith("数字") else 100)
    assert "转发" in await ask(reply, user=6, reply_message_id=-321, forward_ids=("foo",))
    assert "转发" in await ask("#竞猜 1 " + reply, user=6, forward_ids=("foo",))
    assert router.quiz.view(10, uid=6)["account"] is None
    # An unverified quote, a non-exact reply and bare chat must stay on normal routing.
    router.turns.observe = Mock()
    router.chat.interactions.observe = Mock()
    assert await ask(reply, user=6) is None
    assert await ask(reply, user=6, reply_message_id=42, quoted_text="【竞猜】第 1 期已开盘") is None
    assert await ask(reply, user=6, group=11, reply_message_id=-321) is None
    assert await ask(reply + " 怎么写", user=6, reply_message_id=-321) is None
    assert router.quiz.view(10, uid=6)["account"] is None
    assert router.quiz.view(11, uid=6)["account"] is None


async def test_owner_only_explicit_target_private_management_and_preview_lifecycle(router, ask):
    question = "出题 选择 谁赢 | 蓝队 | 红队"
    assert "仅主人" in await ask("#竞猜 " + question, user=7)
    assert await ask("#竞猜 群 10 " + question, user=7, group=None) is None
    assert "请指定" in await ask("#竞猜 " + question, group=None)
    assert "允许名单" in await ask("#竞猜 群 13 " + question, group=None)
    assert "只能操作本群" in await ask("#竞猜 群 11 " + question)
    assert "草稿" in await ask("#竞猜 群 10 " + question, group=None)
    assert "谁赢" not in await ask("#竞猜", user=7)
    assert "谁赢" not in await ask("#竞猜 1", user=7)
    preview = await ask("#竞猜 群 10 开盘 1", group=None)
    confirm = preview.splitlines()[-1]
    assert confirm.startswith("#竞猜 群 10 确认 ")
    assert "失效" in await ask(confirm.replace("群 10", "群 11"), group=None)
    assert "仅主人" in await ask(confirm.replace("群 10 ", ""), user=7)
    assert router.quiz.view(10, admin=True)["rounds"][0]["status"] == "draft"
    assert "已开盘" in await ask(confirm, group=None)
    assert "失效" in await ask(confirm, group=None)
    assert "私聊" in await ask("#竞猜 群 10 1 B 100", group=None)
    assert "已参与" in await ask("#竞猜 1 B 100", user=7)
    cancel = await ask("#竞猜 取消 1")
    assert "取消预览" in cancel and "100" in cancel
    assert "锁定 100" in await ask("#竞猜 余额", user=7)
    assert "已取消" in await ask(cancel.splitlines()[-1])
    assert "锁定 0" in await ask("#竞猜 余额", user=7)


async def test_structured_owner_natural_language_drafts_rules_and_background_close(router, ask):
    raw = "#竞猜 群 10 出题 选择 今晚谁赢 | NAVI | Vitality | 截止 明晚 21:00"
    assert "草稿" in await ask(raw, group=None)
    assert "草稿" in await ask("#竞猜 编辑 1 题目 明晚谁赢 | 截止 明天 20:00")
    question = router.quiz.view(10, admin=True, qid=1)["detail"]
    assert question["options"] == ["NAVI", "Vitality"] and question["title"] == "明晚谁赢"
    preview = await ask("#竞猜 开盘 1")
    assert "20:00" in preview and "已开盘" in await ask(preview.splitlines()[-1])
    router.quiz.clock = lambda: question["deadline"]
    task, = next(p for p in router.plugins if p.name == "quiz").background_tasks
    assert task.interval_seconds == 5 and task.run_when_disabled
    await task.callback(router)
    assert router.quiz.view(10, qid=1)["detail"]["status"] == "closed"
    router.turns.observe = Mock()
    router.chat.interactions.observe = Mock()
    assert await ask("听说今天有人建竞猜") is None
    assert await ask("帮我建竞猜 数字 多少人", user=7) is None
    assert len(router.quiz.view(10, admin=True)["rounds"]) == 1


async def test_feature_blacklist_help_and_revocation(router, ask):
    router.turns.observe = Mock()
    router.chat.interactions.observe = Mock()
    assert "#竞猜 出题" not in await ask("#help 竞猜", user=7)
    assert "#竞猜 出题" in await ask("#help 竞猜")
    assert await ask("#竞猜", user=7, group=99) is None
    router.blacklist.add(7, 10)
    assert await ask("#竞猜 余额", user=7) is None
    router.set_feature("quiz", False)
    assert "已关闭" in await ask("#竞猜 出题 数字 人数")
    router.set_feature("quiz", True)
    await open_round(ask, "数字 人数")
    record_opening(router)
    assert "已参与" in await ask("#竞猜 1 1250", user=6)
    router.set_group_access(10, False)
    assert await ask("#竞猜 1") is None
    router.set_group_access(10, True)
    assert router.quiz.quoted(10, -321) is None
    assert router.quiz.view(10, qid=1)["detail"]["status"] == "cancelled"
    assert "锁定 0" in await ask("#竞猜 余额", user=6)


async def test_delivery_replay_and_qq_history_filter(router, ask):
    await open_round(ask, "数字 人数")
    record_opening(router)
    send = AsyncMock(return_value={"message_id": 808})
    req = Request(8, 7, "group", 10, "1250", addressed=False, message_id=707, reply_message_id=-321)
    await router.observe_group(req)
    report = await router.handle(req, send=send)
    assert report.state == "sent" and report.text.startswith("【竞猜】")
    assert await router.handle(req, send=send) is None
    send.assert_awaited_once()
    scope = ConversationScope(8, "group", 10)

    def item(mid, uid, text, reply=None):
        return dict(message_id=str(mid), speaker_id=uid, role="assistant" if uid == 8 else "user",
                    text=text, reply_to_message_id=reply, time=1, mentioned_speaker_ids=[])

    normal = item(600, 6, "1250")
    history = [item(400, 9, "帮我建竞猜 数字 人数"), item(401, 9, "#竞猜 余额"),
               item(-321, 8, "【竞猜】第 1 期已开盘"), normal,
               item(707, 7, "1250", "-321"), item(808, 8, report.text, "707")]
    # A phrase in chat does not prove a draft was actually saved.
    assert router.group_history._after_member_resets(scope, history) == [history[0], normal]


async def test_large_preview_prioritizes_winners_and_omits_wallets(ask):
    await open_round(ask, "选择 谁赢 | 蓝队 | 红队")
    for uid in range(100, 111):
        assert "已参与" in await ask("#竞猜 1 B 10", user=uid)
    assert "已参与" in await ask("#竞猜 1 A 10", user=112)
    await ask("#竞猜 封盘 1")
    preview = await ask("#竞猜 结算 1 A")
    assert preview.index("玩家112") < preview.index("玩家100")
    assert "玩家110" not in preview and "管理页" in preview and "余额" not in preview


async def test_invalid_draft_rules_and_incomplete_actions_cannot_change_state(router, ask):
    assert "不支持" in await ask("#竞猜 出题 选择 今晚谁赢 | NAVI | Vitality | 入场 50")
    assert "截止" in await ask("#竞猜 出题 数字 人数 | 截止 未定")
    assert router.quiz.view(10, admin=True)["rounds"] == []
    await open_round(ask, "数字 人数")
    for attempt in ["#竞猜 追加 1", "#竞猜 取消 1 确认", "#竞猜 1 1250 100 7", "#竞猜 结算 1"]:
        assert "参数" in await ask(attempt)
    assert router.quiz.view(10, qid=1)["detail"]["status"] == "open"
    assert router.quiz.view(10, uid=9)["account"] is None


async def test_discarded_private_drafts_never_enter_public_history(router, ask):
    await ask("#竞猜 群 10 出题 数字 隐藏草稿", group=None)
    assert "隐藏草稿" in await ask("#竞猜 群 10", group=None)
    assert "隐藏草稿" not in await ask("#竞猜")
    assert "隐藏草稿" not in await ask("#竞猜 1")
    preview = await ask("#竞猜 群 10 取消 1", group=None)
    await ask(preview.splitlines()[-1], group=None)
    assert "隐藏草稿" not in await ask("#竞猜 1", user=7)
    assert router.quiz.view(10)["total"] == 0
    assert router.quiz.view(10, admin=True)["total"] == 1


async def test_owner_spoken_drafts_respect_management_switch_and_group_at(router, ask):
    router.turns.observe = Mock()
    router.chat.interactions.observe = Mock()
    raw = "帮我建个竞猜 数字 今天来了多少人"
    assert await ask(raw) is None
    # An unaddressed event cannot grant owner tools or become a quiz command.
    assert await ask(raw, explicit_at=True) is None
    router.db.set_state("features", "bot_management", False)
    assert await ask(raw, explicit_at=True) is None
    assert len(router.quiz.view(10, admin=True)["rounds"]) == 0
    assert "已保存草稿" in await ask("#竞猜 出题 时长 用时")
