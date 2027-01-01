"""End-to-end and transaction probes using only made-up document material."""

import asyncio
from contextlib import closing
from types import SimpleNamespace
import sys
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.document_chat import _context
from packages.core import file_continuation as fc, file_context, private_reliability
from packages.core.chat import ConversationScope
from test_admin_management import env as env
from test_artifact_view import copy_id as copy_id
from test_document_agent import doc as doc
from test_file_context import setup
from test_private_documents import req


ASK = "帮我分析这份方案，我应该如何选课？"
REQUEST = "请补充你的成绩单,我可以逐项核对。"
TRANSCRIPT = (
    "本 科 生 成 绩 一 览 表\n课程名称 学分 成绩 课程名称 学分 成绩\n虚构课程 3 通过\n示例课程 1.5 86"
)


def status(x):
    with closing(x.db.connect()) as c:
        return fc.status(c, x.s)


def mock_submit(env, monkeypatch):
    env.jobs = []

    def submit(app, c, **kw):
        assert c.in_transaction
        env.jobs.append(kw)
        return "demo-job"

    monkeypatch.setitem(sys.modules, "packages.core.document_workflow", SimpleNamespace(submit=submit))


@pytest.fixture
async def ready(doc, copy_id, monkeypatch):
    app = setup(doc)
    doc.app = app
    doc.aid = copy_id
    fc.install(doc.db)
    mock_submit(doc, monkeypatch)
    doc.gpt.return_value = {"content": "建议先核对必修课 [1]。" + REQUEST}
    result = await app.route(req(ASK, 141), AsyncMock(return_value={"message_id": 171}))
    assert result and REQUEST in result.text
    assert status(doc)["state"] == "waiting"
    return doc


def inbound(x, n=201, *, quote=None):
    q = req("", n, document_files=({"name": "合成.pdf", "file_id": "synthetic"},), reply_message_id=quote)
    file_context.begin(x.app, q)
    item = x.lib.add(f"合成{n}.pdf", b"%PDF-fake", source=f"qq:{n}", reply=n)
    _context(q, x.lib, [item])
    with closing(x.db.connect()) as c:
        fc.attach(c, x.app, q, item)
    return q, item


def receipt(x, q):
    file_context.confirm(x.app, q, SimpleNamespace(receipts=[q.message_id + 100], state="sent", text="收到"))


def parse(x, body=TRANSCRIPT):
    doc, lease = x.lib._claim()
    assert x.lib._finish(
        doc, lease, {"chunks": [("第 1 页", body)] if body else []}, "" if body else "不能读取"
    )


@pytest.mark.parametrize("early", [False, True])
async def test_autorun_once_and_reuse_during_or_after_parse(ready, early):
    x = ready
    q, item = inbound(x)
    if early:
        parse(x)
        assert not await fc.tick(x.app)
    receipt(x, q)
    assert status(x)["state"] == "processing"
    r = await x.app.route(req("根据这个来", 302), AsyncMock(return_value={"message_id": 403}))
    assert r and "收到补充资料" in r.text
    if not early:
        assert not await fc.tick(x.app)
        parse(x)
    assert sum(await asyncio.gather(fc.tick(x.app), fc.tick(x.app))) == 1
    assert len(x.jobs) == 1
    grant = x.jobs[0]
    assert grant["primary"]["artifact"]["id"] == x.aid and grant["primary"]["artifact"]["pages"] == [2, 3, 4]
    assert grant["supplement"] == {"id": item["id"], "version": 1}
    assert "选课" in grant["question"] and "虚构课程" not in str(grant)
    receipt(x, q)
    assert not await fc.tick(x.app)
    r = await x.app.route(req("就是这份", 303), AsyncMock(return_value={"message_id": 404}))
    assert "demo-job" in r.text
    assert x.gpt.await_count == 1
    assert "选课" not in str(status(x)) and "合成" not in str(status(x))
    assert status(x)["job"] == "demo-job"


@pytest.mark.parametrize("cause", ["reset", "switch", "remove", "version", "off_topic", "off", "delete_copy"])
async def test_late_revocation(ready, cause):
    x = ready
    q, item = inbound(x)
    receipt(x, q)
    parse(x)
    if cause == "reset":
        await x.router.chat.clear(ConversationScope(800, "private", 900))
    elif cause == "switch":
        x.app.memory.configure({"documents": False})
        x.app.memory.configure({"documents": True})
    elif cause == "remove":
        x.lib.change(1, 1, "delete")
    elif cause == "version":
        x.lib.change(item["id"], item["version"], "parse")
    elif cause == "off":
        with x.db.transaction() as c:
            private_reliability.change(c, x.s, "continuation", False, 0)
            private_reliability.change(c, x.s, "continuation", True, 1)
    elif cause == "off_topic":
        file_context.begin(x.app, req("只看成绩单，不用之前的文件", 260))
    elif cause == "delete_copy":
        with x.db.transaction() as c:
            c.execute("DELETE FROM owner_artifacts WHERE id=?", (x.aid,))
    assert not await fc.tick(x.app)
    assert not x.jobs
    assert status(x)["state"] == "idle"


