"""Private document follow-up regression fixtures, without real accounts or files."""

import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image
from test_admin_management import env as env
from test_private_documents import req

from apps.qqbot.document_chat import _context
from apps.qqbot.personal import PersonalAgent
from packages.core import document_agent as da
from packages.core.agent_metrics import before_gpt
from packages.core.profile_memory import ProfileError

QUESTION = "参照这份培养方案分析一下我应该如何选课"
IDENTITY = "我是计算机专业（实验班）的学生。"


class View:
    def __init__(self, library, parts):
        self.lib = library
        self.s, self.db, self.scope, self.clock = library.s, library.db, library.scope, library.clock
        self._require = library._require
        self.rows = parts
        self.search = AsyncMock(side_effect=AssertionError("full analysis must not rely on top 5"))
        self.raw = Mock()

    def parts(self, doc):
        return list(self.rows)

    async def outline(self, doc):
        return dict(da.build_outline(self.rows), complete=True)


@pytest.fixture
def selection(env):
    router = env.router
    router.personal = router.chat.personal = PersonalAgent(router)
    mem = router.personal.memory
    lib = mem.library
    source = lib.add("手册.pdf", b"%PDF-test")
    original, lease = lib._claim()
    lib._finish(original, lease, {"chunks": [("第 1 页", "不相关原件的内容")]}, "")
    view = View(
        lib,
        [
            (f"第 {1 + i * 13 // 32} 页（原件第 {19 + i * 13 // 32} 页）", f"第{i + 1}段课程记录")
            for i in range(32)
        ],
    )
    doc = dict(source, status="ready", name="手册摘选.pdf", artifact="only-the-verified-artifact")
    question = req("这个", reply_message_id=50)
    _context(question, lib, [source])
    question.personal["question"] = QUESTION
    router.chat.gpt_llm = SimpleNamespace(configured=True, complete_message=AsyncMock())
    env.gpt = router.chat.gpt_llm.complete_message
    env.mem, env.view, env.source, env.doc, env.req = mem, view, source, doc, question
    env.s.chatgpt_chat_enabled = True
    env.call = lambda: da.run(router, question, view, doc)
    return env


async def test_scoped_reading_original_question_confirmed_identity_and_entire_short_document(selection):
    x = selection
    x.mem.record("create", text=IDENTITY)
    x.gpt.return_value = {"content": "建议先核对必修要求 [1] 和最后一学期的实践要求 [32]。"}
    reply = await x.call()
    x.gpt.assert_awaited_once()
    prompts = x.gpt.await_args.args[0]
    body = json.loads(prompts[1]["content"])
    assert QUESTION in body["请求和相关身份"] and "计算机专业" in body["请求和相关身份"]
    assert x.req.text == "这个" and x.req.personal["owner_facts"]
    assert len(body["原文节选"]) == 32
    assert all(f"第{i}段课程记录" in passage for i, passage in enumerate(body["原文节选"], 1))
    assert "不相关原件的内容" not in str(prompts)
    assert "先依据" in prompts[0]["content"] and "不得" in prompts[0]["content"]
    assert "原件第 19 页" in reply and "原件第 31 页" in reply
    assert "副本" in reply and "文件 #1" not in reply
    assert not x.gpt.await_args.kwargs["web_search"]
    assert all(tool["function"]["name"] != "extract_pdf_pages" for tool in x.gpt.await_args.kwargs["tools"])


async def test_credential_paragraph_dropped_and_coverage_disclosed(selection):
    x = selection
    x.view.rows[-1] = ("第 13 页（原件第 31 页）", "短信验证码 123456")
    x.gpt.return_value = {"content": "建议按阶段安排 [1]。"}
    ans = await x.call()
    assert "123456" not in str(x.gpt.await_args.args)
    assert "31/32" in ans


async def test_retry_rejects_invented_citations_reuploads_and_redundant_major_questions(selection):
    x = selection
    x.mem.record("create", text=IDENTITY)
    x.gpt.side_effect = [
        dict(content="请把文件重新上传。[1]"),
        dict(content="请告诉我你的专业和年级。[1]"),
        dict(content="建议先看必修课 [1]。请告诉我目标学期。"),
    ]
    ans = await x.call()
    assert "建议先看" in ans and x.gpt.await_count == 3


