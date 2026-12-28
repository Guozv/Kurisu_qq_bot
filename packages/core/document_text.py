"""Bounded extraction and location-aware chunks for private and public sources."""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import sys
from pathlib import Path

MAX_SIZE = 20 * 1024 * 1024
MAX_CHARS = 600_000
MAX_PDF_PAGES = 500
OFFICE = {"docx", "xlsx", "pptx"}
PICTURES = {"png", "jpg", "jpeg", "webp"}
CODE = set(
    "py c cc cpp h hpp cu java ts js jsx tsx go rs sh sql css html yaml yml json xml toml lua rb php kt swift m".split()
)
SUPPORTED = OFFICE | PICTURES | CODE | {"pdf", "md", "txt", "csv", "tsv", "markdown", "log"}
HEADING = re.compile(
    r"^(?:#{1,6} +|第[\d一二三四五六七八九十]+[章节]|(?:async +)?(?:def|fn|func|function|class) +)"
)
PAGE = re.compile(r"^第 *\d+ *页(?:（OCR）)?$")


def chunks(parts, size=480):
    """Each source location is preserved, including long pages and code spans."""
    for label, text in parts:
        name = label
        buf = ""
        for line in text.splitlines() or [text]:
            item = line.strip()
            if not item:
                continue
            heading = HEADING.match(item) or PAGE.fullmatch(item)
            if buf and (heading or len(buf) + len(item) >= size):
                yield name, buf
                buf = ""
            if heading:
                name = (label + " " + item[:80]).strip()
            while len(item) > size:
                yield name, item[:size]
                item = item[size - 48 :]
            buf = (buf + "\n" + item).strip()
        if buf:
            yield name, buf


def relevant(text, query, *, limit=6500):
    """Select passages across the entire input and return them in reading order."""
    from packages.core.semantic_memory import terms

    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    words = terms(query[:1000])
    parts = list(chunks([("", text[:MAX_CHARS])]))

    def score(i):
        label, body = parts[i]
        return len(terms(body) & words) + len(terms(label) & words) * 2

    selected = {}
    used = 0
    for i in sorted(range(len(parts)), key=score, reverse=True):
        label, body = parts[i]
        passage = (label + "\n" if label and not body.startswith(label) else "") + body
        if used + len(passage) > limit and selected:
            continue
        selected[i] = passage[:limit]
        used += len(passage) + 3
        if used >= limit - 60:
            break
    return "\n…\n".join(selected[i] for i in sorted(selected))[:limit]


class ExtractionError(ValueError):
    pass


def _ocr(data):
    import subprocess
    import io
    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        if image.width * image.height > 20_000_000:
            raise ExtractionError("图片像素过多。")
        image.thumbnail((2500, 2500))
        png = io.BytesIO()
        image.convert("RGB").save(png, format="PNG")
    try:
        result = subprocess.run(
            ["tesseract", "stdin", "stdout", "-l", "chi_sim+eng"],
            input=png.getvalue(),
            capture_output=True,
            timeout=15,
            check=True,
        )
        return result.stdout.decode("utf8", "replace").strip()
    except FileNotFoundError:
        raise ExtractionError("缺少本地 OCR 组件。") from None


def _pdf(data):
    import io
    from pypdf import PdfReader
    import subprocess

    if not data.startswith(b"%PDF-"):
        raise ExtractionError("PDF 文件无效。")
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise ExtractionError("PDF 已加密。")
    if len(reader.pages) > MAX_PDF_PAGES:
        raise ExtractionError(f"PDF 超过 {MAX_PDF_PAGES} 页，请拆分后上传。")
    for i, page in enumerate(reader.pages, 1):
        text = (page.extract_text() or "").strip()
        tag = f"第 {i} 页"
        if not text:
            try:
                raster = subprocess.run(
                    ["pdftoppm", "-singlefile", "-scale-to", "1800", "-f", str(i), "-l", str(i), "-png", "-"],
                    input=data,
                    capture_output=True,
                    timeout=10,
                    check=True,
                )
                text = _ocr(raster.stdout)
            except FileNotFoundError:
                raise ExtractionError("扫描件需要本地 PDF 渲染组件。") from None
            tag += "（OCR）"
        yield tag, text


