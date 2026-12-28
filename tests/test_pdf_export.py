from io import BytesIO

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DictionaryObject, NameObject, TextStringObject

from packages.core.pdf_export import export_pdf, PdfExportError
from test_private_qq_file import paged_pdf


def sample(encrypted=False):
    writer = PdfWriter(clone_from=BytesIO(paged_pdf(6)))
    writer.pages[3].rotate(90)
    writer.pages[3].cropbox.upper_right = (180, 150)
    writer.add_metadata({"/Title": "SECRETtitle"})
    writer.add_attachment("SECRETfile", b"SECRETcontent")
    writer.root_object[NameObject("/OpenAction")] = TextStringObject("SECRETscript")
    writer.add_outline_item(title="SECRETbookmark", page_number=2)
    page = writer.pages[1]
    page[NameObject("/AA")] = DictionaryObject({NameObject("/O"): TextStringObject("SECRETaction")})
    page[NameObject("/Custom")] = TextStringObject("SECRETcustom")
    if encrypted:
        writer.encrypt("test")
    out = BytesIO()
    writer.write(out)
    return out.getvalue()


async def test_subset_keeps_format_and_page_order_without_extraneous_data():
    original = sample()
    data = await export_pdf(original, [2, 4, 5])
    assert b"SECRET" not in data
    assert b"Page1" not in data and b"Page3" not in data
    doc = PdfReader(BytesIO(data), strict=True)
    assert [p.extract_text().strip() for p in doc.pages] == ["Page2", "Page4", "Page5"]
    assert doc.pages[1].rotation == 90
    assert doc.pages[1].cropbox.upper_right == (180, 150)
    assert not doc.attachments and not doc.outline
    assert len(PdfReader(BytesIO(original)).pages) == 6


@pytest.mark.parametrize("pages", [[], [0], [-1], [True], [7], [1.0], ["3"], [3, 2], [1, 1], [501]])
async def test_invalid_page_selection_is_rejected(pages):
    with pytest.raises(PdfExportError):
        await export_pdf(sample(), pages)


@pytest.mark.parametrize("data", [b"not a pdf", b"%PDF-broken", sample(True)])
async def test_bad_input_no_export(data):
    with pytest.raises(PdfExportError):
        await export_pdf(data, [1])
