"""Replayable, labelled document tasks. Independent of any personal PDFs or model service."""

import pytest

from apps.qqbot.router import Request
from packages.core.document_outline import build_outline, match_sections
from packages.core.private_memory import PrivateMemory
from packages.core.profile_memory import ProfileError
from test_admin_management import env as env

# Printed page numbers. Gold answers below use physical PDF pages.
CATALOG = [
    ("数学与统计学院", 1),
    ("数学与应用数学", 3),
    ("数学与应用数学(强基实验班)", 7),
    ("数学与应用数学(创新实验班)", 12),
    ("信息与计算科学", 18),
    ("统计学", 25),
    ("物理学院", 32),
    ("物理学", 34),
    ("应用物理学", 37),
    ("物理学(天眷班)", 43),
    ("物理学(强基实验班)", 50),
    ("化学与化工学院", 55),
    ("应用化学", 57),
    ("化学", 64),
    ("化学(创新实验班)", 66),
    ("化学(强基实验班)", 70),
    ("生命科学与技术学院", 76),
    ("生物制药", 79),
    ("生物科学(强基实验班)", 82),
    ("生物科学(留学生班)", 86),
    ("生物信息学", 98),
    ("生物技术", 105),
]
SELECTIONS = [
    ("数院应数强基班，留与我相关的部分", [(13, 17)]),
    ("数学与应用数学普通班完整方案", [(9, 12)]),
    ("给数统院创新实验班导出一份", [(18, 23)]),
    ("摘出信息与计算科学的整个章节", [(24, 30)]),
    ("统计学的培养方案在哪几页？", [(31, 37)]),
    ("只要物理学普通班", [(40, 42)]),
    ("我在物院天眷班", [(49, 55)]),
    ("请提取物理学专业（强基实验班）", [(56, 60)]),
    ("化学普通班在哪一章", [(70, 71)]),
    ("我是化院强基班的同学", [(76, 81)]),
    ("化学与化工学院的创新实验班", [(72, 75)]),
    ("生物制药专业的课程计划", [(85, 87)]),
    ("生命科学与技术学院强基", [(88, 91)]),
    ("生物科学留学生班", [(92, 103)]),
    ("生物信息学专业，保留课程表所在章节", [(104, 110)]),
    ("截取生物技术到文末", [(111, 120)]),
    ("请把应用化学的章节单独存一份", [(63, 69)]),
    ("我在应用物理学专业", [(43, 48)]),
    ("整个数院的文件", [(7, 37)]),
    ("物理学院全部专业都要", [(38, 60)]),
    ("我的专业是应数", [(9, 12), (13, 17), (18, 23)]),
    ("只说强基班，没说哪个学院", [(13, 17), (56, 60), (76, 81), (88, 91)]),
    ("创新实验班的同学", [(18, 23), (72, 75)]),
    ("生物科学专业", [(88, 91), (92, 103)]),
    ("数学与应用数学和统计学两个专业", [(9, 12), (13, 17), (18, 23), (31, 37)]),
    ("找找计算机网络课的期末试卷", []),
    ("我在物理学院读应数", []),
    ("物理学创新实验班的计划", []),
    ("数学与统计学院天眷班内容", []),
    ("生物制药强基班的部分", []),
    ("我是化院的留学生班", []),
    ("只看强基普通班", []),
    ("生产实习多长时间", []),
    ("应用物理学强基班", []),
]


def catalog():
    toc = "目录\n" + "\n".join(f"{title}·····{page}" for title, page in CATALOG)
    return build_outline(
        [("第 4 页", toc)]
        + [(f"第 {page + 6} 页", f"课程手册 · {page} · {title}\n培养目标") for title, page in CATALOG],
        page_count=120,
    )


@pytest.mark.parametrize("query,expected", SELECTIONS)
def test_particular_programmes_and_ambiguous_names(query, expected):
    hits = match_sections(catalog(), query)
    assert all(r["verified"] for r in hits)
    assert [(r["start"], r["end"]) for r in hits] == expected


