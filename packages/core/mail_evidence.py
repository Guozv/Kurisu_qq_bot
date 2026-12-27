"""Select deadline evidence locally before a model receives any mail excerpt."""

from __future__ import annotations

import re

UPDATE = re.compile(
    r"改期|延[期迟后至到]|调整[至为]|变更|提前至|更正|改[为到]|推迟|延长|更新.{0,12}(?:截止|时间)|\b(?:reschedul\w+|postpon\w+|extended|updated?|correction|new deadline)\b",
    re.I,
)
ACTION = re.compile(
    r"提交|交付|请务必|尽快|报名|缴费|支付|答辩|审核|签[到署]|填报|申请|参加|会议|\b(?:submit|register|complete|action required)\b",
    re.I,
)
DATE = re.compile(
    r"截止|到期|之前|前完成|[本下]周[一二三四五六日天]|[今明后]天|[周拜][一二三四五六日天]|(?:\d{1,2}月\d{1,2}[日号]|\d{1,4}[-/]\d{1,2}[-/]\d{1,4}|\d{1,2}[:：时点]\d{0,2})|\b(?:ddl|due|deadline|tomorrow|before|monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
    re.I,
)


def excerpts(text):
    """Scan every position; put actionable changes first and keep surrounding context."""
    if len(text) <= 4200:
        return [text]
    header = text[:350]
    hints = {}
    for rank, pattern in enumerate((UPDATE, DATE, ACTION)):
        for m in pattern.finditer(text):
            hints.setdefault(m.start() // 640, (rank, m.start()))
    sections = []
    ranges = []
    size = len(header)
    for _, center in sorted(hints.values(), key=lambda p: (p[0], -p[1])):
        if center < len(header) - 96 or any(a + 120 <= center <= b - 120 for a, b in ranges):
            continue
        a = max(0, center - 420)
        b = min(len(text), center + 460)
        if size + b - a > 3900:
            sections.append(ranges)
            if len(sections) >= 4:
                break
            ranges = []
            size = len(header)
        ranges.append((a, b))
        size += b - a
    if len(sections) < 4 and ranges:
        sections.append(ranges)
    if not sections:
        return [text[:2500] + "\n…\n" + text[-1500:]]
    return [header + "\n…\n" + "\n…\n".join(text[a:b] for a, b in sorted(segment)) for segment in sections]


def evidence(item, row):
    """Do not accept model-created quotes; retain only offsets into the authoritative body."""
    body = row["body"]
    quote = item.get("evidence")
    if isinstance(quote, str) and 6 <= len(quote.strip()) <= 300:
        quote = quote.strip()
        offset = body.find(quote)
        if offset >= 0:
            return offset, offset + len(quote)
    title = item.get("title")
    offset = body.find(title) if isinstance(title, str) and title else -1
    if offset >= 0:
        return max(0, offset - 50), min(len(body), offset + 100)
    hints = list(DATE.finditer(body))
    if len(hints) == 1:
        center = hints[0].start()
        return max(0, center - 60), min(len(body), center + 80)
    return 0, 0


def changed(row, quote):
    text = quote or (row["body"] if len(row["body"]) < 300 else "")
    return bool(UPDATE.search(text) or UPDATE.search(row["subject"]))


def context_match(row, prior, thread, project):
    """Cross-thread announcements with a shared sender are ambiguous by default."""
    previous = prior["project"] or ""
    if (project or previous) and previous.casefold() != project.casefold():
        return False
    if thread and prior["thread"] == thread:
        return not row["gemini"] or bool(project)
    if row["gemini"] or prior["gemini"]:
        return bool(project and row["subject"] == prior["subject"])
    return bool(
        row["subject"]
        and row["subject"] == prior["subject"]
        and (project or (row["body"] and row["body"] == prior["body"]))
    )
