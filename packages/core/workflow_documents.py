"""Select evidence independently per file. A model-proposed query never expands a page or identity constraint."""

from __future__ import annotations

import asyncio
from contextlib import closing
import re

from packages.core.agent_store import Stale
from packages.core.document_agent import _identity, _parts, _page, outline_for
from packages.core.document_outline import match_sections
from packages.core.page_selection import explicit_pages
from packages.core.private_hybrid import clean
from packages.core.profile_memory import ProfileError
from packages.core.semantic_memory import terms

_PAGE = re.compile(r"(?:第\s*)?\d+\s*页|第\s*\d+\s*[-至到~—]")
_MINE = re.compile("我的|我们|本人|本班|我所在|我所属|适合我|适用于我|跟我|和我|与我|本专业")


def bind_facts(lib, req, documents):
    if not _MINE.search(req.text) or not re.search(
        "学生|课程|培养|实验班|专业|学校|学院|本班|学分", req.text
    ):
        return []
    seen = {}
    for doc in documents:
        for fact in _identity(lib, req, doc):
            seen[fact["id"]] = fact["version"]
    return list(seen.items())


def _scope_pages(outline, doc_id, objective):
    # "比较文件 #1 第 9 页和文件 #2 第 18 页" binds two independent page ranges.
    targets = list(re.finditer(r"[#＃]\s*(\d{1,18})", objective))
    if not _PAGE.search(objective):
        return set()
    page_text = objective
    if len(targets) > 1:
        parts = {
            int(item[1]): objective[item.end() : (targets[i + 1].start() if i + 1 < len(targets) else None)]
            for i, item in enumerate(targets)
        }
        if all(_PAGE.search(p) for p in parts.values()):
            page_text = re.sub(
                r"(?:和|与|及|跟|对比|比较)\s*(?:文件|文档|资料|论文)?\s*$", "", parts.get(doc_id, "")
            )
            if "印刷" in objective or "正文页码" in objective:
                page_text = "印刷页码 " + page_text
    return set(explicit_pages(outline, page_text))


def select_pages(outline, doc_id, objective, identity):
    from packages.core.workflow_mail import NeedsInput

    try:
        pages = _scope_pages(outline, doc_id, objective)
    except ProfileError as exc:
        raise NeedsInput("section_many") from exc
    found = match_sections(outline, objective)
    if identity and len(found) != 1:
        found = match_sections(outline, objective + " " + identity)
    if not found:
        if outline["sections"] and (
            re.search("强基|创新实验班|留学生班", objective)
            or (identity and any(row["title"].endswith("学院") for row in outline["sections"]))
        ):
            raise NeedsInput("section_many")
        return pages
    if len(found) != 1 or not found[0]["verified"]:
        raise NeedsInput("section_many")
    row = found[0]
    matched = set(range(row["start"], row["end"] + 1))
    if pages and not pages.issubset(matched):
        raise NeedsInput("section_conflict")
    return pages or matched


def _select(parts, chosen, query, preferred, settings):
    # Score every part then read neighbours, in source order. Do not expose
    # a heading from an adjacent programme, even for an excellent vector hit.
    words = terms(query[:600])
    phrase = clean(query, settings, limit=200)
    scores = {}
    lines = {}
    for i, (label, text) in enumerate(parts):
        if chosen and _page(label) not in chosen:
            continue
        passage = clean(text, settings, limit=480)
        location = clean(label, settings, limit=110)
        if not passage or not location:
            continue
        scores[i] = (
            len(terms(passage) & words)
            + (4 if (label, text) in preferred else 0)
            + (10 if phrase and phrase in passage else 0)
        )
        lines[i] = f"{location} {passage}"
    if not scores:
        return ""
    start = next(iter(scores))
    selected = {start}
    remaining = 4600 - len(lines[start])
    order = sorted(scores, key=scores.get, reverse=True)
    for i in order:
        for index in (i, i - 1, i + 1):
            if index in lines and index not in selected and len(lines[index]) + 1 <= remaining:
                remaining -= len(lines[index]) + 1
                selected.add(index)
    return "\n".join(lines[i] for i in sorted(selected))


async def evidence(worker, ref, query=""):
    from packages.core.workflow_mail import NeedsInput

    lib = worker.app.memory.library
    with closing(lib.db.connect()) as c:
        doc = lib._get(c, ref["id"], ref["version"])
        facts = []
        for fid, version in worker.plan.facts:
            row = c.execute(
                """SELECT text FROM private_memories WHERE id=? AND version=? AND scope=? AND
                 project IN (0,?) AND status='active' AND origin='owner' AND (expires IS NULL OR expires>?)""",
                (fid, version, lib.scope, doc["project"], lib.clock()),
            ).fetchone()
            if row:
                facts.append(row[0])
    objective = worker.plan.objective
    parts = await asyncio.to_thread(_parts, lib, doc)
    from packages.core.academic_review import sensitive, overview
    if await asyncio.to_thread(sensitive,parts,doc["name"]):
        summary=await asyncio.to_thread(overview,parts)
        return [worker.evidence("成绩单本地核对",summary)]
    selected = set()
    if doc["name"].lower().endswith(".pdf"):
        outline = await outline_for(lib, doc)
        selected = select_pages(outline, doc["id"], objective, " ".join(facts))
    if not worker.allowed():
        raise Stale
    hints = await lib.search(query or objective, doc["project"], [doc])
    excerpt = await asyncio.to_thread(
        _select, parts, selected, query or objective, {(h["location"], h["body"]) for h in hints}, worker.s
    )
    if selected and not excerpt:
        raise NeedsInput("section_many")
    return [worker.evidence(f"文件 #{doc['id']}", excerpt)] if excerpt else []
