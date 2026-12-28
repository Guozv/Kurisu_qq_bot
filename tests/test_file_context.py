"""Full owner routing and delivery tests with synthetic files and QQ history."""

import hashlib
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.document_chat import answer
from packages.core import file_context, personal_delivery
from packages.core.chat import ConversationScope
from test_admin_management import env as env
from test_artifact_view import copy_id as copy_id, _sandbox
from test_document_agent import doc as doc, out
from test_file_reference import message, FID
from test_private_documents import req

ASK = "根据这个，帮我分析如何选课"


def ack(doc):
    with doc.db.transaction() as c:
        row = out(doc.db)[0]
        c.execute("UPDATE outbox SET status='sent' WHERE body=?", (row["body"],))
        personal_delivery.acknowledged(doc.db, c, row, hashlib.sha256(FID.encode()).hexdigest())
        c.execute("UPDATE personal_receipts SET at=?", (int(time.time()) - 3000,))


def setup(doc):
    doc.gpt.return_value = {"content": "建议优先核对必修 [1]。你准备选哪学期的课，已经修了多少学分？"}
    doc.s.chatgpt_chat_enabled = True
    ack(doc)
    return doc.router.personal


def gateway(doc, *, prev=True):
    at = int(time.time()) - 3000
    rows = [message(123, at, fid=FID)]
    if not prev:
        rows.append(message(126, at + 20, user=900, text="另一个话题"))
    rows.append(message(141, at + 3000, user=900, text=ASK))

    async def call(action, params, **kwargs):
        if action == "get_msg":
            return message(129, at)
        assert action == "get_friend_msg_history"
        return dict(messages=rows)

    doc.router.chat.media.napcat.call = AsyncMock(side_effect=call)


@pytest.mark.parametrize("legacy", [False, True])
async def test_previous_file_or_legacy_fifty_minutes_later(doc, copy_id, legacy):
    app = setup(doc)
    gateway(doc)
    if legacy:
        with doc.db.transaction() as c:
            c.execute("DELETE FROM state WHERE namespace=?", (file_context.NS,))
    request = req(ASK, 141, message_time=int(time.time()))
    send = AsyncMock(return_value={"message_id": 175})
    result = await app.route(request, send)
    assert result and result.state == "sent" and "原件第 2 页" in result.text
    assert request.personal["artifact"]["id"] == copy_id
    prompt = str(doc.gpt.await_args)
    assert "Page2" in prompt and "Page4" in prompt and "Page1" not in prompt and "Page5" not in prompt
    assert doc.router.chat.media.napcat.call.await_count == int(legacy)
    state = doc.db.get_state(file_context.NS, doc.lib.scope)
    assert state["refs"] == [dict(kind="artifact", id=copy_id)]
    assert not any(x in str(state) for x in ("Page2", "选课", "必修"))
    with closing(doc.db.connect()) as c:
        for table in ("private_work", "conversations"):
            assert not c.execute(f"select count(*) from {table}").fetchone()[0]
    follow = req("那选修学分呢？", 170)
    await app.route(follow, AsyncMock(return_value={"message_id": 180}))
    assert follow.personal["artifact"]["id"] == copy_id


@pytest.mark.parametrize("interrupt", ["", "timeout", "reset", "unrelated", "disabled"])
async def test_pending_read_question_only_after_confirmed_receipt(doc, copy_id, interrupt):
    app = setup(doc)
    gateway(doc, prev=False)
    with doc.db.transaction() as c:
        c.execute("DELETE FROM state WHERE namespace=?", (file_context.NS,))
    send = AsyncMock(return_value={"message_id": 175})
    result = await app.route(req(ASK, 141, message_time=int(time.time())), send)
    assert "引用" in result.text
    doc.gpt.assert_not_awaited()
    if interrupt == "timeout":
        data = doc.db.get_state(file_context.NS, doc.lib.scope)
        doc.db.set_state(file_context.NS, doc.lib.scope, dict(data, until=time.time() - 1))
    if interrupt == "reset":
        await doc.router.chat.clear(ConversationScope(800, "private", 900))
    if interrupt == "unrelated":
        file_context.begin(app, req("今天天气如何", 148))
    if interrupt == "disabled":
        app.memory.configure({"documents": False})
        app.memory.configure({"documents": True})
    follow = req("就是这份", 151, reply_message_id=129, quoted_text="[文件]")
    result = await app.route(follow, AsyncMock(return_value={"message_id": 176}))
    if interrupt:
        doc.gpt.assert_not_awaited()
        assert result and "选课" not in result.text
    else:
        assert follow.personal["artifact"]["id"] == copy_id
        assert "选课" in str(doc.gpt.await_args) and "Page1" not in str(doc.gpt.await_args)
        assert "建议" in result.text
    assert not doc.db.get_state(file_context.NS, doc.lib.scope).get("question")


async def test_quoted_deleted_copy_does_not_fall_back_to_original(doc, copy_id):
    app = setup(doc)
    gateway(doc)
    with doc.db.transaction() as c:
        c.execute("DELETE FROM owner_artifacts")
    result = await app.route(
        req(ASK, 141, reply_message_id=129, quoted_text="[文件]"), AsyncMock(return_value={"message_id": 175})
    )
    assert "失效" in result.text
    doc.gpt.assert_not_awaited()


