"""Short-lived owner-only file references. Store pointers, never excerpts or answers."""

from __future__ import annotations

import json
import re
import time
from contextlib import closing

from packages.core import agent_mode
from packages.core.personal_delivery import put, state
from packages.core.private_hybrid import clean, options, owner, private_scope
from packages.core.profile_memory import ProfileError

NS = "private_file_focus"
DAY = 86400
_BARE = re.compile(
    r"(?:对[，, ]*)?(?:我指的是|我说的是|就是|是|看|看下|看一下)?(?:这|那)(?:个|份|篇|张)(?:文件|文档|表格|资料|附件|图|副本|PDF)?(?:[，, ]*(?:麻烦|请|帮我)?看看)?[吧啊呢呀。!！?？ ]*",
    re.I,
)
_POINTER = re.compile(
    r"(?:根据|基于|按照?|对照|参照|结合|用|看下?|看看|读一下|研究|分析|解读|总结|解释|阅读|概括).{0,5}(?:这个|那个|[这那][份篇张]|上面|刚才|副本)|[这那][份篇]|[这那]个.{0,8}(?:选课|怎么选|讲了|说了|内容|第.{1,4}页|研究|解读|分析|总结|概括)|(?:刚才|刚发|上面|最近|上一条).{0,5}(?:文件|资料|附件|文档|表格|副本|PDF)",
    re.I,
)
_FOLLOW = re.compile(
    r"继续(?:说|看|分析|读|讲)|(?:学期|学分|选课|必修|选修|先修|专业课)|第.{1,5}页|原文|文中|表里|表中|第.{1,4}[列行]|副本|摘选版|这张图|这份表|文件里|那门课|还差多少分"
)
_READ = re.compile(
    r"研究|分析|选课|课程|学分|怎么|如何|哪些|什么|为什么|建议|解释|翻译|内容|阅读|总结|概括|比较|列出|区别|[?？]"
)
_ACTION = re.compile(
    r"发送|转发|发给|发到|提取|导出|留下来|生成|制作|创建|上传|保存|收进|归档|修改|添加|设置|删除|取消|订阅|监控|日程|日历|提醒|每天|每周|定时|执行|运行|联网|网站|邮件|邮箱|搜索|下载|沙箱|计算|统计|画图|DDL|Python|https?://|[#＃/]",
    re.I,
)


def bare(text):
    return bool(_BARE.fullmatch(text.strip()))


def pointed(text):
    return bare(text) or bool(_POINTER.search(text))


def reset(c, key, *, now=None):
    # The watermark prevents recovery of pre-reset files through QQ history.
    from packages.core import file_continuation

    file_continuation.reset(c, key)
    put(c, NS, key, {"floor": time.time() if now is None else now})


def _ticket(c, s):
    cfg = options(c, s)
    return [cfg["revision"], cfg["active"], cfg["invalid_before"], agent_mode.current(c, s)["revision"]]


def purge(c, key, now):
    from packages.core import file_continuation

    file_continuation.purge(c, key, now)
    data = state(c, NS, key, {})
    if data.get("until", now + 1) <= now:
        put(c, NS, key, {"floor": data.get("floor", 0)})


def begin(app, req):
    """Consume one turn, including off-topic turns and commands handled elsewhere."""
    if not owner(app.settings, req) or not req.message_id:
        return
    lib = app.memory.library
    now = lib.clock()
    with closing(app.db.connect()) as c:
        data = state(c, NS, lib.scope, {})
        ticket = _ticket(c, app.settings)
    req._file_started = now
    req._file_ticket = ticket
    req._file_focus = {}
    req._file_floor = data.get("floor", 0)
    from packages.core import file_continuation

    file_continuation.begin(app, req)
    if "until" not in data:
        return
    with app.db.transaction() as c:
        if state(c, NS, lib.scope, {}) != data:
            return
        put(c, NS, lib.scope, {"floor": req._file_floor, "topic": now})
    if data["until"] > now and data["ticket"] == ticket:
        req._file_focus = data


def followup(req):
    focus = getattr(req, "_file_focus", {})
    return bool(focus.get("refs") and _FOLLOW.search(req.text) and not _ACTION.search(req.text))


def clarification(req, s, message="请引用要看的文件，或告诉我文件编号。"):
    """The pending object can supply a question to the read path only."""
    text = req.text.strip()
    if 0 < len(text) <= 600 and _READ.search(text) and not _ACTION.search(text) and not bare(text):
        question = clean(text, s, limit=600, for_model=True)
        if question:
            req._file_unresolved = question
    return message


def question(req):
    if (
        (not req.text.strip() and req.reply_message_id)
        or getattr(req, "_selected_by_name", False)
        or bare(req.text)
        or re.fullmatch(r"(?:就是|是)?(?:文件|文档|资料)\s*[#＃]\s*\d+[。 ]*", req.text)
    ):
        return getattr(req, "_file_focus", {}).get("question", "")
    return ""


