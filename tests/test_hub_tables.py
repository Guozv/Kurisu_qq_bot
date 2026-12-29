"""Local-only Element UI table snapshots. No HUB connection or account."""

from pathlib import Path

import pytest

from services.site_reader import hub


@pytest.fixture
async def table_page():
    pw = pytest.importorskip("playwright.async_api")
    async with pw.async_playwright() as runtime:
        if not Path(runtime.chromium.executable_path).is_file():
            pytest.skip("Chromium not installed")
        browser = await runtime.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            ctx = await browser.new_context()
            page = await ctx.new_page()
            await page.context.route(
                "**/*", lambda r: r.fulfill(status=200, content_type="text/html", body="<html></html>")
            )
            await page.goto(hub.HOME)
            yield page
        finally:
            await browser.close()


def root(content):
    return f'<div class="el-table">{content}</div>'


def part(kind, cells):
    section = "thead" if kind == "header" else "tbody"
    return (
        f'<div class="el-table__{kind}-wrapper"><table class="el-table__{kind}">'
        f"<{section}><tr>{cells}</tr></{section}></table></div>"
    )


@pytest.mark.parametrize(
    "target,key,column",
    [
        ("notice", "标题", "发布部门"),
        ("grade", "课程名称", "成绩"),
        ("credit", "课程类别", "已修学分"),
        ("timetable", "课程名称", "上课时间"),
        ("exam", "课程名称", "考试时间"),
    ],
)
async def test_split_element_table(table_page, target, key, column):
    header = part("header", f'<th>{key}</th><th>{column}</th><th>学号</th><th class="gutter"></th>')
    body = part("body", "<td>示例课程</td><td>93</td><td>U1234567</td>")
    fixed = f'<div class="el-table__fixed-right">{header}{body}</div>'
    await table_page.set_content("2026-2027学年第一学期 共 1 条" + root(header + body + fixed))
    rows = await hub.inspect_page(table_page, target, b"test", False)
    assert len(rows) == 1 and rows[0]["title"] == "示例课程"
    assert "U1234567" not in str(rows)
    if target in hub.SCHEDULE:
        assert rows[0]["complete"]
    if target in ("grade", "credit"):
        assert "93" not in rows[0]["text"].split(" · ")[0]
        assert (await hub.inspect_page(table_page, target, b"test", True)) == [f"示例课程 · {column} 93"]


async def test_split_rejects_ambiguous_or_shifted_columns(table_page):
    header = part("header", "<th>课程名称</th><th>成绩</th>")
    body = part("body", "<td>示例课程</td><td>95</td>")
    for content in [
        root(header) + root(body),
        root(header + body + body),
        root(header + body) * 2,
        root(header + part("body", "<td colspan=2>示例</td>")),
        root(header + part("body", "<td>示例</td><td hidden>95</td>")),
        root(header + part("body", "<td>U1234567</td><td>95</td>")),
        root(header + part("body", "<td>示例</td><td>95</td><td>多余</td>")),
    ]:
        await table_page.set_content(content)
        with pytest.raises(hub.Rejected, match="changed"):
            await hub.inspect_page(table_page, "grade", b"test", True)


async def test_portal_tiles_and_credit_columns(table_page):
    from services.site_reader import qr, academic

    page = table_page
    await page.set_content('<a>成绩查询</a><a class="app-name name-font type-1">成绩查询</a>')
    for target in ("credit", "grade"):
        selected = await qr.destination(page.context, page, target)
        assert selected.url == hub.HOME.rstrip("/") + academic.GRADE
        hdr = part("header", "<th>课程名称</th><th>成绩</th><th>学分</th><th>备注</th>")
        data = part("body", "<td>代数</td><td>81</td><td>3</td><td>私密备注</td>")
        await selected.set_content(root(hdr + data))
        rows = await hub.inspect_page(selected, target, b"test", True)
        assert rows == (["代数 · 学分 3"] if target == "credit" else ["代数 · 成绩 81"])
        await selected.close()
    await page.set_content('<a class="app-name type-1">课表查询</a>' * 2)
    with pytest.raises(hub.Rejected):
        await qr.destination(page.context, page, "timetable")


async def test_mhub_exam_cards_and_limited_origin(table_page):
    from services.site_reader import academic
    from types import SimpleNamespace

    page = table_page
    url = "https://mhub.hust.edu.cn/ksapController/urlUserKs"
    for v, m, good in [
        (url, "GET", True),
        (url + "?change=1", "GET", False),
        (url, "POST", False),
        ("https://mhub.hust.edu.cn/another/index", "GET", False),
    ]:
        assert hub.admitted(SimpleNamespace(url=v, method=m, resource_type="document"), False) == good
    await page.goto(url)
    await page.set_content(
        "<p>学期：</p><p>课程名称：</p><p>考试类型：</p><button>查询</button>"
        + "".join(
            f"<p>学期：秋</p><p>学号：U12345678</p><p>课程名称：</p><p>{course}</p><p>考试教室：A</p><p>考试日期：1月8日</p>"
            for course in ("英语", "几何")
        )
    )
    results = await hub.inspect_page(page, "exam", b"test", False)
    assert [r["title"] for r in results] == ["英语", "几何"] and "U123456" not in str(results)
    assert not results[0]["complete"]
    assert academic.view(page.url, "exam")
