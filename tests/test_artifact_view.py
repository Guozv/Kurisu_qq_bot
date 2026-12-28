"""Synthetic owner result projections, without external requests or delivery."""

from contextlib import closing
import hashlib
from io import BytesIO
from types import SimpleNamespace
import json

import numpy as np
from PIL import Image
from pypdf import PdfReader
import pytest

from apps.qqbot.document_chat import answer
from packages.core import agent_mode, artifact_view, owner_tools
from packages.core.pdf_export import export_pdf
from packages.core.profile_memory import ProfileError, packed
from test_admin_management import env as env
from test_document_agent import doc as doc
from test_private_documents import archive, req


@pytest.fixture
async def copy_id(doc):
    result = await answer(doc.router, req("只保留第2至4页", reply_message_id=99))
    assert "校验 3 页" in result
    with closing(doc.db.connect()) as c:
        return c.execute("SELECT id FROM owner_artifacts").fetchone()[0]


def _sandbox(doc, name, data, sources=()):
    now = doc.lib.clock()
    with doc.db.transaction() as c:
        c.execute(
            "INSERT INTO owner_artifacts VALUES(?,?,?,?,?,?,?)",
            ("a" * 24, doc.lib.scope, name, now, now + 86400, packed(sources), data),
        )
    return "a" * 24


async def test_copy_only_remaps_text_outline_search_and_render_input(doc, copy_id, monkeypatch):
    def reject(*_):
        raise AssertionError("never access the original through the library")

    monkeypatch.setattr(doc.lib, "raw", reject)
    monkeypatch.setattr(doc.lib, "search", reject)
    view, item = await artifact_view.open_artifact(doc.lib, copy_id, 0)
    assert item["artifact"] == copy_id and item["sources"] == [{"id": 1, "version": 1}]
    context = dict(artifact=view.artifact_context, documents=item["sources"], scope=doc.lib.scope)
    with closing(doc.db.connect()) as c:
        assert artifact_view.valid(c, doc.s, json.loads(packed(context)))
        assert not artifact_view.valid(c, doc.s, dict(context, documents=[]))
    assert item["name"] not in packed(context) and "Page2" not in packed(context)
    expected = [(f"第 {i} 页（原件第 {i + 1} 页）", f"Page{i + 1}") for i in range(1, 4)]
    assert view.parts(item) == expected
    outline = await view.outline(item)
    assert outline["page_count"] == 3 and [p["original"] for p in outline["pages"]] == [2, 3, 4]
    assert "物理学院" not in str(outline)
    name, raw = view.raw(1, 1)
    assert name == item["name"] and [p.extract_text() for p in PdfReader(BytesIO(raw)).pages] == [
        b for _, b in expected
    ]
    assert not await view.search("Page1", 0, [item])
    hit = (await view.search("Page4", 0, [item]))[0]
    assert (hit["location"], hit["body"]) == expected[-1]
    with pytest.raises(ProfileError):
        view.raw(1, 2)
    with pytest.raises(ProfileError):
        await view.search("Page5", 1, [item])
    with pytest.raises(ProfileError):
        view.parts(dict(item, artifact="other"))
    with pytest.raises(ProfileError):
        await artifact_view.open_artifact(doc.lib, copy_id, 2)


@pytest.mark.parametrize(
    "event",
    [
        "source_expired",
        "file_expired",
        "version",
        "documents",
        "route",
        "scope",
        "switch",
        "chat",
        "mode",
        "delete",
    ],
)
async def test_revalidate_copy_on_every_use(doc, copy_id, event):
    view, item = await artifact_view.open_artifact(doc.lib, copy_id, 0)
    if event == "source_expired":
        with doc.db.transaction() as c:
            c.execute("UPDATE private_documents SET expires=1")
    elif event == "file_expired":
        with doc.db.transaction() as c:
            c.execute("UPDATE owner_artifacts SET expires=1")
    elif event == "version":
        doc.lib.change(1, 1, "save")
    elif event == "documents":
        doc.lib.memory.configure({"documents": False})
    elif event == "route":
        doc.db.set_state("personal_delivery", "active", {"owner": 12, "bot": 800})
    elif event == "scope":
        with doc.db.transaction() as c:
            c.execute("UPDATE owner_artifacts SET scope='other'")
    elif event == "switch":
        doc.db.set_state("private_agent_policy", doc.lib.scope, {"active": 4})
    elif event == "chat":
        doc.db.set_state("features", "chat", False)
    elif event == "mode":
        doc.db.set_state(agent_mode.NS, doc.lib.scope, dict(enabled=False, revision=1))
    else:
        doc.lib.change(1, 1, "delete")
    with closing(doc.db.connect()) as c:
        assert not artifact_view.valid(c, doc.s, view.artifact_context)
    with pytest.raises(ProfileError):
        view.parts(item)
    with pytest.raises(ProfileError):
        view.raw(1, 1)
    with pytest.raises(ProfileError):
        await view.search("Page4", 0)
    with pytest.raises(ProfileError):
        await view.outline(item)
    with pytest.raises(ProfileError):
        await artifact_view.open_artifact(doc.lib, copy_id, 0)


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE owner_pdf_exports SET pages='[1,2]'",
        "UPDATE owner_pdf_exports SET pages='[2,3,3]'",
        "UPDATE owner_pdf_exports SET pages='[true,3,4]'",
        "UPDATE owner_pdf_exports SET policy=policy+1",
        "UPDATE owner_pdf_exports SET mode=mode+1",
        "UPDATE owner_pdf_exports SET pin=pin+1",
        "UPDATE owner_pdf_exports SET digest='invalid'",
        'UPDATE owner_artifacts SET docs=\'[{"id":1,"version":2}]\'',
    ],
)
async def test_broken_source_grant_does_not_fall_back(doc, copy_id, statement):
    with doc.db.transaction() as c:
        c.execute(statement)
    with pytest.raises(ProfileError):
        await artifact_view.open_artifact(doc.lib, copy_id, 0)