async def test_sandbox_output_without_sources_is_guarded(doc):
    app = doc.router.personal
    aid = _sandbox(doc, "result.csv", b"x,y\n1,2\n")
    with doc.db.transaction() as c:
        file_context._store(
            c,
            doc.lib.scope,
            time.time(),
            [dict(kind="artifact", id=aid)],
            [130],
            ticket=file_context._ticket(c, doc.s),
        )
    question = req("这份表格说了什么？", 145, reply_message_id=130)
    file_context.begin(app, question)
    doc.gpt.return_value = {"content": "表中有两列 [1]。"}
    doc.s.chatgpt_chat_enabled = True
    await answer(doc.router, question)
    assert question.personal["artifact"]["id"] == aid and not question.personal["documents"]
    assert app.valid(question)
    app.dialogue.confirm(question, SimpleNamespace(receipts=[141]))
    assert not doc.db.get_state("agent_working_turns", doc.lib.scope)
    with doc.db.transaction() as c:
        c.execute("DELETE FROM owner_artifacts")
    assert not app.valid(question)


@pytest.mark.parametrize(
    "text",
    [
        "根据这个整理后发送给我",
        "根据这个分析再保存",
        "根据这份研究后每天提醒",
        "根据这个如何选课，验证码 123456",
    ],
)
def test_no_action_or_secret_replayed(text):
    q = req(text)
    file_context.clarification(q, SimpleNamespace())
    assert not getattr(q, "_file_unresolved", None)


async def test_unconfirmed_question_not_kept_or_reused(doc, copy_id):
    app = setup(doc)
    gateway(doc, prev=False)
    with doc.db.transaction() as c:
        c.execute("DELETE FROM state WHERE namespace=?", (file_context.NS,))
    assert "引用" in await doc.router.handle(req(ASK, 141))
    assert not doc.db.get_state(file_context.NS, doc.lib.scope)
    assert "已找到" in await app.router.handle(req("这个", 151, reply_message_id=129, quoted_text="[文件]"))
    doc.gpt.assert_not_awaited()


async def test_no_source_fallback_for_save_export_mismatch_or_off_topic(doc, copy_id):
    app = setup(doc)
    with closing(doc.db.connect()) as c:
        focus = personal_delivery.state(c, file_context.NS, doc.lib.scope)
    for text in ("这个 PDF 有几页？", "这个文件的毕业要求是什么？"):
        doc.db.set_state(file_context.NS, doc.lib.scope, focus)
        q = req(text, 131)
        file_context.begin(app, q)
        await answer(doc.router, q)
        assert q.personal["artifact"]["id"] == copy_id
    for text in ("把这个文件保存到知识库", "分析 unknown.pdf", "把这个文件第 2 页导出成 PDF"):
        doc.db.set_state(file_context.NS, doc.lib.scope, focus)
        q = req(text, 132)
        file_context.begin(app, q)
        assert await answer(doc.router, q)
        assert not q.personal or q.personal.get("artifact")
        assert doc.lib.list(0)["items"][0]["expires"]
    for q in (
        req("那明天天气呢？"),
        req("那我应该买什么电脑？"),
        req("根据这个分析一下", forward_ids=("sample",)),
    ):
        doc.db.set_state(file_context.NS, doc.lib.scope, focus)
        file_context.begin(app, q)
        assert await answer(doc.router, q) is None


async def test_result_quote_retained_but_invalid_after_removal(doc):
    app = doc.router.personal
    aid = _sandbox(doc, "data.csv", b"x,y\n1,2\n")
    with doc.db.transaction() as c:
        file_context._store(
            c,
            doc.lib.scope,
            time.time(),
            [dict(kind="artifact", id=aid)],
            [160],
            ticket=file_context._ticket(c, doc.s),
        )
    file_context.begin(app, req("换个话题", 162))
    q = req("这份表格的内容", 163, reply_message_id=160, quoted_text="表格处理结果")
    file_context.begin(app, q)
    doc.gpt.return_value = {"content": "表格内容 [1]。"}
    await answer(doc.router, q)
    assert q.personal["artifact"]["id"] == aid
    with doc.db.transaction() as c:
        c.execute("DELETE FROM owner_artifacts")
        assert c.execute("select count(*) from owner_result_replies").fetchone()[0] == 0


@pytest.mark.parametrize("quoted", [True, False])
async def test_calculation_cannot_switch_to_same_named_source(doc, quoted):
    doc.lib.add("result.csv", b"x,y\n5,100", reply=911)
    assert await doc.lib.tick()
    aid = _sandbox(doc, "result.csv", b"x,y\n1,2\n")
    app = doc.router.personal
    with doc.db.transaction() as c:
        file_context._store(
            c,
            doc.lib.scope,
            time.time(),
            [dict(kind="artifact", id=aid)],
            [130],
            ticket=file_context._ticket(c, doc.s),
        )
    if quoted:
        file_context.begin(app, req("算了，下个话题", 162))
    q = req(
        "请统计这份 result.csv 的总和",
        163,
        reply_message_id=130 if quoted else None,
        quoted_text="计算结果" if quoted else "",
    )
    response = await doc.router.handle(q)
    assert "后台队列" in response
    assert q.personal["artifact"]["id"] == aid
    with closing(doc.db.connect()) as c:
        plan = c.execute("select plan from workflow_inputs").fetchone()[0]
        assert aid in plan and '"docs":[]' in plan.replace(" ", "")
