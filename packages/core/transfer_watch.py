"""Owner-approved, local-only matching of public HUST transfer notices."""

from __future__ import annotations

import re
from datetime import datetime
from hashlib import sha256
from urllib.parse import urlsplit

from . import patrol_public, patrol_schedule
from .agent_metrics import ZONE
from .link_reader import LinkReadUnavailable
from .private_hybrid import clean

TEMPLATE = "hust_transfer"
UNTIL = datetime(2028, 10, 31, 23, 59, 59, tzinfo=ZONE).timestamp()
COLUMNS = {
    "https://maths.hust.edu.cn/index/tzgg.htm": "数学与统计学院",
    "https://gszs.hust.edu.cn/zsxx/ggtz.htm": "研究生招生信息网",
    "https://aia.hust.edu.cn/tzgg.htm": "人工智能与自动化学院",
    "https://cs.hust.edu.cn/sylm/tzgg.htm": "计算机科学与技术学院",
}


def params(now: float) -> dict:
    return dict(
        template=TEMPLATE,
        title="华中科技大学强基计划转段公告",
        mode="watch",
        condition=(
            "逐站首次静默建档，仅向主人私聊新增或有变化的强基转段公告，"
            "包括跨院政策、接收名额、考核和报名。核对栏目标题及同站公告正文。"
        ),
        sources=[dict(kind="web", target=url) for url in COLUMNS],
        immediate=False,
        schedule=patrol_schedule.normalize(dict(times=["09:00"], until=UNTIL), now),
    )


_EXCLUDE = re.compile("高考|入围|校测|新生|入学考试|本科招生")


def matches(title: str) -> bool:
    value = re.sub(r"\s+", "", title)
    if "强基" not in value:
        return False
    if "转段" in value:
        return True
    if _EXCLUDE.search(value):
        return False
    return bool(re.search("跨院|跨学[科院]|接收名额|接收强基|本研衔接|本研贯通", value))


async def collect(app, source, allowed):
    """Read only static same-origin notice URLs, never a search result or a supplied action link."""
    target = source["target"]
    name = COLUMNS[target]
    paths = re.compile(r"(?:^|/)info/\d+/\d+\.htm$")
    batch = patrol_public._Pages(app, allowed, "web", notice_paths=paths)
    await batch.add([target], follow=True)
    links = {
        url: label
        for url, label in batch.links.items()
        if urlsplit(url)[:2] == urlsplit(target)[:2]
        and paths.fullmatch(urlsplit(url).path)
        and not urlsplit(url).query
    }
    if target not in batch.rows or not links:
        raise LinkReadUnavailable("未能核验官网公告列表。")
    selected = {
        url: title
        for url, title in links.items()
        if matches(title) or (not _EXCLUDE.search(title) and re.search("本研转段|强基.*(?:考核|报名)", title))
    }
    if not selected:
        return []
    await batch.add(list(selected), follow=True)
    rows = []
    for url, label in selected.items():
        article = batch.rows.get(url)
        if article and article.get("truncated"):
            article = None
        if not matches(label) and not (article and matches(article["title"] + article["text"])):
            continue
        heading = sha256(label.encode()).hexdigest()
        if re.search(r"姓名|学号|同学|个人信息|公示如下|联系电话|联系方式", label):
            label = "强基转段公告（详见原文）"
        title = clean(f"{name} · {label}", app.settings, limit=180)
        if not title:
            raise LinkReadUnavailable("无法核验公告标题。")
        # Never retain or display the body. A missing detail is distinct from an empty one.
        body = ""
        if article:
            body = sha256((article["date"] + "\n" + article["text"]).encode()).hexdigest()
        rows.append(
            dict(
                key=url,
                url=url,
                title=title,
                heading=heading,
                body=body,
                text="" if body else "（正文未能核验）",
            )
        )
    return rows


def revision(row, previous):
    """Keep known body hashes through outages. A first readable body is a silent baseline."""
    old = previous or {}
    title = row["heading"]
    body = row["body"] or old.get("body", "")
    changed = title != old.get("title") or (old.get("body") and body != old["body"])
    return dict(title=title, body=body), bool(changed)