async def test_csv_with_multiple_sources_and_stale_second_grant(doc):
    doc.lib.add("extra.txt", b"SENSITIVE")
    assert await doc.lib.tick()
    docs = [{"id": i, "version": 1} for i in (1, 2)]
    data = "科目,学分\n代数,4".encode()
    aid = _sandbox(doc, "result.csv", data, docs)
    view, item = await artifact_view.open_artifact(doc.lib, aid, 0)
    assert item["sources"] == docs
    assert view.raw(1, 1) == ("result.csv", data)
    assert "SENSITIVE" not in str(view.parts(item))
    assert not await view.search("Page1", 0)
    assert (await view.search("代数", 0, [item]))[0]["location"] == "第 2 行"
    with doc.db.transaction() as c:
        c.execute("UPDATE private_documents SET expires=1 WHERE id=2")
        assert not artifact_view.valid(c, doc.s, view.artifact_context)
    with pytest.raises(ProfileError):
        view.parts(item)


async def test_xlsx_orphan_and_disable_tool(doc):
    data = archive(
        {
            "xl/workbook.xml": '<workbook xmlns:r="rel"><sheets><sheet name="成绩" r:id="R1"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels": '<rels><r Id="R1" Target="worksheets/sheet1.xml"/></rels>',
            "xl/worksheets/sheet1.xml": '<sheet><row r="3"><c r="D3"><f>IGNORE()</f><v>98</v></c></row></sheet>',
        }
    )
    aid = _sandbox(doc, "sheet.xlsx", data)
    view, item = await artifact_view.open_artifact(doc.lib, aid, 0)
    assert item["sources"] == [] and item["id"] == 0
    parts = str(view.parts(item))
    assert "成绩 第 3 行" in parts and "98" in parts and "IGNORE()" not in parts
    doc.db.set_state(owner_tools.POLICY, doc.lib.scope, dict(python=False))
    with pytest.raises(ProfileError):
        view.raw(0, 1)


@pytest.mark.parametrize("kind", ["PNG", "JPEG"])
async def test_unlettered_figure_available_for_vision(doc, kind):
    stream = BytesIO()
    Image.new("RGB", (10, 10), "blue").save(stream, kind)
    name = "chart." + kind.lower()
    aid = _sandbox(doc, name, stream.getvalue())
    view, item = await artifact_view.open_artifact(doc.lib, aid, 0)
    assert item["status"] == "ready" and item["name"] == name
    assert view.parts(item) == [] and not (await view.outline(item))["complete"]
    assert view.raw(0, 1) == (name, stream.getvalue())


async def test_noncontiguous_pages_only_use_identical_in_scope_vectors_and_revalidate(
    doc, copy_id, monkeypatch
):
    _, source = doc.lib.raw(1, 1)
    data = await export_pdf(source, [2, 7])
    vector = np.zeros(artifact_view.DIM, dtype="<f4")
    vector[0] = 1
    with doc.db.transaction() as c:
        c.execute("UPDATE owner_artifacts SET body=?", (data,))
        c.execute("UPDATE owner_pdf_exports SET pages='[2,7]',digest=?", (hashlib.sha256(data).hexdigest(),))
        c.execute("UPDATE private_passages SET model=?,vector=?", (artifact_view.MODEL, vector.tobytes()))
        c.execute("UPDATE private_passages SET body='PARENT_ONLY' WHERE location='第 2 页'")

    async def encode(query, timeout):
        if query == ["concurrent"]:
            doc.lib.memory.configure({"documents": False})
        return [vector]

    monkeypatch.setattr(doc.lib.memory, "semantic", SimpleNamespace(ready=True, _encode=encode))
    view, item = await artifact_view.open_artifact(doc.lib, copy_id, 0)
    assert view.parts(item) == [("第 1 页（原件第 2 页）", "Page2"), ("第 2 页（原件第 7 页）", "Page7")]
    hits = await view.search("keyword", 0)
    assert [r["body"] for r in hits] == ["Page7"]
    with pytest.raises(ProfileError):
        await view.search("concurrent", 0)


async def test_same_size_replacement_invalidates_saved_calculation(doc):
    aid = _sandbox(doc, "sheet.csv", b"key,value\nx,8")
    view, _ = await artifact_view.open_artifact(doc.lib, aid, 0)
    with doc.db.transaction() as c:
        c.execute("UPDATE owner_artifacts SET body=? WHERE id=?", (b"key,value\nx,9", aid))
        assert not artifact_view.valid(c, doc.s, view.artifact_context)
    with pytest.raises(ProfileError):
        view.raw(0, 1)
