"""Private document end-to-end probes, including failed and ambiguous sends."""

from contextlib import closing
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

from apps.qqbot.personal import PersonalAgent
from apps.qqbot.document_chat import answer
from packages.core import agent_mode, document_agent as da, personal_delivery
from packages.core.napcat import SendUncertain
from packages.core.notifications import Dispatcher
from test_admin_management import env as env, client, login
from test_private_qq_file import paged_pdf
from test_private_documents import req


@pytest.fixture
async def doc(env):
    router = env.router
    app = router.personal = router.chat.personal = PersonalAgent(router)
    lib = app.memory.library
    lib.add("手册.pdf", paged_pdf(8), reply=99)
    assert await lib.tick()
    with env.db.transaction() as c:
        outline = da.build_outline(
            [
                (
                    "第 1 页",
                    "目录\n数学与统计学院·····1\n数学与应用数学(强基实验班)····2\n数学与应用数学(创新实验班)····5\n物理学院·····6\n物理学(强基实验班)····7",
                )
            ]
            + [
                (f"第 {n + 1} 页", f"手册 ·{n}· {title}")
                for n, title in [
                    (1, "数学与统计学院"),
                    (2, "数学与应用数学(强基实验班)"),
                    (5, "数学与应用数学(创新实验班)"),
                    (6, "物理学院"),
                    (7, "物理学(强基实验班)"),
                ]
            ],
            page_count=8,
        )
        outline["complete"] = True
        c.execute(
            "INSERT OR REPLACE INTO private_outlines VALUES(1,1,?)",
            (json.dumps(outline, ensure_ascii=False),),
        )
    router.chat.gpt_llm = SimpleNamespace(configured=True, complete_message=AsyncMock())
    app.memory.aux.complete = AsyncMock(side_effect=AssertionError("no helper in critical path"))
    router.chat.backends.set_private("gpt")
    env.lib = lib
    env.gpt = router.chat.gpt_llm.complete_message
    return env


def pick(sections):
    return {
        "tool_calls": [
            dict(
                id="call1",
                type="function",
                function=dict(name="extract_pdf_pages", arguments=json.dumps({"sections": sections})),
            )
        ]
    }


def out(db):
    with closing(db.connect()) as c:
        return [
            dict(x) for x in c.execute("select * from outbox where dedupe_key like 'personal:%:artifact'")
        ]


async def test_correct_after_wrong_selection_and_send_once(doc):
    doc.gpt.side_effect = [pick("5"), pick("2")]
    text = "我是数院应数强基班的学生，把这个文件跟我相关的部分留下来"
    request = req(text, reply_message_id=99)
    response = await doc.router.handle(request)
    assert "校验 3 页" in response and "3–5" in response
    assert doc.gpt.await_count == 2
    rows = out(doc.db)
    assert len(rows) == 1 and rows[0]["target_id"] == 900 and rows[0]["message_format"] == "file"
    assert personal_delivery.allowed(doc.s, doc.db, rows[0])
    client = SimpleNamespace(send_owner_pdf=AsyncMock(return_value="hashed-file-receipt"))
    assert await personal_delivery.transmit(doc.s, doc.db, client, rows[0]) == "hashed-file-receipt"
    with doc.db.transaction() as c:
        personal_delivery.acknowledged(doc.db, c, rows[0], "verified")
    assert not personal_delivery.allowed(doc.s, doc.db, rows[0])
    assert not await personal_delivery.transmit(doc.s, doc.db, client, rows[0])
    client.send_owner_pdf.assert_awaited_once()
    assert doc.lib.raw(1, 1)[0] == "手册.pdf"
    doc.router.personal.memory.aux.complete.assert_not_awaited()


async def test_owner_profile_only_when_requested(doc):
    doc.router.personal.memory.record(
        "create", text="我是数学与统计学院数学与应用数学专业（强基实验班）的学生。"
    )
    doc.gpt.side_effect = [pick("2"), pick("5")]
    r = await answer(doc.router, req("帮我把跟我相关的部分留下来", reply_message_id=99))
    assert "3–5" in r
    r = await answer(doc.router, req("帮我只保留物院强基班的章节", 85, reply_message_id=99))
    assert "8" in r and "相关身份（仅参考）" not in doc.gpt.await_args.args[0][-1]["content"]
    assert len(out(doc.db)) == 2


