"""Confirmed owner dialogue in SQLite and the actual model message list. No live providers."""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.core import agent_dialogue, site_reader
from packages.core.chat import ConversationScope
from packages.core.personal_tools import PersonalTools
from test_admin_management import env as env
from test_agent_engine import agent as agent, q


@pytest.fixture
def app(agent):
    agent.router.chat.backends.set_private("gpt")
    agent.router.chat.gpt_llm.complete_message.return_value = {"content": "本轮答复"}
    return agent


def stored(app, history):
    with app.db.transaction() as c:
        c.execute(
            "INSERT INTO conversations VALUES(?,?,?,?)",
            (app.memory.scope, "", json.dumps(history), time.time()),
        )


def turn(i, at):
    return [
        dict(role="user", content=f"提问{i}", message_id=str(i), time=at),
        dict(role="assistant", content=f"答复{i}", time=at),
    ]


async def private_turn(app, text, answer, mid):
    req = q(text, mid)
    req.personal = await app.memory.prepare(req)
    req.personal["text"] = "只提供给本轮的背景"
    app.dialogue.confirm(req, SimpleNamespace(receipts=[str(mid + 1000)], text=answer))
    return req


async def test_ordinary_agent_history_caps_at_forty_and_excludes_current_message_id(app):
    app.settings.chat_keep_turns = 1
    history = [m for i in range(1, 24) for m in turn(i, i)]
    history[-4]["content"] += "汉" * 2500 + "过长尾部"
    history[-3]["content"] = "验证码：998877"
    stored(app, history)
    app.router.chat.llm.complete = AsyncMock(return_value="更早历史")
    await app.router.handle(q("提问23", 23))
    messages = app.router.chat.gpt_llm.complete_message.await_args.args[0]
    lines = [m["content"] for m in messages if m["role"] in {"assistant", "user"}]
    assert lines[:4] == ["提问3", "答复3", "提问4", "答复4"]
    assert lines[38].startswith("提问22") and lines[39] == "[已隐藏私密内容]"
    assert lines[-1] == "提问23" and lines.count("提问23") == 1
    assert len(lines[38]) == agent_dialogue.MESSAGE_CHARS and "过长尾部" not in str(messages)
    assert "答复23" not in lines and "998877" not in str(messages)
    with app.db.transaction() as c:
        row = c.execute("SELECT messages FROM conversations WHERE scope=?", (app.memory.scope,)).fetchone()
    assert len(json.loads(row[0])) == 40


async def test_interleaved_history_preserves_roles_times_receipts_and_reset(app):
    await private_turn(app, "私人问题甲", "私人回答甲", 90)
    at = time.time()
    await private_turn(app, "私人问题乙", "私人回答乙", 91)
    stored(app, [*turn(1, at - 1), *turn(2, at)])
    send = AsyncMock(return_value={"message_id": 500})
    result = await app.route(q("继续说明", 92), send)
    assert result.state == "sent"
    call = app.router.chat.gpt_llm.complete_message.await_args
    lines = [(m["role"], m["content"]) for m in call.args[0] if m["role"] in {"assistant", "user"}]
    assert lines[:8] == [
        ("user", "提问1"),
        ("assistant", "答复1"),
        ("user", "私人问题甲"),
        ("assistant", "私人回答甲"),
        ("user", "提问2"),
        ("assistant", "答复2"),
        ("user", "私人问题乙"),
        ("assistant", "私人回答乙"),
    ]
    assert str(lines).count("私人回答乙") == 1
    assert "只提供给本轮的背景" not in str(lines) and not call.kwargs["web_search"]
    with app.db.transaction() as c:
        assert (
            "本轮答复"
            not in c.execute(
                "SELECT messages FROM conversations WHERE scope=?", (app.memory.scope,)
            ).fetchone()[0]
        )
    assert app.db.get_state(agent_dialogue.NS, app.memory.scope)[-1]["answer"] == "本轮答复"
    await app.router.chat.clear(ConversationScope(800, "private", 900))
    await app.router.handle(q("继续说明", 93))
    assert "私人回答" not in str(app.router.chat.gpt_llm.complete_message.await_args)
    assert not app.db.get_state(agent_dialogue.NS, app.memory.scope)


