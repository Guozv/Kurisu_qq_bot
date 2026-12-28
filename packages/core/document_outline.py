"""Plain-data outlines and source-grounded section selection for private documents."""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
import io
import json
import os
from pathlib import Path
import re
import sys
import unicodedata

_PAGE = re.compile(r"^第\s*(\d{1,5})\s*页")
_PRINT = re.compile(
    r"[·•]\s*([0-9]{1,5})\s*[·•]|(?:^|\n)\s*(?:[-—–]\s*(\d{1,5})\s*[-—–]|第\s*(\d{1,5})\s*页)\s*(?:\n|$)"
)
_DOTS = re.compile(r"[.·•。_…⋯]{2,}(\d{1,5})(?!\d)")
# A prose reference such as “见《选课目录》” is not a TOC heading.
_CONTENTS = re.compile(r"^(?:[·•.—–-]?[ivxlcdm0-9]{1,8}[·•.—–-]?)?(?:目录|tableofcontents|contents)", re.I)
_CHAPTER = re.compile(r"^第[一二三四五六七八九十百零〇0-9]+(章|节|篇|部分)")
_TITLE = re.compile(r"^(.{2,60}?(?:学院|专业(?:\([^()]{1,26}\))?本科人才培养方案))$")
_PLAN = re.compile(r"(?:专业)?(?:本科)?(?:人才)?培养方案$")


def _norm(text):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))


def _key(text):
    return _norm(_PLAN.sub("", text)).casefold().replace("专业(", "(").removesuffix("专业")


def _printed(text):
    for sample in (text[:90], text[-45:]):
        m = _PRINT.search(sample)
        if m:
            return int(next(x for x in m.groups() if x))
    return None


def _title_level(title, parent):
    chapter = _CHAPTER.match(title)
    if chapter:
        return 2 if chapter[1] == "节" else 1
    number = re.match(r"^(\d+(?:\.\d+)+)\D", title)
    if number:
        return 1 + number[1].count(".")
    if title.endswith("学院"):
        return 1
    return 2 if parent else 1


def _contents(text, total):
    # A page can arrive in many chunks. A dotted leader may wrap to another
    # line and several titles can appear on a single OCR line.
    compact = _norm(text)
    title_marker = _CONTENTS.search(compact[:90])
    if title_marker:
        compact = compact[title_marker.end() :]
    pos = 0
    rows = []
    for mark in _DOTS.finditer(compact):
        title = compact[pos : mark.start()].strip("·.")
        pos = mark.end()
        if title and len(title) <= 120:
            rows.append((title, int(mark[1])))
    if not rows and title_marker:
        for line in text.splitlines():
            match = re.fullmatch(r"(.{2,120}?)\s+(\d{1,5})", line.strip())
            if match and not _CONTENTS.search(_norm(match[1])):
                rows.append((_norm(match[1]), int(match[2])))
    if not title_marker:
        # A dotted leader can be used for scores, dates or exercises too.
        # Unlabelled continuation pages must have ordered page numbers.
        numbers = [n for _, n in rows]
        if len(rows) < 3 or numbers != sorted(set(numbers)) or numbers[0] < 1 or numbers[-1] > total:
            return []
    return rows


def _tabular(text):
    """Layout hints only. Confirm ambiguous pages by viewing a bounded rendering."""
    columns = re.findall(
        r"课程名称|课程代码|课程性质|学分|学时|序号|课时|总计|小计|单价|金额|数量|单位|比例|备注|编号|姓名|科目|成绩",
        text,
    )
    return bool(
        len(set(columns)) >= 3
        or sum(len(re.split(r"\s{2,}|[\t|｜]", line.strip())) >= 3 for line in text.splitlines()) >= 2
        or sum(len(re.findall(r"(?<!\d)\d+(?:\.\d+)?", line)) >= 4 for line in text.splitlines()) >= 3
    )


def _line_headings(text):
    """Only use page-leading, structural headings, never matches in arbitrary prose."""
    for line in text[:350].splitlines()[:7]:
        line = unicodedata.normalize("NFKC", line).strip()
        if not 2 <= len(line) <= 100:
            continue
        marker = re.match(r"^(#{1,6})\s+(.+)", line)
        if marker:
            yield marker[2], len(marker[1])
        elif _CHAPTER.match(line) or _TITLE.fullmatch(line):
            yield line, 0