@pytest.mark.parametrize(
    "text", ["请只保留强基班", "只保留建筑学院的内容", "保留跟我相关的部分", "把这个文件跟我相关的部分留下来"]
)
async def test_ambiguous_does_not_guess(doc, text):
    r = await answer(doc.router, req(text, reply_message_id=99))
    assert r and not out(doc.db)
    doc.gpt.assert_not_awaited()


@pytest.mark.parametrize("text", ["把这份文件第 2 至 4 页提取成 PDF", "只保留第2–4页", "把这个文件收进项目"])
async def test_bad_reply_never_substitutes_another_file(doc, text):
    r = await answer(doc.router, req(text, reply_message_id=8111))
    assert r and not out(doc.db) and doc.lib.list()["items"][0]["expires"] is not None


@pytest.mark.parametrize(
    "event", ["delete", "disable", "switch", "expire", "version", "target", "scope", "chat", "reset"]
)
async def test_queue_revalidates_source(doc, event):
    result = await answer(doc.router, req("只保留第2至4页", reply_message_id=99))
    assert "校验 3 页" in result
    row = out(doc.db)[0]
    if event == "delete":
        doc.lib.change(1, 1, "delete")
    if event == "disable":
        doc.lib.memory.configure({"documents": False})
    if event == "switch":
        doc.db.set_state(agent_mode.NS, doc.lib.scope, dict(enabled=False, revision=1))
    if event == "expire":
        with doc.db.transaction() as c:
            c.execute("update private_documents set expires=1")
    if event == "version":
        doc.lib.change(1, 1, "save")
    if event == "target":
        row["target_id"] = 101
    if event == "scope":
        row["target_kind"] = "group"
    if event == "chat":
        doc.db.set_state("features", "chat", False)
    if event == "reset":
        doc.db.set_state("features", "personal_agent", False)
    assert not personal_delivery.allowed(doc.s, doc.db, row)
    doc.gpt.assert_not_awaited()


async def test_refuse_false_success(doc):
    doc.gpt.return_value = dict(content="已发送给你。[1]")
    r = await answer(doc.router, req("我是应数强基班的，给我只保留本班章节", reply_message_id=99))
    assert "已发送" not in r and not out(doc.db)
    assert 1 < doc.gpt.await_count <= 12


async def test_retry_uncertain_is_not_automatic(doc):
    await answer(doc.router, req("只保留第2至4页", reply_message_id=99))
    client = SimpleNamespace(
        send_owner_pdf=AsyncMock(side_effect=SendUncertain("unknown")), ready=AsyncMock(return_value=True)
    )
    d = Dispatcher(doc.s, doc.db, client)
    await d.tick()
    await d.media_task
    await d.tick()
    assert out(doc.db)[0]["status"] == "uncertain"
    client.send_owner_pdf.assert_awaited_once()


async def test_download_requires_auth_and_rechecks(doc):
    await answer(doc.router, req("只保留第2至4页", reply_message_id=99))
    path = "/api/workspace/agent/tools/files/" + out(doc.db)[0]["body"][:24]
    async with client(doc) as c:
        assert (await c.get(path)).status_code == 401
        await login(c)
        r = await c.get(path)
        assert r.status_code == 200 and r.content.startswith(b"%PDF-")
        doc.lib.change(1, 1, "delete")
        assert (await c.get(path)).status_code == 404


async def test_sensitive_page_not_rendered(doc, monkeypatch):
    item = doc.lib.list()["items"][0]
    outline = await da.outline_for(doc.lib, item)
    reader = da.Reader(doc.lib, item, outline, [("第 2 页", "邮箱验证码为 123456")])
    render = AsyncMock()
    monkeypatch.setattr(da, "render_page", render)
    for n in (2, 3):
        with pytest.raises(ValueError):
            await reader.call("render_document_page", {"page": n})
    render.assert_not_awaited()


async def test_extract_only_verified_matched_sections(doc):
    item = doc.lib.list()["items"][0]
    outline = await da.outline_for(doc.lib, item)
    reader = da.Reader(doc.lib, item, outline, [("第 2 页", "example")] * 7)
    reader.describe()
    with pytest.raises(ValueError):
        da._choose(reader, [], "1,2")
    reader.read_pages(2, 2, 3)
    assert len(reader.references) == 3
    assert da._reply("未展示的证据 [6]", reader) is None
    assert da._reply("文件已经裁剪并发送 [1]", reader) is None