MANUAL = [
    ("第一章 项目概览", 1),
    ("第一节 需求说明", 2),
    ("第二节 进度安排", 5),
    ("第二章 设备选型", 9),
    ("第一节 关键参数", 10),
    ("第二节 设备维护", 14),
    ("第三章 验收流程", 22),
    ("第一节 交付清单", 24),
    ("第二节 评价标准", 26),
    ("第四章 成本预算", 33),
    ("第五章 数据留存", 41),
]
MANUAL_CASES = [
    ("第一章 项目概览", [(3, 10)]),
    ("只看需求说明", [(4, 6)]),
    ("把进度安排单独提取", [(7, 10)]),
    ("设备选型的全部小节", [(11, 23)]),
    ("只取关键参数那一节", [(12, 15)]),
    ("摘出设备维护", [(16, 23)]),
    ("验收流程重点", [(24, 34)]),
    ("这份文件里的交付清单", [(26, 27)]),
    ("评价标准和成本预算", [(28, 34), (35, 42)]),
    ("保留末尾的数据留存章节", [(43, 50)]),
    ("给我 CPU 温度折线图", []),
    ("人力资源管理", []),
    ("运维人员名单", []),
    ("论文摘要", []),
    ("提交风险报告", []),
    ("导出所有学生社团相关章节", []),
    ("审批人是谁", []),
]


@pytest.mark.parametrize("query,expected", MANUAL_CASES)
def test_mixed_level_chapter_selection(query, expected):
    toc = "目 录\n" + "\n".join(f"{title} ……… {page}" for title, page in MANUAL)
    outline = build_outline(
        [("第 1 页（OCR）", toc)]
        + [(f"第 {page + 2} 页", f"— {page} —\n{title}\n内容") for title, page in MANUAL],
        page_count=50,
    )
    hits = match_sections(outline, query)
    assert all(r["verified"] for r in hits)
    assert [(r["start"], r["end"]) for r in hits] == expected


@pytest.mark.parametrize(
    "bot,user,kind,target,reference,text",
    [
        (800, 901, "private", 901, 42, "提取我的目录"),
        (800, 900, "group", 100, 42, "制作我的个人 PDF"),
        (800, 901, "group", 100, None, "文件 #1 中的个人资料"),
        (801, 900, "private", 900, None, "导出 handbook.pdf"),
        (800, 900, "private", 901, None, "文件 #1 的最后一章"),
        (800, 901, "private", 900, None, "获取文件 #1"),
        (800, 900, "private", 900, 43, "凭空伪造的引用"),
        (800, 900, "private", 900, None, "上传 ../handbook.pdf"),
    ],
)
def test_private_document_grants_deny_other_users_and_unknown_sources(
    env, bot, user, kind, target, reference, text
):
    lib = PrivateMemory(env.s, env.db).library
    lib.add("handbook.pdf", b"synthetic", reply=42)
    req = Request(bot, user, kind, target, text, reply_message_id=reference)
    assert lib.resolve(req) == []


@pytest.mark.parametrize("action", ["deleted", "expired", "disabled", "ambiguous-name"])
def test_expired_revoked_or_ambiguous_references_are_rejected(env, action):
    now = [3600]
    m = PrivateMemory(env.s, env.db, clock=lambda: now[0])
    lib = m.library
    item = lib.add("slides.pdf", b"example", reply=1)
    req = Request(800, 900, "private", 900, "请导出 slides.pdf")
    assert lib.resolve(req)[0]["id"] == item["id"]
    if action == "expired":
        now[0] += 86400
        assert not lib.resolve(req)
    elif action == "deleted":
        lib.change(item["id"], item["version"], "delete")
        assert not lib.resolve(req)
    else:
        if action == "disabled":
            m.configure({"documents": False})
        else:
            lib.add("slides.pdf", b"other")
        with pytest.raises(ProfileError):
            lib.resolve(req)


def test_absent_track_never_defaults_to_ordinary_programme():
    outline = build_outline(
        [
            ("第 1 页", "目录\n材料科学……1\n能源技术……5"),
            ("第 2 页", "·1·材料科学"),
            ("第 6 页", "·5·能源技术"),
        ],
        page_count=9,
    )
    assert not match_sections(outline, "材料科学强基班的相关部分")


def test_independent_references_to_overlapping_names_preserve_both():
    assert [(r["start"], r["end"]) for r in match_sections(catalog(), "应用化学和化学普通班")] == [
        (63, 69),
        (70, 71),
    ]