def _starts(entries, pages, printed, toc):
    """Anchor printed numbers against actual titles. Never infer an unverified boundary."""
    headers = {p: _key(_norm(text)[:180]) for p, text in pages.items() if p not in toc}
    known = Counter(p - n for p, n in printed.items() if n is not None and p not in toc)
    by_title = defaultdict(list)
    keys = {_key(entry["title"]) for entry in entries}
    for page, head in headers.items():
        # A general programme title often prefixes multiple specialty titles.
        hits = [(head.find(name), name) for name in keys if len(name) >= 2 and name in head]
        if not hits:
            continue
        pos, name = min(hits, key=lambda x: (x[0], -len(x[1])))
        if pos <= 96:
            by_title[name].append(page)

    for row in entries:
        hits = by_title[_key(row["title"])]
        n = row["printed"]
        if row["source"] == "toc" and len(hits) == 1 and n is not None:
            known[hits[0] - n] += 1
    common = known.most_common(2)
    offset = common[0][0] if common and (len(common) == 1 or common[0][1] > common[1][1]) else None
    for row in entries:
        hits = by_title[_key(row["title"])]
        n = row["printed"]
        if row["source"] == "toc":
            mapped = [i for i in hits if printed[i] == n]
            expected = n + offset if offset is not None else None
            if len(mapped) == 1:
                row["start"] = mapped[0]
            elif expected in hits:
                row["start"] = expected
            elif len(hits) == 1:
                row["start"] = hits[0]
            else:
                row["start"] = expected
        start = row["start"]
        agrees = n is None or printed.get(start) in (None, n)
        row["anchor"] = start in hits and agrees
        if n is None:
            row["printed"] = printed.get(start)


def build_outline(parts: list[tuple[str, str]], *, bookmarks=(), page_count=None, image_pages=()) -> dict:
    """Use physical (one-based, inclusive) pages, retaining original printed numbers separately."""
    blocks = defaultdict(list)
    ocr = set()
    for label, text in parts:
        if not (m := _PAGE.match(label)):
            continue
        p = int(m[1])
        if p < 1:
            continue
        blocks[p].append(text)
        if "OCR" in label.upper():
            ocr.add(p)
    pages = {p: "\n".join(blocks[p]) for p in sorted(blocks)}
    printed = {p: _printed(t) for p, t in pages.items()}
    total = page_count if page_count is not None else max(pages, default=0)
    toc_pages = []
    items = []
    has_parent = False
    anchors = {i: _key(_norm(t[:350])[:180]) for i, t in pages.items()}
    for p, text in pages.items():
        matches = _contents(text, total)
        if not matches:
            continue
        if not _CONTENTS.search(_norm(text)[:90]):
            # Reject accidental matches in the body even when the numbers
            # happen to increase. Require at least two other matching titles.
            matches_here = sum(
                any(
                    i != p and (printed[i] is None or printed[i] == n) and key in header
                    for i, header in anchors.items()
                )
                for title, n in matches
                if len(key := _key(title)) >= 2
            )
            if matches_here < 2:
                continue
        toc_pages.append(p)
        for title, n in matches:
            level = _title_level(title, has_parent)
            if level == 1:
                has_parent = title.endswith("学院") or bool(_CHAPTER.match(title))
            items.append(dict(title=title, level=level, start=None, printed=n, source="toc"))

    if not items:
        for mark in bookmarks:
            if 1 <= mark["start"] <= total and mark["title"]:
                items.append(
                    dict(
                        title=mark["title"],
                        level=mark["level"],
                        start=mark["start"],
                        printed=None,
                        source="bookmark",
                    )
                )
    if not items:
        for p, t in pages.items():
            for title, level in _line_headings(t):
                level = level or _title_level(title, has_parent)
                if level == 1:
                    has_parent = title.endswith("学院") or bool(_CHAPTER.match(title))
                items.append(dict(title=title, level=level, start=p, printed=None, source="heading"))
                break

    # Resolve both ends against structural evidence. A missing neighbor must
    # never silently cause a section to absorb the next specialty.
    if len(items) > 1000:
        # More than two headings per physical page on average precludes
        # dependable whole-page extraction. Fall back to text retrieval.
        items = []
    _starts(items, pages, printed, toc_pages)
    parents = []
    for i, row in enumerate(items):
        while parents and parents[-1]["level"] >= row["level"]:
            parents.pop()
        row["parent"] = parents[-1]["title"] if parents else ""
        parents.append(row)
        neighbor = next((other for other in items[i + 1 :] if other["level"] <= row["level"]), None)
        end = total if neighbor is None else neighbor["start"] - 1 if neighbor["start"] else None
        start = row["start"]
        row["end"] = end
        row["verified"] = bool(
            row["anchor"]
            and (neighbor is None or neighbor["anchor"])
            and start
            and end
            and 1 <= start <= end <= total
            and (not i or not items[i - 1]["start"] or items[i - 1]["start"] < start)
        )
    for row in items:
        row.pop("anchor")
    images = set(image_pages)
    return dict(
        page_count=total,
        toc_pages=toc_pages,
        sections=items,
        pages=[
            dict(
                page=p,
                printed=printed.get(p),
                ocr=p in ocr,
                image=(p in images or p in ocr),
                table=_tabular(pages.get(p, "")),
            )
            for p in range(1, total + 1)
        ],
    )


