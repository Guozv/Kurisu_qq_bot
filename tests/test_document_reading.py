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
    x.gpt.return_value = {"content": "建议按阶段安排必修课 [1]。"}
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
        return dict(content="结合各章建议，先核对必修学分 [1] 与 [5]。")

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


@pytest.mark.parametrize(
    "bad",
    [
        "[1]",
        "我可以给建议。[1]",
        "选课建议：[1]\n你准备选哪个学期的课？",
        "请先告诉我目标学期、已修课程和学分，才能给建议。[1]",
        "建议先告诉我你的选课目标，再给你建议。[1]",
        "先看必修课 [1]。请先告诉我你是哪个班的。",
        "先排必修课，毕业必须修满 999 学分。[1]",
        "先排必修课，毕业总学分：999。[1]",
        "先排必修课，毕业必须修满 124 学分。[1]",  # A different, uncited section has that number.
        "先排必修课，详见副本第 999 页。[1]",
        "建议先选必修课，原件第 1 页有明确要求。[1]",
    ],
)
async def test_study_rejects_empty_deflection_and_unsupported_requirements(selection, bad):
    x = selection
    x.mem.record("create", text=IDENTITY)
    x.view.rows[0] = ("第 1 页（原件第 19 页）", "必修学分 合计 112.50")
    x.view.rows[1] = ("第 1 页（原件第 19 页）", "另一专业毕业要求是 124 学分")
    good = "先按照副本第 1 页（原件第 19 页）的必修要求排课，共 112.5 学分 [1]。你准备选哪个学期的课？"
    x.gpt.side_effect = [dict(content=bad), dict(content=good)]
    ans = await x.call()
    assert x.gpt.await_count == 2
    assert "必修要求排课" in ans and "112.5" in ans


async def test_study_allows_hypothetical_workload_separate_from_real_credit_totals(selection):
    x = selection
    x.view.rows[0] = ("第 1 页（原件第 19 页）", "毕业总学分：160.0；建议按学期安排必修。")
    x.gpt.return_value = dict(
        content="毕业要求 160 学分 [1]。建议先排当学期的必修课。例如按 18 学分试排，这只是示例。"
    )
    assert "18" in await x.call()
    x.gpt.assert_awaited_once()


async def test_study_deflection_repair_does_not_expand_request_limit(selection):
    x = selection
    x.mem.db.set_state("agent_limits", f"{x.s.bot_qq}:{x.s.owner_qq}", {"per_run": 2})

    async def ask(*a, **kw):
        await before_gpt()
        return dict(content="请先告诉我你的目标学期。[1]")

    x.gpt.side_effect = ask
    ans = await x.call()
    assert "请先告诉我" not in ans
    assert x.gpt.await_count == x.req.personal["audit"]["requests"] == 2


async def test_study_accepts_named_course_without_generic_course_word(selection):
    x = selection
    x.view.rows[0] = ("第 1 页（原件第 19 页）", "数学分析（上）")
    x.gpt.return_value = dict(content="先修《数学分析（上）》 [1]。你已经修过哪些相关课程？")
    assert "数学分析" in await x.call()
    x.gpt.assert_awaited_once()


async def test_complete_text_does_not_invite_repeated_reads(selection):
    x = selection
    x.gpt.side_effect = [
        {
            "tool_calls": [
                {
                    "id": "again",
                    "function": {"name": "read_document_pages", "arguments": '{"start":1,"end":6}'},
                }
            ]
        },
        {"content": "先核对必修课要求 [1]。"},
    ]
    assert "必修课" in await x.call()
    assert x.gpt.await_count == 2
    assert not x.req.personal["audit"]["tools"]
    for item in x.gpt.await_args_list:
        assert item.kwargs["tools"] == []
        assert "全部可用文字" in item.args[0][0]["content"]
        assert len(json.loads(item.args[0][1]["content"])["原文节选"]) == 32


async def test_layout_questions_can_still_render_a_page(selection):
    x = selection
    x.req.personal["question"] = "根据课程表格的版面分析如何选课"
    x.s.multimodal_enabled = True
    x.gpt.return_value = {"content": "先核对必修课安排 [1]。"}
    assert "必修" in await x.call()
    assert [t["function"]["name"] for t in x.gpt.await_args.kwargs["tools"]] == ["render_document_page"]


async def test_credit_table_preserves_labeled_columns_without_relaxing_contact_filter(selection):
    x = selection
    x.view.rows[1] = (
        "第 2 页",
        """课内学时学分修读要求
课程类别 课程性质 学分 学时 学分占比（％）
人文素质基础
必修 27 550 15.88
专业选修课程 选修 22.5 360 13.24
必修 18.5 160+28W 10.88
合计 170 2720+36W 100
咨询电话 138 0013 8000
必修 138 0013 8000""",
    )
    x.view.rows[2] = (
        "第 3 页",
        "课程类别 课程性质 学分 学时 学分占比(%)\n必修 35 760 18.88\n登录口令 123456",
    )
    x.gpt.return_value = {"content": "建议先核对课内合计 170 学分 [2]。"}
    result = await x.call()
    assert "170 学分" in result
    body = json.loads(x.gpt.await_args.args[0][1]["content"])
    text = "".join(body["原文节选"])
    assert "合计 170 学分" in text and "选修 22.5 学分" in text
    assert "必修 27 学分" in text and "160+28W" in text
    assert "0013" not in text and "8000" not in text and "123456" not in text and "18.88" not in text


def test_credit_table_requires_explicit_units_and_only_recognizes_credit_rows(env):
    header = "课程类别 课程性质 学分 学时 学分占比(%)\n"
    assert "占比 1%" not in da._evidence_text(header.replace("(%)", "") + "合计 180 2880 1", env.s, 480)
    for row in ("咨询电话 必修 138 0013 80.00", "必修 138 0013 80.00", "必修 139 1122 33.44"):
        result = da._evidence_text(header + row, env.s, 480)
        assert "0013" not in result and "1122" not in result
    assert "27 学分" not in da._evidence_text("必修 27 550 15.88\n" + header, env.s, 480)
    full = header + "必修 27 550 15.88\n" + "课" * 420 + "\n合计 170 2720 100"
    assert "合计 170 学分" in da._evidence_text(full, env.s, 480)


def test_semester_hours_and_weeks_are_not_contacts_or_percentage_cells(env):
    rows = "选修要求建议 10.5 140+2W\n总计 19.5 240+10W\n咨询电话 138 0013 8000"
    table = "序号 课程名称 课程代码 课程性质 学分 学时\n" + rows
    result = da._evidence_text(table, env.s, 480)
    assert "10.5 学分 | 学时 140+2W" in result
    assert "19.5 学分 | 学时 240+10W" in result
    assert "%" not in result and "0013" not in result
    assert "10.5 学分" not in da._evidence_text(rows, env.s, 480)
