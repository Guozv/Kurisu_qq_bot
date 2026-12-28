"""Whole-document recall and per-source identity safeguards with synthetic educational handbooks."""

import json
from contextlib import closing
import pytest

from packages.core.document_outline import build_outline
from packages.core.workflow_documents import _select, select_pages
from packages.core.workflow_mail import NeedsInput
from test_admin_management import env as env
from test_document_outline import programs
from test_workflow import agent as agent, scripted, select, reply, claim, start


def test_page_scope_per_file_and_confirmed_identity():
    a, b = build_outline(programs(4)), build_outline(programs(12))
    query = "比较文件 #1 的第 19 页和文件 #2 的第 27 页，本专业课程是什么"
    identity = "我是数学与应用数学专业强基班的学生"
    assert select_pages(a, 1, query, identity) == {19}
    assert select_pages(b, 2, query, identity) == {27}
    with pytest.raises(NeedsInput, match="section_conflict"):
        select_pages(a, 1, query.replace("19", "123"), identity)
    with pytest.raises(NeedsInput, match="section_many"):
        select_pages(a, 1, "比较文件 #1 和 #2 的强基班要求", "")


def test_retrieval_scans_beyond_top_five_without_crossing_boundary(agent):
    raw = [(f"第 {n} 页", f"体育学科第 {n} 条文" + ("管理事项" * 90)) for n in range(1, 50)]
    raw[21] = ("第 22 页", "选修课程总计八个学分。")
    raw[31] = ("第 32 页", "其他专业选修课程总计二十个学分。")
    snippet = _select(raw, set(range(19, 32)), "选修课程总计", set(raw[:5] + raw[31:32]), agent.settings)
    assert "八个学分" in snippet and "第 21 页" in snippet and "第 23 页" in snippet
    assert "其他专业" not in snippet and "第 18 页" not in snippet


async def add_pdf(lib, offset, name):
    row = lib.add(name, b"%PDF-1.7")
    item, lease = lib._claim()
    material = programs(offset)
    quote = f"合成讲义课程最低学分为{offset}分"
    material.extend(
        [(f"第 {offset + 20} 页", quote), (f"第 {offset + 119} 页", "物理学院的专属内容不得串入")]
    )
    lib._finish(item, lease, {"chunks": material}, "")
    with lib.db.transaction() as c:
        outline = build_outline(material)
        c.execute(
            "INSERT INTO private_outlines VALUES(?,?,?)", (row["id"], row["version"], json.dumps(outline))
        )
    return quote


async def test_multi_pdf_identity_verified_without_sending_other_sections(agent):
    lib = agent.memory.library
    first = await add_pdf(lib, 4, "alpha.pdf")
    second = await add_pdf(lib, 12, "beta.pdf")
    agent.memory.record("create", text="我是数学与应用数学专业强基班的学生", project=0)
    step = await start(agent, "比较文件 #1 和 #2 中本专业的课程学分")
    gpt = scripted(
        agent,
        [
            select("document_1", "document_2"),
            reply(claims=[claim(1, first, first), claim(2, second, second)]),
            reply(accepted=[1, 2]),
        ],
    )
    await agent.run(step)
    assert agent.store.get(step["id"])["state"] == "done"
    assert "物理学院的专属内容" not in str(gpt.await_args_list)
    assert all(t in str(gpt.await_args_list) for t in (first, second))
    with closing(agent.db.connect()) as c:
        assert json.loads(c.execute("select plan from workflow_inputs").fetchone()[0])["facts"]