async def test_on_time_implicit_and_later_explicit_quote(ready):
    x = ready
    clock = x.lib.clock
    x.lib.clock = lambda: clock() + 7300
    q, item = inbound(x)
    receipt(x, q)
    parse(x)
    assert not await fc.tick(x.app)
    follow = req(f"用文件 #{item['id']} 继续", 312, reply_message_id=171)
    file_context.begin(x.app, follow)
    assert "已收到" in follow._file_notice
    assert await fc.tick(x.app)
    assert x.jobs[0]["supplement"]["id"] == item["id"]


@pytest.mark.parametrize("cause", ["mismatch", "many", "failed"])
async def test_ambiguous_extraction_never_guesses(ready, cause):
    x = ready
    q, item = inbound(x)
    receipt(x, q)
    parse(x, body="成绩单\n没有任何课程" if cause == "mismatch" else "" if cause == "failed" else TRANSCRIPT)
    if cause == "many":
        q, item = inbound(x, 202)
        receipt(x, q)
        parse(x)
    assert await fc.tick(x.app)
    assert not x.jobs
    assert status(x)["state"] == "ambiguous"
    assert not await fc.tick(x.app)
    with closing(x.db.connect()) as c:
        row = c.execute("select * from personal_packages where kind='file_clarify'").fetchone()
        assert row and fc.render(c, x.s, row)
        assert not row["brief"]
    if cause == "many":
        reply = await x.app.route(
            req(f"用文件 #{item['id']} 继续", 302), AsyncMock(return_value={"message_id": 403})
        )
        assert reply and "补充资料" in reply.text
        assert await fc.tick(x.app)
        assert x.jobs[0]["supplement"]["id"] == item["id"]
    else:
        x.lib.change(item["id"], item["version"], "delete")
    with closing(x.db.connect()) as c:
        assert fc.render(c, x.s, row) is None


@pytest.mark.parametrize(
    "question,body",
    [
        ("请生成摘要并发给群友", REQUEST),
        ("帮我分析密码 123456 的文件", REQUEST),
        ("如何选课", "不用发送成绩单。"),
        ("怎么选课", "成绩单是重要文件。"),
        ("查看报告", "请上传成绩单和合同。"),
    ],
)
async def test_no_autorun_on_unsafe_or_multiple_requests(doc, question, body):
    fc.install(doc.db)
    with doc.db.transaction() as c:
        fc._offer(
            c,
            doc.s,
            mids=[171],
            started=doc.lib.clock(),
            now=doc.lib.clock(),
            question=question,
            body=body,
            primary=dict(kind="document", id=1, version=1),
            project=0,
            facts=[],
        )
    assert status(doc)["state"] == "idle"


async def test_web_choice_and_dismissal_cannot_duplicate_a_run(ready):
    x = ready
    q, item = inbound(x)
    receipt(x, q)
    parse(x, body="只有文件名不能确认")
    assert await fc.tick(x.app)
    snapshot = status(x)
    with x.db.transaction() as c:
        with pytest.raises(fc.ProfileError):
            fc.choose(c, x.s, snapshot["token"], 1)
        fc.choose(c, x.s, snapshot["token"], item["id"])
        with pytest.raises(fc.ProfileError):
            fc.choose(c, x.s, snapshot["token"], item["id"])
    assert await fc.tick(x.app)
    with x.db.transaction() as c:
        with pytest.raises(fc.ProfileError):
            fc.dismiss(c, x.s, snapshot["token"])
    assert len(x.jobs) == 1


async def test_receipt_bound_background_report_data_table_and_delay(doc, monkeypatch):
    x = doc
    app = x.router.personal
    x.app = app
    fc.install(x.db)
    mock_submit(x, monkeypatch)
    now = x.lib.clock()
    pkg = dict(created=now, bot=x.s.bot_qq, owner=x.s.owner_qq)
    report = dict(
        body="请上传原始数据表格，再一起分析。",
        continuation=dict(primary=dict(kind="document", id=1, version=1), question="分析这些数据", project=0),
    )
    with x.db.transaction() as c:
        fc.delivered(c, pkg, 175, report)
    assert status(x)["expected"] == "数据表"
    q, item = inbound(x)
    receipt(x, q)
    doc0, lease = x.lib._claim()
    assert x.lib._finish(doc0, lease, {"chunks": [("第 1 行", "地区 | 价格"), ("第 2 行", "东区 | 1")]}, "")
    assert await fc.tick(app)
    assert x.jobs[0]["primary"]["id"] == 1 and x.jobs[0]["supplement"]["id"] == item["id"]