async def test_working_turns_cap_dedupe_and_recheck_project_and_expiry(app):
    now = time.time()
    working = [
        dict(
            at=now - 100 + i,
            incoming=str(i),
            mids=[str(100 + i)],
            project=0,
            epoch=0,
            question=f"私人问{i}",
            answer=f"私人答{i}",
        )
        for i in range(1, 26)
    ]
    working[21]["project"] = 7
    working[22]["at"] -= 86400
    working[23]["epoch"] = 200
    app.db.set_state(agent_dialogue.NS, app.memory.scope, working)
    req = q("私人问25", 25)
    req.personal = await app.memory.prepare(req)
    personal = PersonalTools(app, req, lambda: True)
    rows, private = agent_dialogue.private_history(personal, [], [{"role": "user", "content": "更早的澄清"}])
    assert private and len(rows) == 40
    assert [m["content"] for m in rows] == [s for i in range(2, 22) for s in (f"私人问{i}", f"私人答{i}")]
    req.kind = "group"
    assert agent_dialogue.private_history(personal, [], []) == ([], False)


async def test_site_questions_require_current_grant_and_never_store_answer(app):
    account = "a" * 32
    app.db.set_state(
        site_reader.NS,
        app.memory.scope,
        {account: dict(account=account, status="active", targets=["timetable"])},
    )
    req = q("今天有课吗", 82)
    req.personal = await app.memory.prepare(req)
    req._site_grant = dict(kind="site", target="timetable", account=account, extra="不保存")
    req._hub_query = True
    app.dialogue.confirm(req, SimpleNamespace(receipts=["101"], text="个人课程地点"))
    saved = app.db.get_state(agent_dialogue.NS, app.memory.scope)
    assert "不保存" not in str(saved) and "个人课程地点" not in str(saved)
    later = q("那明天呢", 83)
    later.personal = await app.memory.prepare(later)
    personal = PersonalTools(app, later, lambda: True)
    assert agent_dialogue.private_history(personal, [], []) == (
        [{"role": "user", "content": "今天有课吗"}],
        True,
    )
    app.db.set_state(site_reader.NS, app.memory.scope, {})
    assert not app.valid(later)
    later.personal = await app.memory.prepare(later)
    assert agent_dialogue.private_history(personal, [], []) == ([], False)


@pytest.mark.parametrize(
    "text,flag",
    [
        ("今天的日程", ""),
        ("我有几封邮件", ""),
        ("通用问题", "_private_tool_used"),
        ("查询", "_hub_query"),
        ("通用问题", "_generated_outputs"),
    ],
)
async def test_sensitive_replies_are_not_saved(app, text, flag):
    req = q(text)
    req.personal = await app.memory.prepare(req)
    req.personal["text"] = "本次背景"
    if flag:
        setattr(req, flag, True)
    app.dialogue.confirm(req, SimpleNamespace(receipts=["102"], text="私密信息"))
    assert not app.db.get_state(agent_dialogue.NS, app.memory.scope)


def test_history_text_budget_reserves_every_message_then_favors_recent_multimodal_text():
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,image"}}
    messages = [{"role": "user", "content": f"标记{i}" + "问" * (10 if i < 10 else 2000)} for i in range(39)]
    messages.append(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "标记39" + "问" * 1800 + "\n引用消息资料：原话" + "长" * 800},
                image,
            ],
        }
    )
    window = agent_dialogue.bounded_history(messages)
    last = window[-1]["content"]
    texts = [m["content"] for m in window[:-1]] + [last[0]["text"]]
    assert len(texts) == 40 and all(text.startswith(f"标记{i}") for i, text in enumerate(texts))
    assert sum(map(len, texts)) <= 12000
    assert 300 == len(texts[10]) < len(texts[-1]) == 1200
    assert "省略" in texts[10] and "引用消息资料：原话" in texts[-1]
    assert last[1] == image and len(messages[11]["content"]) > 1200


async def test_unconfirmed_working_turns_and_implicit_old_answers_never_reappear(app):
    req = await private_turn(app, "之前的问题", "较早的回答", 501)
    req.message_id = 502
    app.dialogue.confirm(req, SimpleNamespace(state="partial", receipts=["600"], text="不完整回答"))
    assert len(app.db.get_state(agent_dialogue.NS, app.memory.scope)) == 1
    now = time.time()
    stored(app, [m for i in range(1, 21) for m in turn(i, now + i)])
    await app.router.handle(q("继续讨论", 503))
    messages = app.router.chat.gpt_llm.complete_message.await_args.args[0]
    assert "不完整回答" not in str(messages) and "较早的回答" not in str(messages)