def _aliases(name):
    aliases = {name}
    if name.endswith("学院"):
        aliases.add(name[0] + "院")
        pieces = re.split("[与和及]", name[:-2])
        if len(pieces) > 1 and all(pieces):
            initials = "".join(x[0] for x in pieces)
            aliases.update((initials, initials + "院", pieces[0] + "学院"))
    if "应用数学" in name:
        aliases.update(("应数", "应用数学"))
    for variant in ("实验班", "创新班", "班"):
        if name.endswith(variant):
            j = name.removesuffix(variant)
            if len(j) >= 2:
                aliases.update((j, j + "班"))
    chapter = _CHAPTER.match(name)
    if chapter:
        aliases.add(name[chapter.end() :].lstrip(":、."))
    return {a for a in aliases if len(a) >= 2}


def _longest_mentions(text, names):
    # Suppress e.g. 化学 inside 应用化学 and 物理学 inside 物理学院,
    # but retain it if the owner separately named both programmes.
    spans = sorted(
        (match.start(), -len(name), name) for name in names for match in re.finditer(re.escape(name), text)
    )
    result = set()
    end = 0
    for start, negative_length, name in spans:
        if start >= end:
            result.add(name)
            end = start - negative_length
    return result


def match_sections(outline, query: str) -> list[dict]:
    """Return all plausible matches in source order. Consumers must resolve ties."""
    text = _norm(query).casefold().replace("专业(", "(")
    variants = []
    names = set()
    for row in outline["sections"]:
        title = _key(row["title"])
        base, _, special = title.partition("(")
        major = _aliases(base)
        area = _aliases(_key(row["parent"]))
        track = _aliases(special.rstrip(")"))
        variants.append((row, major, area, track))
        names.update(major, area, track)
    mentions = _longest_mentions(text, names)
    has_area = any(area & mentions for _, _, area, _ in variants)
    has_track = any(track & mentions for _, _, _, track in variants)
    has_major = any(major & mentions and not row["title"].endswith("学院") for row, major, _, _ in variants)
    if not has_track and re.search(r"强基|创新实验班|留学生班", text):
        # A requested track missing from the outline must not silently
        # select the ordinary programme with the same name.
        return []
    if not (has_major or has_track):
        return [row for row, major, _, _ in variants if major & mentions]
    return [
        row
        for row, major, area, track in variants
        if (
            not has_area
            or area & mentions
            or (
                not has_track and major & mentions and not row["parent"] and not row["title"].endswith("学院")
            )
        )
        and (not has_track or track & mentions)
        and (not has_major or major & mentions)
        and ("普通班" not in text or not track)
        and ((major | track) & mentions)
    ]


async def pdf_bookmarks(data: bytes) -> dict:
    """Read page count and local bookmarks under the same isolation as text extraction."""
    from packages.core.document_text import MAX_SIZE

    if not isinstance(data, bytes) or not data.startswith(b"%PDF-") or len(data) > MAX_SIZE:
        raise ValueError("无法读取文档目录。")
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        "-s",
        str(Path(__file__).resolve()),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={k: os.environ[k] for k in ("PYTHONPATH", "LD_LIBRARY_PATH") if k in os.environ},
        cwd="/",
        start_new_session=True,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(data), 12)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode or len(out) > 2 * 1024 * 1024:
        raise ValueError("无法读取文档目录。")
    return json.loads(out)


def _has_image(page, depth=0):
    """Look for image XObjects, without decoding bitmap data."""
    if depth > 3 or "/Resources" not in page:
        return False
    resources = page["/Resources"]
    if "/XObject" not in resources:
        return False
    entries = resources["/XObject"]
    for i, key in enumerate(entries):
        if i >= 128:
            break
        x = entries[key]
        if x.get("/Subtype") == "/Image":
            return True
        if x.get("/Subtype") == "/Form" and _has_image(x, depth + 1):
            return True
    return False


if __name__ == "__main__":
    import resource
    from pypdf import PdfReader

    resource.setrlimit(resource.RLIMIT_CPU, (10, 11))
    resource.setrlimit(resource.RLIMIT_AS, (768 * 1024**2, 768 * 1024**2))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    doc = PdfReader(io.BytesIO(sys.stdin.buffer.read()))
    marks = []

    def visit(outline, depth=1):
        if depth > 8:
            return
        for node in outline:
            if len(marks) >= 1000:
                break
            if isinstance(node, list):
                visit(node, depth + 1)
            else:
                index = doc.get_destination_page_number(node)
                if index is not None and 0 <= index < len(doc.pages):
                    marks.append(dict(title=str(node.title)[:120], start=index + 1, level=depth))

    try:
        visit(doc.outline)
    except Exception:
        marks.clear()
    images = []
    for index, page in enumerate(doc.pages):
        try:
            if _has_image(page):
                images.append(index + 1)
        except Exception:
            continue
    print(
        json.dumps(dict(page_count=len(doc.pages), bookmarks=marks, image_pages=images), ensure_ascii=False)
    )
