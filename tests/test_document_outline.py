"""Synthetic school programmes, printed TOCs, broken page maps and real bookmarks."""

from io import BytesIO

from pypdf import PdfWriter

from packages.core.document_outline import build_outline, match_sections, pdf_bookmarks


def programs(offset=4):
    headings = [
        (1, "数学与统计学院"),
        (3, "数学与应用数学"),
        (15, "数学与应用数学（强基实验班）"),
        (28, "数学与应用数学（创新实验班）"),
        (40, "信息与计算科学"),
        (53, "统计学"),
        (65, "物理学院"),
        (68, "物理学"),
        (119, "物理学（强基实验班）"),
        (137, "化学与化工学院"),
        (139, "应用化学"),
        (152, "化学"),
        (164, "化学（创新实验班）"),
        (177, "化学（强基实验班）"),
    ]
    toc = "· I ·\n目 录\n" + "\n".join(title + "·" * 40 + str(i) for i, title in headings)
    parts = [("第 3 页", toc[i : i + 213]) for i in range(0, len(toc), 213)]
    for i, title in headings:
        if not title.endswith("学院"):
            title = title.replace("（", "专业（") if "（" in title else title + "专业"
            title += "本科人才培养方案"
        parts.append(
            (f"第 {i + offset} 页", f"某大学2024级本科专业人才培养方案\n· {i} ·\n{title}\n一、培养目标")
        )
    parts.append((f"第 {offset + 27} 页（OCR）", "毕业能力要求课程名称"))
    return parts


def test_ocr_toc_page_offset_and_same_specialty():
    for offset in [4, 8, 20]:
        outline = build_outline(programs(offset), page_count=offset + 200)
        assert outline["toc_pages"] == [3]
        assert outline["pages"][offset + 26]["ocr"]
        assert len(outline["sections"]) == 14
        [match] = match_sections(outline, "我是数院应数强基班的学生，把这个文件跟我相关的部分留下来")
        assert match == dict(
            title="数学与应用数学(强基实验班)",
            parent="数学与统计学院",
            level=2,
            start=offset + 15,
            end=offset + 27,
            printed=15,
            verified=True,
            source="toc",
        )
        [normal] = match_sections(outline, "仅保留应数普通班的资料")
        assert normal["start"] == offset + 3 and normal["end"] == offset + 14
        [physics] = match_sections(outline, "物院强基班")
        assert physics["start"] == offset + 119 and physics["end"] == offset + 136
        assert len(match_sections(outline, "请保留强基班的章节")) == 3
        assert len(match_sections(outline, "请保留数学与应用数学专业")) == 3
        assert not match_sections(outline, "请保留计算机网络课程")
        assert not match_sections(outline, "物院应数强基班")


def test_bad_next_anchor_or_changed_page_never_auto_exports():
    for lost in [19, 32]:
        outline = build_outline([part for part in programs() if part[0] != f"第 {lost} 页"])
        [m] = match_sections(outline, "数院应数强基")
        assert not m["verified"]
    bad = [(label, b.replace("· 15 ·", "· 35 ·")) for label, b in programs()]
    assert not match_sections(build_outline(bad), "数院应数强基")[0]["verified"]


def test_unpaginated_headings_and_chapters():
    outline = build_outline(
        [
            ("第 1 页", "第一章 数据处理\n例题"),
            ("第 2 页", "第一节 算法设计"),
            ("第 6 页", "第二章 应用场景"),
        ],
        page_count=11,
    )
    [chapter] = match_sections(outline, "提取数据处理章节")
    assert chapter["start"] == 1 and chapter["end"] == 5 and chapter["verified"]
    assert outline["sections"][1]["parent"] == "第一章 数据处理"
    assert outline["sections"][2]["end"] == 11


async def test_bookmarks_have_physical_page_ordinal_and_parent():
    writer = PdfWriter()
    for _ in range(6):
        writer.add_blank_page(width=100, height=150)
    parent = writer.add_outline_item(title="总论", page_number=0)
    writer.add_outline_item(title="算法", page_number=1, parent=parent)
    writer.add_outline_item(title="结论", page_number=3)
    out = BytesIO()
    writer.write(out)
    kw = await pdf_bookmarks(out.getvalue())
    assert kw["page_count"] == 6
    o = build_outline([("第 1 页", "总论"), ("第 2 页", "算法"), ("第 4 页", "结论")], **kw)
    [item] = match_sections(o, "算法")
    assert item["source"] == "bookmark" and item["parent"] == "总论" and item["verified"]
    assert item["start"] == 2 and item["end"] == 3
    assert o["sections"][-1]["end"] == 6


def test_no_spurious_contents_from_dotted_lists_and_tables():
    outline = build_outline(
        programs()
        + [
            ("第 155 页", "写作成绩······15\n附加成绩·····12"),
            ("第 156 页", "笔试成绩······30\n论文成绩·····40\n答辩成绩······50"),
            ("第 180 页", "序号课程名称学时\n1 科研训练 20"),
        ],
        page_count=200,
    )
    assert outline["toc_pages"] == [3]
    assert outline["pages"][179]["table"]
    assert not outline["pages"][154]["table"]
    assert outline["pages"][30]["image"] and outline["pages"][30]["ocr"]


def test_continuation_page_requires_body_evidence():
    parts = [
        ("第 1 页", "目录\n引言……1\n历史背景……2"),
        ("第 2 页", "第一章 实验条件……3\n第二章 数据分析……4\n结论……5"),
        ("第 3 页", "·1· 引言"),
        ("第 4 页", "·2· 历史背景"),
        ("第 5 页", "·3· 第一章实验条件"),
        ("第 6 页", "·4· 第二章数据分析"),
        ("第 7 页", "·5· 结论"),
    ]
    assert build_outline(parts)["toc_pages"] == [1, 2]


async def test_image_hint_does_not_require_decoding_images():
    from PIL import Image

    out = BytesIO()
    Image.new("RGB", (45, 34), "red").save(out, format="PDF")
    kw = await pdf_bookmarks(out.getvalue())
    outline = build_outline([], **kw)
    assert outline["pages"][0]["image"] and not outline["pages"][0]["ocr"]


def test_running_text_reference_to_course_catalog_never_marks_a_table_as_toc():
    parts = programs()
    parts.extend(
        [
            (
                "第 195 页",
                "课程要求" + "应当参照适用规定" * 7 + "见《专业选择目录》\n专业课 10\n实践课 20\n合计 30",
            ),
            ("第 196 页", "总部课程\n见《课外活动选择目录》\n实习 2\n准备 5"),
        ]
    )
    assert build_outline(parts)["toc_pages"] == [3]