def _store(c, key, now, refs, mids, *, ticket=None, question="", started=None):
    old = state(c, NS, key, {})
    floor = old.get("floor", 0)
    for ref in refs:
        if ref["kind"] == "artifact":
            for mid in mids:
                c.execute(
                    "INSERT OR IGNORE INTO owner_result_replies SELECT scope,?,id FROM owner_artifacts "
                    "WHERE scope=? AND id=? AND expires>?",
                    (str(mid), key, ref["id"], now),
                )
    if started is not None and max(floor, old.get("at", 0)) > started:
        return
    put(
        c,
        NS,
        key,
        dict(
            floor=floor,
            at=now,
            topic=now if started is None else started,
            until=now + (1800 if question else DAY),
            ticket=ticket,
            refs=refs,
            mids=[str(x) for x in mids],
            question=question,
        ),
    )


def confirm(app, req, result):
    if not owner(app.settings, req) or not result.receipts or not hasattr(req, "_file_started"):
        return
    lib = app.memory.library
    ctx = req.personal or {}
    pending = getattr(req, "_file_unresolved", "")
    outputs = getattr(req, "_generated_outputs", [])
    if ctx.get("artifact"):
        outputs = [ctx["artifact"]["id"]]
    if outputs:
        refs = [dict(kind="artifact", id=x) for x in outputs]
    elif pending:
        refs = getattr(req, "_file_choices", [])
    elif ctx.get("documents") and not getattr(req, "_file_export", False):
        refs = [dict(kind="document", **x) for x in ctx["documents"]]
    else:
        return
    if ctx and not app.valid(req):
        return
    with app.db.transaction() as c:
        if req._file_ticket == _ticket(c, app.settings):
            from packages.core import file_continuation

            file_continuation.confirmed(app, c, req, result, refs)
            _store(
                c,
                lib.scope,
                lib.clock(),
                refs,
                result.receipts,
                ticket=req._file_ticket,
                question=pending,
                started=req._file_started,
            )


def delivered(c, pkg, part, mid):
    """Called within the receipt transaction. PDF mids are hashes, not quote IDs."""
    if pkg["kind"] == "pdf" and part == "artifact":
        outputs, mids = [pkg["source"]], []
    elif pkg["kind"] == "workflow" and part == "brief":
        row = c.execute(
            "SELECT result FROM workflow_inputs WHERE job=? AND expires>?", (pkg["source"], time.time())
        ).fetchone()
        from packages.core import file_continuation

        result = json.loads(row[0]) if row else {}
        file_continuation.delivered(c, pkg, mid, result)
        outputs, mids = result.get("artifacts", []), [mid]
    else:
        return
    if outputs:
        from types import SimpleNamespace

        s = SimpleNamespace(bot_qq=pkg["bot"], owner_qq=pkg["owner"])
        _store(
            c,
            private_scope(s),
            time.time(),
            [dict(kind="artifact", id=x) for x in outputs],
            mids,
            ticket=_ticket(c, s),
        )


def _one(c, lib, refs, req):
    text = req.text
    candidates = []
    refs = list({(r["kind"], r["id"]): r for r in refs}.values())
    for ref in refs:
        if ref["kind"] == "document":
            row = lib._get(c, ref["id"], ref["version"])
            label = f"文件 #{row['id']} {row['name']}"
        else:
            row = c.execute(
                "SELECT name FROM owner_artifacts WHERE id=? AND scope=? AND expires>?",
                (ref["id"], lib.scope, lib.clock()),
            ).fetchone()
            if not row:
                raise ProfileError("上次的结果已删除或过期，请重新指定文件。")
            label = row["name"]
        candidates.append((ref, row["name"], label))
    matched = [
        r
        for r, name, _ in candidates
        if re.search(r"(?<![a-z0-9._/-])" + re.escape(name) + r"(?![a-z0-9._/-])", text, re.I)
    ]
    if not matched and re.search(r"\.(?:pdf|csv|tsv|xlsx|docx|png|jpe?g|txt|md)(?![a-z0-9_])", text, re.I):
        raise ProfileError("文件名和当前资料不一致，请引用目标文件或指定文件编号。")
    if len(matched) == 1:
        req._selected_by_name = any(name.casefold() == text.strip().casefold() for _, name, _ in candidates)
        return matched[0]
    if len(candidates) == 1:
        return candidates[0][0]
    raise ProfileError("请指定要读哪份文件。可选文件有 " + "、".join(x[2] for x in candidates[:5]))


async def resolve(lib, client, req, *, implicit):
    from packages.core.file_reference import resolve_qq

    focus = getattr(req, "_file_focus", {})
    refs = focus.get("refs", [])
    if refs and (implicit or str(req.reply_message_id) in focus.get("mids", [])):
        with closing(lib.db.connect()) as c:
            if len(refs) > 1:
                req._file_choices = refs
            return _one(c, lib, refs, req)
    if not implicit and req.reply_message_id:
        with closing(lib.db.connect()) as c:
            outputs = [
                dict(kind="artifact", id=row[0])
                for row in c.execute(
                    "SELECT artifact FROM owner_result_replies WHERE scope=? AND mid=?",
                    (lib.scope, str(req.reply_message_id)),
                )
            ]
            if outputs:
                return _one(c, lib, outputs, req)
    ref = await resolve_qq(lib, client, req, implicit=implicit)
    if implicit and ref and ref["at"] <= getattr(req, "_file_floor", 0):
        return None
    if ref:
        with closing(lib.db.connect()) as c:
            return _one(c, lib, [ref], req)
    return None