def _office(ext, data):
    import io
    from zipfile import ZipFile
    from xml.etree import ElementTree as ET

    with ZipFile(io.BytesIO(data)) as z:
        entries = z.infolist()
        if (
            len(entries) > 2000
            or sum(f.file_size for f in entries) > 64 * 1024**2
            or any(
                f.file_size > 16 * 1024**2 or f.flag_bits & 1 or f.filename.lower().endswith("vbaproject.bin")
                for f in entries
            )
        ):
            raise ExtractionError("压缩文档过大、含宏或已经加密。")

        def xml(name):
            # Read only known ZIP members. Never expand filesystem paths or relationships.
            body = z.read(name).decode("utf-8-sig")
            if "<!" in body and re.search(r"<!\s*(?:DOCTYPE|ENTITY)", body, re.I):
                raise ExtractionError("文档含不支持的 XML 声明。")
            return ET.fromstring(body)

        def join(node):
            return "".join(t.text or "" for t in node.iterfind(".//{*}t")).strip()

        if ext == "docx":
            section = ""
            for i, p in enumerate(xml("word/document.xml").iterfind(".//{*}p"), 1):
                t = join(p)
                style = p.find("./{*}pPr/{*}pStyle")
                if style is not None and re.search("Heading|标题", " ".join(style.attrib.values()), re.I):
                    section = t[:64] + " "
                yield f"{section}第 {i} 段", t
        elif ext == "pptx":
            names = [n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)]
            for n in sorted(names, key=lambda s: int(re.search(r"\d+", s)[0])):
                yield (
                    "第 " + re.search(r"\d+", n)[0] + " 张幻灯片",
                    "\n".join(join(p) for p in xml(n).iterfind(".//{*}p")),
                )
        else:
            strings = (
                [join(n) for n in xml("xl/sharedStrings.xml").iterfind(".//{*}si")]
                if "xl/sharedStrings.xml" in z.namelist()
                else []
            )
            rels = {e.get("Id"): e.get("Target", "") for e in xml("xl/_rels/workbook.xml.rels")}
            for sheet in xml("xl/workbook.xml").iterfind(".//{*}sheet"):
                key = next((v for k, v in sheet.attrib.items() if k.endswith("}id")), "")
                target = rels.get(key, "").removeprefix("/xl/")
                if not re.fullmatch(r"worksheets/sheet\d+\.xml", target):
                    continue
                header = []
                for index, row in enumerate(xml("xl/" + target).iterfind(".//{*}row"), 1):
                    values = []
                    for col in row.iterfind("{*}c"):
                        letter = re.sub(r"\d", "", col.get("r", ""))
                        text = col.findtext("{*}v") or join(col)
                        if col.get("t") == "s" and text:
                            text = strings[int(text)]
                        if text:
                            values.append(f"{letter}={text}")
                    if not header:
                        header = values
                    if values:
                        yield f"{sheet.get('name', '工作表')} 第 {row.get('r', index)} 行", " | ".join(values)


def extract(ext, data):
    import csv
    import io

    if ext == "pdf":
        records = _pdf(data)
    elif ext in OFFICE:
        records = _office(ext, data)
    elif ext in PICTURES:
        records = [("图片 OCR", _ocr(data))]
    else:
        if ext not in SUPPORTED or b"\x00" in data:
            raise ExtractionError("无法识别的文件类型。")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("gb18030")
        if ext in ("csv", "tsv"):
            records = (
                (f"第 {i} 行", " | ".join(row))
                for i, row in enumerate(
                    csv.reader(io.StringIO(text), delimiter="," if ext == "csv" else "\t"), 1
                )
            )
        elif ext in CODE:
            records = (
                (f"第 {i + 1} 行起", "\n".join(lines[i : i + 25]))
                for lines in [text.splitlines()]
                for i in range(0, len(lines), 25)
            )
        else:
            records = [("正文", text)]
    result = []
    used = 0
    clipped = False
    for label, content in records:
        if not content.strip():
            continue
        for name, body in chunks([(label, content)]):
            if len(result) >= 3000 or used + len(body) > MAX_CHARS:
                clipped = True
                break
            used += len(body)
            result.append((name[:150], body))
        if clipped:
            break
    if not result:
        raise ExtractionError("未能提取文字，请检查格式、图片清晰度或 OCR 组件。")
    return {"chunks": result, "truncated": clipped}


async def parse(ext, data):
    """Run outside the main event loop, without environment secrets or cwd access."""
    if ext not in SUPPORTED or not 0 < len(data) <= MAX_SIZE:
        raise ExtractionError("不支持此格式，或文件为空、超过 20 MiB。")
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        "-s",
        str(Path(__file__).resolve()),
        ext,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={
            k: os.environ[k]
            for k in ("PATH", "PYTHONPATH", "PYTHONUTF8", "TESSDATA_PREFIX", "LD_LIBRARY_PATH")
            if k in os.environ
        }
        | {"OMP_THREAD_LIMIT": "1"},
        cwd="/",
        start_new_session=True,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(data), 90)
    except TimeoutError:
        raise ExtractionError("解析超时，请拆分文档。") from None
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
    if proc.returncode or not out:
        raise ExtractionError("文件解析失败或超过处理上限。")
    result = json.loads(out)
    if result.get("error"):
        raise ExtractionError(result["error"])
    return result


if __name__ == "__main__":
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (60, 65))
    resource.setrlimit(resource.RLIMIT_AS, (768 * 1024**2, 768 * 1024**2))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    try:
        print(json.dumps(extract(sys.argv[1], sys.stdin.buffer.read(MAX_SIZE))))
    except ExtractionError as err:
        print(json.dumps({"error": str(err)}))
    except Exception:
        print(json.dumps({"error": "文件损坏、格式不符或资源不足。"}))