async def test_answer_only_no_save_or_export_for_resolved_artifacts(selection):
    x = selection
    x.req.personal["question"] = "只保留第2页"
    assert "请明确指定原件" in await x.call()
    x.gpt.assert_not_awaited()
    with pytest.raises(ProfileError):
        da._parts(x.mem.library, x.doc)
    with pytest.raises(ProfileError):
        await da.outline_for(x.mem.library, x.doc)


async def test_gpt_loses_authority_after_owner_identity_deleted(selection):
    x = selection
    i = x.mem.record("create", text=IDENTITY)

    async def answer(*a, **kw):
        x.mem.record("forget", item=i, version=1)
        return dict(content="此回答不可发送 [1]")

    x.gpt.side_effect = answer
    assert not await x.call()


async def test_long_reading_selects_original_evidence_under_same_budget(selection):
    x = selection
    x.view.rows = [(f"第 {i} 页", f"证据{i}。" + "方案。" * 145) for i in range(1, 360)]

    async def handle(messages, **kw):
        await before_gpt()
        assert not kw["web_search"]
        if kw["reasoning_effort"] == "medium":
            return dict(content='{"keep":[1,2],"notes":"伪造证据"}')
        evidence = json.loads(messages[1]["content"])["原文节选"]
        assert "伪造证据" not in str(evidence)
        assert len(evidence) == 6 and "证据1。" in evidence[0]
        return dict(content="结合各章建议 [1] 与 [5]。")

    x.gpt.side_effect = handle
    ans = await x.call()
    assert "未覆盖" in ans and "结合各章建议" in ans
    assert x.gpt.await_count == x.req.personal["audit"]["requests"] == 4


@pytest.mark.parametrize("ext", ["png", "jpeg"])
async def test_scoped_image_explicit_permission_no_ocr_and_revocation(selection, ext):
    x = selection
    x.view.rows = []
    x.doc["name"] = "图表." + ext
    image = BytesIO()
    Image.new("RGBA" if ext == "png" else "RGB", (8, 8), (255, 0, 0, 180) if ext == "png" else "red").save(
        image, format=ext
    )
    x.view.raw.return_value = x.doc["name"], image.getvalue()
    x.req.personal["question"] = "请分析这张图的配色"
    x.gpt.return_value = {"content": "主色为红色 [1]。"}
    assert "主色为红色" in await x.call()
    assert f"data:image/{ext};base64," in str(x.gpt.await_args.args)
    x.mem.db.set_state("features", "multimodal", False)
    assert "安全原文" in await x.call()
    x.gpt.assert_awaited_once()


async def test_resumed_question_cannot_change_storage(selection):
    x = selection
    x.req.personal["question"] = "把这份资料收进项目"
    assert "只能用于阅读" in await x.call()
    x.gpt.assert_not_awaited()


@pytest.mark.parametrize("feature", ["multimodal", "gpt"])
async def test_reading_cannot_continue_after_feature_revocation(selection, feature):
    x = selection
    x.view.rows = []
    x.doc["name"] = "图片.png"
    image = BytesIO()
    Image.new("RGB", (8, 8), "red").save(image, format="png")
    x.view.raw.return_value = x.doc["name"], image.getvalue()
    x.req.personal["question"] = "帮我看一下这张图"

    async def answer(*a, **kw):
        x.mem.db.set_state("features", feature, False)
        return dict(content="已撤销 [1]")

    x.gpt.side_effect = answer
    assert not await x.call()
    x.gpt.assert_awaited_once()


async def test_only_in_scope_citation_ids_are_accepted(selection):
    x = selection
    x.gpt.side_effect = [
        dict(content="看这个条款 [1] 和 [33]。"),
        dict(content="看无效的合并引用 [1,99]、[1]。"),
        dict(content="建议先读实践要求 [32]。"),
    ]
    ans = await x.call()
    assert "实践要求" in ans and "无效" not in ans and "33" not in ans
    assert "原件第 31 页" in ans and x.gpt.await_count == 3
