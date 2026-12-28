import pytest

from packages.core.page_selection import explicit_pages, wants_export
from packages.core.profile_memory import ProfileError

OUTLINE = dict(page_count=40, pages=[dict(page=n, printed=(n - 4 if n > 4 else None)) for n in range(1, 41)])


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("我是数院应数强基班的学生，把这个文件跟我相关的部分留下来", []),
        ("文件 #3 的应数强基章节请单独导出", []),
        ("请导出文件 #1，第 3 页", [3]),
        ("只保留第2页和4页", [2, 4]),
        ("提取第２、３和５页", [2, 3, 5]),
        ("文件#2只保留1-3页、8页和第10页", [1, 2, 3, 8, 10]),
        ("提取第4页至第6页和第12页", [4, 5, 6, 12]),
        ("请把第4页和第8页单独提取", [4, 8]),
        ("导出第38页到最后一页", [38, 39, 40]),
        ("把PDF第19–31页留下来", list(range(19, 32))),
        ("导出印刷页码第15—27页", list(range(19, 32))),
        ("只保留第6页、第1页和4~6页", [1, 4, 5, 6]),
    ],
)
def test_confirmed_pages(text, expected):
    assert wants_export(text)
    assert explicit_pages(OUTLINE, text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "不要导出第 3 页",
        "不用导出文件 #2 了",
        "如何提取一页 PDF",
        "取消导出第3页",
        "撤销刚才的导出PDF",
        "比如说只保留最后一页",
        "能不能裁剪 PDF？",
        "文件 #1 提取第3页的文字",
        "提取第3页到5页的表格",
        "提取第2页数据生成 CSV",
        "告诉我如何把PDF导出",
        "提醒我明天导出第3页",
        "导出第3页发给小王",
        "假如只留一页会怎样",
        "先别保留这个部分",
        "文档导出第3页可以吗",
        "导出第1页到群里",
        "别再单独留一份",
    ],
)
def test_negative_and_non_pdf_requests_do_not_export(text):
    assert not wants_export(text)


@pytest.mark.parametrize(
    "text",
    [
        "只保留除了第2页以外的内容",
        "第2、3页保留，去掉第4页",
        "导出第2页之后的内容",
        "提取第2页和附录",
        "导出第9页至最后一章",
        "提取第2页到第四页",
        "仅截取前12页",
        "只留第2页和3",
        "导出负数 -3 页",
        "导出第3.5页",
        "导出第0页",
        "导出第2页到1页",
        "导出第41页",
        "提取第100003页",
        "只保留印刷第37页",
        "只留第3页到",
        "只留第3页到最后",
        "提取第3页和第六页",
        "仅提取物理页第2页和印刷页3页",
    ],
)
def test_never_partially_parse_ambiguous_requests(text):
    with pytest.raises(ProfileError):
        explicit_pages(OUTLINE, text)


def test_ambiguous_printed_page_numbers():
    outline = dict(page_count=25, pages=[dict(page=1, printed=1), dict(page=8, printed=1)])
    with pytest.raises(ProfileError):
        explicit_pages(outline, "提取印刷第1页")