async def test_actual_file_ingest_and_repeated_events(ready, monkeypatch):
    x = ready
    gateway = x.router.chat.media
    monkeypatch.setattr(gateway.napcat, "call", AsyncMock(return_value={"url": "https://example.org/doc"}))
    monkeypatch.setattr(gateway, "private_file", AsyncMock(return_value=(TRANSCRIPT.encode(), "text/plain")))

    def upload():
        return req("", 254, document_files=({"name": "课堂资料.txt", "file_id": "sample-file"},))

    send = AsyncMock(return_value={"message_id": 834})
    received = await x.app.route(upload(), send)
    assert "匹配时自动继续" in received.text
    assert not await x.app.route(upload(), send)
    assert await x.lib.tick()
    assert await fc.tick(x.app)
    assert len(x.jobs) == 1 and send.await_count == 1


async def test_single_document_order_never_combines_earlier_material(ready):
    x = ready
    q, item = inbound(x)
    receipt(x, q)
    parse(x)
    single = req("只看成绩单，先核对已修学分", 311)
    file_context.begin(x.app, single)
    assert single._only_supplement["id"] == item["id"]
    assert not await fc.tick(x.app)


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ("把已修的专业选修课名、各类已修学分和想走的方向告诉我", "transcript"),
        ("请把成绩单发给我。", "transcript"),
        ("还需要你提供已修学分", "transcript"),
        ("你可以上传一份成绩单，我帮你核对。", "transcript"),
        ("请补充已修课程和目标学期。", "transcript"),
        ("请将成绩单发我，也可以直接告诉我已修学分。", "transcript"),
        ("能否再给我一份论文？", "paper"),
        ("还需要你提供简历", "resume"),
        ("麻烦上传合同。", "contract"),
        ("请上传原始数据表格，再一起分析。", "table"),
        ("请按报告要求发展相关技能。", ""),
        ("根据你上传的报告，可以看出市场需求下降。", ""),
        ("我已结合你上传的简历核对了案例。", ""),
        ("请核对你刚发来的成绩单。", ""),
        ("请注意你提供的报告中存在错误。", ""),
        ("我已经根据你提供的成绩单完成了核算。", ""),
        ("请上传成绩单和报告，核对后再看。", ""),
        ("成绩单我已经看完了，请补充目标学期。", ""),
        ("请把成绩单发给辅导员。", ""),
        ("请上传成绩单到学校网站。", ""),
        ("原文写着“请发给我成绩单”。", ""),
        ("请提供的合同已经收到。", ""),
    ],
)
def test_only_explicit_requests_for_a_single_type(answer, expected):
    assert fc._requested(answer) == expected


@pytest.mark.parametrize("first_matches", [True, False])
async def test_wait_for_all_candidates_before_resolving_a_unique_match(ready, first_matches):
    x = ready
    matching = None
    for n, yes in enumerate((first_matches, not first_matches), start=201):
        q, item = inbound(x, n)
        receipt(x, q)
        if yes:
            matching = item["id"]
        assert not await fc.tick(x.app)
        parse(x, body=TRANSCRIPT if yes else "无关资料")
    assert await fc.tick(x.app)
    assert len(x.jobs) == 1 and x.jobs[0]["supplement"]["id"] == matching


@pytest.mark.parametrize("text", ["根据这个来", "就是这份", ""])
async def test_autonomous_pending_document_does_not_consume_owner_chat_or_photo(ready, text):
    from packages.core import agent_mode
    from test_private_images54 import incoming, pixels, urls

    x = ready
    x.db.set_state(agent_mode.AUTONOMOUS_NS, x.lib.scope, dict(enabled=True, revision=2))
    x.gpt.reset_mock()
    x.gpt.return_value = {"content": "你想接着看哪份？"}
    message = req(text, 315) if text else incoming(x.app, 315, "", 3)
    result = await x.app.route(message, AsyncMock(return_value={"message_id": 405}))
    assert result.text == "你想接着看哪份？" and x.gpt.await_count == 1
    assert "discover_tools" in str(x.gpt.await_args.kwargs["tools"])
    if text:
        assert x.gpt.await_args.args[0][-1]["content"] == text
    else:
        assert pixels(x.gpt.await_args) == urls(3)
    assert not x.jobs and not getattr(message, "_file_wait", None)
