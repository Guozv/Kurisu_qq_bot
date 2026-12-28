"""Create an owner-only PDF subset in an isolated, resource-limited process."""

from __future__ import annotations

import asyncio
import hashlib
import io
import os
from pathlib import Path
import sys


class PdfExportError(ValueError):
    """Only fixed, user-safe messages may be exposed to the caller."""


# Copy the page's visual representation. Do not import document-level objects,
# annotations (including file annotations), page scripts or links into other pages.
_VISUAL = frozenset(
    "/Type /Resources /Contents /MediaBox /CropBox /BleedBox /TrimBox /ArtBox /Rotate /Group /UserUnit".split()
)
_SKIP = (
    "/AA",
    "/OpenAction",
    "/Annots",
    "/AF",
    "/EmbeddedFiles",
    "/EF",
    "/JS",
    "/JavaScript",
    "/Metadata",
    "/PieceInfo",
)


def _signature(page):
    """Check page order, text and layout without rasterizing the original."""
    contents = page.get_contents()
    return (
        tuple(page.mediabox),
        tuple(page.cropbox),
        page.rotation,
        page.user_unit,
        hashlib.sha256(contents.get_data() if contents is not None else b"").digest(),
        hashlib.sha256((page.extract_text() or "").encode("utf-8", "replace")).digest(),
    )


def _subset(data, pages, limit, page_limit):
    from pypdf import PdfReader, PdfWriter

    source = PdfReader(io.BytesIO(data))
    if source.is_encrypted or len(source.pages) > page_limit or pages[-1] > len(source.pages):
        raise PdfExportError("原件已加密或选定页码超出文档范围。")
    writer = PdfWriter()
    writer.metadata = None
    expected = []
    for index in pages:
        page = source.pages[index - 1]
        expected.append(_signature(page))
        # Prefix 1 keeps the page-only allowlist from stripping nested font or
        # image resource keys. _SKIP applies at every depth.
        excluded = [v for k in page if k not in _VISUAL for v in (1, k)]
        writer.add_page(page, excluded_keys=[*_SKIP, *excluded])
    buffer = io.BytesIO()
    writer.write(buffer)
    if buffer.tell() > limit:
        raise PdfExportError("导出文件超过 20 MiB，请缩小页码范围。")
    buffer.seek(0)
    check = PdfReader(buffer, strict=True)
    if check.is_encrypted or len(check.pages) != len(pages):
        raise PdfExportError("导出文件页数校验失败。")
    for page, signature in zip(check.pages, expected, strict=True):
        if any(k in page for k in _SKIP) or _signature(page) != signature:
            raise PdfExportError("导出文件与所选页面不一致。")
    return buffer.getvalue()


async def export_pdf(data: bytes, pages: list[int]) -> bytes:
    """Export a strictly increasing, one-based page selection. Never touch the original."""
    from packages.core.document_text import MAX_PDF_PAGES, MAX_SIZE

    if not isinstance(data, bytes) or not data.startswith(b"%PDF-") or len(data) > MAX_SIZE:
        raise PdfExportError("请提供不超过 20 MiB 的 PDF。")
    if (
        not isinstance(pages, list)
        or not 0 < len(pages) <= MAX_PDF_PAGES
        or any(type(n) is not int or not 1 <= n <= MAX_PDF_PAGES for n in pages)
        or pages != sorted(set(pages))
    ):
        raise PdfExportError("请按原文顺序选择有效的 PDF 页码，不要重复。")
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        "-s",
        str(Path(__file__).resolve()),
        str(MAX_SIZE),
        str(MAX_PDF_PAGES),
        *map(str, pages),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={k: os.environ[k] for k in ("PYTHONPATH", "LD_LIBRARY_PATH") if k in os.environ},
        cwd="/",
        start_new_session=True,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(data), 90)
    except TimeoutError:
        raise PdfExportError("导出超时，请缩小页码范围。") from None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode == 2:
        raise PdfExportError(out[:320].decode("utf-8", "replace"))
    if proc.returncode or not out.startswith(b"%PDF-") or len(out) > MAX_SIZE:
        raise PdfExportError("无法核验导出的 PDF，请检查原件或缩小页码范围。")
    return out


if __name__ == "__main__":
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (60, 65))
    resource.setrlimit(resource.RLIMIT_AS, (768 * 1024**2, 768 * 1024**2))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    size, page_limit, *selection = map(int, sys.argv[1:])
    try:
        result = _subset(sys.stdin.buffer.read(size + 1), selection, size, page_limit)
    except PdfExportError as error:
        sys.stdout.buffer.write(str(error).encode("utf-8"))
        sys.exit(2)
    sys.stdout.buffer.write(result)
