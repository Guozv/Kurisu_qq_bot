"""Receipt-bound, private, read-only document continuations.

An offer and a file receipt are independent. The first stores a purpose, the
second can add a candidate, and only the background consumer joins the two.
Pointers live in the same excluded-from-backups namespace as private file focus.
"""

from __future__ import annotations

import asyncio
from contextlib import closing
import hashlib
import json
import re
import time
from types import SimpleNamespace

from packages.core import agent_mode, file_context
from packages.core.personal_delivery import package, put, route, state
from packages.core.private_documents import EXPLICIT, VISIBLE
from packages.core.private_hybrid import clean, options, private_scope
from packages.core.private_reliability import policy
from packages.core.profile_memory import ProfileError

WINDOW = 2 * 3600
_NS = file_context.NS
_SUFFIX = ":awaiting:"
_AGAIN = re.compile(
    r"(?:请|帮我)?(?:根据|结合|按照?|用|对照)?(?:这|那|刚才的|新发的|刚上传的)?"
    r"(?:份|个|张)?(?:文件|资料|成绩单|附件|表格|图|报告)?"
    r"(?:来|继续|接着|继续做|接着做|继续分析|继续核对|继续上次的任务)[！!。 ]*"
)
_CHOOSE = re.compile(
    r"(?:请)?(?:用|选|选择|根据)?(?:文件|资料|文档)\s*[#＃]\s*(\d{1,18})\s*(?:继续|来|继续分析|继续核对)?[。!！ ]*"
)
# Verbs in a recap ("根据你上传的报告") are not permission to wait for
# another file. Require a present request with a material as its object.
_ADDRESS = r"(?:请|麻烦|能否|能不能|可否|(?:你|您)?(?:也)?可以|(?:我)?还?需要(?:你|您))(?:你|您)?(?:再|直接|先|再给我)?"
_ASK = re.compile(
    rf"^(?:{_ADDRESS}(?:上传|提供|补充|给我|发送给我|发给我|发来|发我|发(?!给|送)|告诉我)(?!的|过|了)"
    rf"|(?:{_ADDRESS})?(?:把|将)(?=.{{1,96}}(?:发给我|发我|发来|上传|告诉我|给我))"
    rf"|(?:发我|发给我|告诉我|我还需要你?的))(?:一下)?(.{{1,128}})$"
)
_TYPE = re.compile(
    r"成绩单|成绩表|已修(?:的)?课程|已修(?:的)?学分|已修(?:的)?专业选修|"
    r"明细表|数据表|原始数据|表格|Excel|CSV|XLSX|论文|简历|合同|报告|附件|文档|资料|文件|PDF",
    re.I,
)
_TABULAR = re.compile("明细表|数据表|原始数据|表格|Excel|CSV|XLSX", re.I)
_NEGATIVE = re.compile("不用|无需|不必|别发|不要|禁止|不能|不需要|请勿")
_LABELS = {
    "transcript": "成绩单",
    "table": "数据表",
    "document": "补充资料",
    "paper": "论文",
    "resume": "简历",
    "contract": "合同",
    "report": "报告",
}


def install(db):
    # Remove the complete waiting record on deletion/change of any bound
    # object. Never convert a deleted copy into a grant for its source.
    for table, trigger, predicate in (
        (
            "private_documents",
            "UPDATE OF version,scope,project",
            """
            json_extract(value,'$.primary.id')=OLD.id OR
            EXISTS(SELECT 1 FROM json_each(value,'$.primary.artifact.sources') r WHERE json_extract(r.value,'$.id')=OLD.id) OR
            EXISTS(SELECT 1 FROM json_each(value,'$.uploads') r WHERE json_extract(r.value,'$.id')=OLD.id)""",
        ),
        ("owner_artifacts", "UPDATE", "json_extract(value,'$.primary.artifact.id')=OLD.id"),
        (
            "private_memories",
            "UPDATE OF version,status,scope",
            """
            EXISTS(SELECT 1 FROM json_each(value,'$.facts') f WHERE json_extract(f.value,'$[0]')=OLD.id)""",
        ),
    ):
        for action in ("DELETE", trigger):
            db.execute_script(f"""CREATE TRIGGER IF NOT EXISTS waiting_{table}_{action.split()[0]}
            AFTER {action} ON {table} BEGIN
             DELETE FROM state WHERE namespace='{_NS}' AND key GLOB OLD.scope||'{_SUFFIX}*' AND ({predicate});
            END;""")


def _rows(c, scope):
    return [
        json.loads(r[0])
        for r in c.execute(
            "SELECT value FROM state WHERE namespace=? AND key GLOB ? ORDER BY rowid DESC",
            (_NS, scope + _SUFFIX + "*"),
        )
    ]


def _save(c, scope, task):
    put(c, _NS, scope + _SUFFIX + task["token"], task)


def reset(c, scope):
    c.execute("DELETE FROM state WHERE namespace=? AND key GLOB ?", (_NS, scope + _SUFFIX + "*"))


def clear(c, s):
    reset(c, private_scope(s))


def purge(c, scope, now):
    c.execute(
        "DELETE FROM state WHERE namespace=? AND key GLOB ? AND json_extract(value,'$.expires')<=?",
        (_NS, scope + _SUFFIX + "*", now),
    )


def _requested(body):
    """Only count a direct request in the answer, never citations or file excerpts."""
    kinds = set()
    text = re.sub(r"\s*[*_]\s*", "", body.partition("\n出处")[0][:5000])
    for phrase in re.split(r"[\n。？！!?，,;；]", text):
        phrase = re.sub(r"^(?:[-•]|\d+[.、])?\s*", "", phrase.strip())
        ask = _ASK.fullmatch(phrase)
        if (
            not ask
            or _NEGATIVE.search(phrase)
            or re.search(
                r"发(?:送)?给(?!我)|上传.{0,64}[到至]|提交给|发送至|转发|已收到|已经收到|的要求|[「“《]",
                phrase,
            )
        ):
            continue
        for word in _TYPE.findall(ask[1]):
            if word.startswith(("成绩", "已修")):
                kinds.add("transcript")
            elif _TABULAR.fullmatch(word):
                kinds.add("table")
            else:
                kinds.add(
                    {"论文": "paper", "简历": "resume", "合同": "contract", "报告": "report"}.get(
                        word, "document"
                    )
                )
    if len(kinds) > 1:
        kinds.discard("document")
    return kinds.pop() if len(kinds) == 1 else ""


def _enabled(c, s):
    return bool(
        policy(c, s)["continuation"]
        and route(c, s)
        and agent_mode.current(c, s)["enabled"]
        and options(c, s)["documents"]
        and state(c, "features", "personal_agent", True)
        and state(c, "features", "chat", getattr(s, "chat_enabled", True))
    )


def _doc(c, s, ref, now, project):
    return c.execute(
        f"""SELECT id,status,project,expires,reply FROM private_documents d WHERE {VISIBLE}
           AND id=? AND version=? AND project IN (0,?)""",
        (private_scope(s), now, ref["id"], ref["version"], project),
    ).fetchone()


def _valid(c, s, task, now):
    if not _enabled(c, s) or now >= task["expires"] or task["ticket"] != file_context._ticket(c, s):
        return False
    if task["start"] <= state(c, _NS, private_scope(s), {}).get("floor", 0):
        return False
    project = task["project"]
    cfg = options(c, s)
    if cfg["active"] not in (0, project):
        return False
    primary = task["primary"]
    if primary["kind"] == "artifact":
        from packages.core.artifact_view import valid

        if not valid(c, s, primary["artifact"], now=now) or primary["artifact"]["project"] != project:
            return False
    else:
        doc = _doc(c, s, primary, now, project)
        if not doc or doc["status"] != "ready":
            return False
    for fid, version in task["facts"]:
        if (
            not cfg["memory"]
            or not c.execute(
                """SELECT 1 FROM private_memories WHERE scope=? AND id=? AND
           version=? AND project IN (0,?) AND status='active' AND origin='owner' AND (expires IS NULL OR expires>?)""",
                (private_scope(s), fid, version, project, now),
            ).fetchone()
        ):
            return False
    return all(_doc(c, s, x, now, project) for x in task["uploads"])


def _offer(c, s, *, mids, started, now, body, question, primary, project, facts):
    expected = _requested(body)
    if not expected or not mids or not _enabled(c, s):
        return
    from packages.core.page_selection import wants_export

    if not isinstance(question, str) or len(question) > 800:
        return
    question = clean(EXPLICIT.sub("指定资料", question), s, limit=800)
    if not question or file_context._ACTION.search(question) or wants_export(question):
        return
    scope = private_scope(s)
    refs = [str(x) for x in mids]
    token = hashlib.sha256((scope + ":" + refs[0]).encode()).hexdigest()[:24]
    old = _rows(c, scope)
    if any(t["token"] == token or t["start"] > started for t in old):
        return
    focus = state(c, _NS, scope, {})
    if focus.get("topic", focus.get("at", 0)) > started:
        return
    if primary["kind"] == "artifact":
        expiry = primary["artifact"]["expires"]
    else:
        doc = _doc(c, s, primary, now, project)
        if not doc:
            return
        expiry = doc["expires"]
    expires = min(now + 86400, expiry or now + 86400)
    record = dict(
        token=token,
        mids=refs,
        primary=primary,
        project=project,
        question=question,
        facts=facts,
        ticket=file_context._ticket(c, s),
        start=started,
        until=min(expires, now + WINDOW),
        expires=expires,
        expected=expected,
        active=True,
        uploads=[],
        job="",
        state="waiting",
    )
    if not _valid(c, s, record, now):
        return
    for t in old:
        if t["active"]:
            _save(c, scope, dict(t, active=False))
    _save(c, scope, record)


def confirmed(app, c, req, result, refs):
    if getattr(result, "state", None) != "sent" or policy(c, app.settings).get("invalidated", 0) != getattr(
        req, "_wait_policy", 0
    ):
        return
    lib = app.memory.library
    ctx = req.personal or {}
    if upload := getattr(req, "_supplement", None):
        _add(app, c, req, upload, result.receipts)
        return
    if not ctx or not getattr(req, "_reading_file", False) or not getattr(result, "text", ""):
        return
    unique = {r["id"]: r for r in refs}
    if len(unique) != 1:
        return
    primary = next(iter(unique.values()))
    if ctx.get("artifact"):
        primary = {"kind": "artifact", "artifact": ctx["artifact"]}
        project = ctx["artifact"]["project"]
    else:
        project = lib._get(c, primary["id"], primary["version"])["project"] or ctx["project_pin"]
    _offer(
        c,
        app.settings,
        mids=result.receipts,
        started=req._file_started,
        now=lib.clock(),
        body=result.text,
        primary=primary,
        question=ctx.get("question") or req.text,
        project=project,
        facts=ctx.get("owner_facts", []),
    )


def delivered(c, pkg, mid, result):
    """Only a server-built continuation descriptor grants a delayed text answer a follow-up."""
    spec = result.get("continuation")
    if not spec:
        return
    s = SimpleNamespace(bot_qq=pkg["bot"], owner_qq=pkg["owner"], chat_enabled=True)
    # A delayed result cannot silently restore an old topic.
    if c.execute(
        "SELECT 1 FROM chat_deliveries WHERE scope=? AND created_at>? AND state='sent' LIMIT 1",
        (private_scope(s), pkg["created"]),
    ).fetchone():
        return
    _offer(
        c,
        s,
        mids=[mid],
        started=spec.get("started", pkg["created"]),
        now=time.time(),
        body=result["body"],
        primary=spec["primary"],
        question=spec["question"],
        project=spec["project"],
        facts=spec.get("facts", []),
    )


def begin(app, req):
    """Resolve only this owner's explicit quote or still-live, same-topic offer."""
    scope = app.memory.scope
    now = req._file_started
    with closing(app.db.connect()) as c:
        req._wait_policy = policy(c, app.settings).get("invalidated", 0)
        items = _rows(c, scope)
        if not items or not _enabled(c, app.settings):
            return
        text = req.text.strip()
        autonomous = getattr(req, "_autonomous_revision", None) is not None
        # An ordinary owner photo is a chat attachment. Only an upload or an
        # explicit file-number choice can consume a waiting document request.
        image = (
            not autonomous
            and len(req.attachments) == 1
            and getattr(req.attachments[0], "kind", None) == "image"
        )
        valid_upload = bool(len(req.document_files) == 1 or image)
        bare = not autonomous and (file_context.bare(text) or _AGAIN.fullmatch(text))
        choice = _CHOOSE.fullmatch(text)
        respond = not (req.share_cards or req.forward_ids or (req.attachments and not image)) and (
            bare or choice or (not text and (valid_upload or (not autonomous and req.reply_message_id)))
        )
        target = None
        single = (
            not autonomous
            and not (
                req.reply_message_id
                or req.attachments
                or req.document_files
                or req.share_cards
                or req.forward_ids
            )
            and re.match(
                r"^(?:请)?只(?:看|分析|核对|总结|读)(?:新发的|这份|刚发的)?(?:成绩单|补充资料|附件|新文件|报告|表格)",
                text,
            )
        )
        if single and not file_context._ACTION.search(text):
            for item in items:
                if (
                    item["active"]
                    and now < item["until"]
                    and item["uploads"]
                    and _valid(c, app.settings, item, now)
                ):
                    if len(item["uploads"]) == 1:
                        req._only_supplement = item["uploads"][0]
                    else:
                        req._file_notice = "请指定要单独阅读的文件编号。"
                    break
        if respond:
            for t in items:
                cited = str(req.reply_message_id) in t["mids"] if req.reply_message_id else False
                if not cited and (req.reply_message_id or not t["active"] or now >= t["until"]):
                    continue
                if valid_upload and t["job"]:
                    continue
                if not _valid(c, app.settings, t, now):
                    continue
                target = t
                break
    for t in items:
        if t["active"] and t != target:
            with app.db.transaction() as c:
                if state(c, _NS, scope + _SUFFIX + t["token"]) == t:
                    _save(c, scope, dict(t, active=False))
    if not target:
        return
    req._file_wait = target["token"]
    if valid_upload:
        req._file_wait_image = image
        return
    with app.db.transaction() as c:
        task = state(c, _NS, scope + _SUFFIX + target["token"])
        if not task or not _valid(c, app.settings, task, now):
            req._file_notice = "资料或权限已变化，请重新指定任务。"
            return
        if task["job"]:
            req._file_notice = f"这份资料已关联任务 #{task['job']}，无需重复提交。"
            return
        if req.reply_message_id and (not task["active"] or task["until"] <= now):
            task.update(active=True, until=min(task["expires"], now + WINDOW))
        if choice:
            identifier = int(choice[1])
            if not any(x["id"] == identifier for x in task["uploads"]):
                if not req.reply_message_id:
                    # Explicitly reading some other numbered document.
                    _save(c, scope, dict(task, active=False))
                    return
                row = c.execute(
                    f"SELECT id,version FROM private_documents d WHERE {VISIBLE} AND id=? AND project IN (0,?)",
                    (scope, now, identifier, task["project"]),
                ).fetchone()
                if not row or _is_primary(task, identifier):
                    req._file_notice = "未找到可用于这次核对的补充文件，请检查编号。"
                    return
                task["uploads"].append(dict(row))
            task["selected"] = identifier
            task.update(state="processing", error="")
        elif task["state"] == "ambiguous":
            req._file_notice = _clarify(task)
        elif not task["uploads"]:
            req._file_notice = f"请补充{_LABELS[task['expected']]}，收到后我会接着核对。"
        if not hasattr(req, "_file_notice"):
            req._file_notice = "已收到补充资料，解析完成后会接着核对。"
        _save(c, scope, task)


def _is_primary(task, identifier):
    p = task["primary"]
    if p["kind"] == "document":
        return p["id"] == identifier
    return identifier in {r["id"] for r in p["artifact"]["sources"]}


def attach(c, app, req, item):
    token = getattr(req, "_file_wait", None)
    if not token:
        return ""
    task = state(c, _NS, app.memory.scope + _SUFFIX + token)
    if not task or item["project"] not in (0, task["project"]) or _is_primary(task, item["id"]):
        return ""
    req._supplement = dict(id=item["id"], version=item["version"])
    return "解析后会核对是否匹配上次所需的" + _LABELS[task["expected"]] + "，匹配时自动继续。"


def _add(app, c, req, item, mids):
    scope = app.memory.scope
    task = state(c, _NS, scope + _SUFFIX + req._file_wait)
    now = app.memory.library.clock()
    if not task or task["job"] or not _valid(c, app.settings, task, now):
        return
    if req.reply_message_id and str(req.reply_message_id) in task["mids"]:
        task["until"] = min(task["expires"], now + WINDOW)
        task["active"] = True
    if not task["active"] or req._file_started >= task["until"] or item in task["uploads"]:
        return
    row = _doc(c, app.settings, item, now, task["project"])
    if not row or str(req.message_id) != row["reply"]:
        return
    if len(task["uploads"]) >= 5:
        task["active"] = False
    else:
        task["uploads"].append(item)
        task["mids"] += [str(req.message_id), *(str(x) for x in mids)]
        task["expires"] = min(task["expires"], row["expires"] or task["expires"])
        task["until"] = min(task["until"], task["expires"])
        task["state"] = "processing"
        task.pop("selected", None)
        task.pop("error", None)
    _save(c, scope, task)


def _matches(c, doc, expected):
    parts = [
        tuple(r)
        for r in c.execute(
            "SELECT location,body FROM private_passages WHERE doc=? ORDER BY id LIMIT 20", (doc["id"],)
        )
    ]
    if not parts:
        return False
    from packages.core.academic_review import is_transcript

    if is_transcript(parts):
        return expected == "transcript"
    if expected == "transcript":
        return False
    text = "\n".join(body for _, body in parts)
    if expected == "table":
        rows = [line.split(" | ") for label, line in parts if re.search(r"第\s*\d+\s*行", label)]
        return len(rows) >= 2 and len(rows[0]) >= 2 and len(rows[0]) == len(rows[1])
    hints = {
        "paper": "摘要|Abstract|参考文献|关键词",
        "resume": "工作经历|教育经历|个人简历|教育背景|项目经历",
        "contract": "甲方|乙方|合同编号|违约责任",
        "report": "报告|调研背景|主要结论|执行摘要",
    }
    if expected in hints:
        return len(set(re.findall(hints[expected], text, re.I))) >= 2
    # A request for an unspecified "file" needs a human selection.
    return False


def _clarify(task):
    if task.get("error"):
        return task["error"]
    labels = "、".join(f"#{x['id']}" for x in task["uploads"])
    return f"请确认要用哪份资料接着核对。候选 {labels}。可回复「用文件 #{task['uploads'][0]['id']} 继续」。"


def _prompt(app, c, task, error=""):
    scope = app.memory.scope
    task.update(state="ambiguous", error=error)
    _save(c, scope, task)
    package(
        app.settings,
        app.db,
        c,
        key=task["token"] + ":" + str(len(task["uploads"])),
        kind="file_clarify",
        title="",
        summary="",
        source=task["token"],
        version=len(task["uploads"]),
        expires=task["until"],
    )


def render(c, s, pkg):
    task = state(c, _NS, private_scope(s) + _SUFFIX + pkg["source"])
    now = time.time()
    if (
        task
        and task["state"] == "ambiguous"
        and task["active"]
        and now < task["until"]
        and len(task["uploads"]) == pkg["version"]
        and _valid(c, s, task, now)
    ):
        return dict(pkg, brief=_clarify(task))
    return None


def _consume(app):
    scope = app.memory.scope
    clock = app.memory.library.clock
    with closing(app.db.connect()) as c:
        task = next((t for t in _rows(c, scope) if t["active"] and t["state"] == "processing"), None)
        if not task or not _valid(c, app.settings, task, clock()):
            return False
        uploads = task["uploads"]
        if selected := task.get("selected"):
            uploads = [x for x in uploads if x["id"] == selected]
        # A second candidate may still be parsing. Do not select the first
        # file simply because it finished earlier. Check the content of all
        # candidates before inferring that exactly one satisfies the request.
        rows = [_doc(c, app.settings, x, clock(), task["project"]) for x in uploads]
        if any(not r or r["status"] not in ("ready", "failed") for r in rows):
            return False
        failed = any(r["status"] == "failed" for r in rows)
        matches = (
            []
            if failed
            else [
                ref
                for ref, row in zip(uploads, rows, strict=True)
                if selected or _matches(c, row, task["expected"])
            ]
        )
    # All I/O and document parsing have finished before taking the write lock.
    with app.db.transaction() as c:
        if state(c, _NS, scope + _SUFFIX + task["token"]) != task or not _valid(
            c, app.settings, task, clock()
        ):
            return False
        if failed and len(uploads) == 1:
            _prompt(app, c, task, "补充文件解析失败，请到私人知识库查看原因或上传可读的新文件。")
        elif len(matches) != 1:
            _prompt(app, c, task)
        else:
            from packages.core.document_workflow import submit

            try:
                c.execute("SAVEPOINT queue_continuation")
                job = submit(
                    app,
                    c,
                    token=task["token"],
                    primary=task["primary"],
                    supplement=matches[0],
                    question=task["question"],
                    project=task["project"],
                    facts=task["facts"],
                )
            except ProfileError:
                c.execute("ROLLBACK TO queue_continuation")
                c.execute("RELEASE queue_continuation")
                _prompt(app, c, task, "暂时不能启动核对，请在任务中心检查任务和权限。")
            else:
                c.execute("RELEASE queue_continuation")
                _save(c, scope, dict(task, state="submitted", job=job))
    return True


async def tick(app):
    if not app.enabled() or app.metrics.foreground:
        return False
    return await asyncio.to_thread(_consume, app)


def status(c, s):
    result = dict(state="idle", until=0, expected="", candidates=[], job="", token="")
    now = time.time()
    for task in _rows(c, private_scope(s)):
        if task["active"] and now < task["until"] and _valid(c, s, task, now):
            result.update(
                state=task["state"],
                until=task["until"],
                expected=_LABELS[task["expected"]],
                candidates=[r["id"] for r in task["uploads"]],
                job=task["job"],
                token=task["token"],
            )
            break
    return result


def _pending(c, s, token):
    if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{24}", token):
        raise ProfileError("请刷新任务。", 409)
    task = state(c, _NS, private_scope(s) + _SUFFIX + token)
    now = time.time()
    if not task or task["job"] or not task["active"] or now >= task["until"] or not _valid(c, s, task, now):
        raise ProfileError("待补充的任务已失效或已开始执行，请刷新。", 409)
    return task


def choose(c, s, token, identifier):
    """Resolve an ambiguity in the same transaction as the authenticated admin POST."""
    task = _pending(c, s, token)
    if (
        task["state"] != "ambiguous"
        or type(identifier) is not int
        or not any(r["id"] == identifier for r in task["uploads"])
    ):
        raise ProfileError("请从当前任务候选中选择。", 409)
    task.update(selected=identifier, state="processing", error="")
    _save(c, private_scope(s), task)


def dismiss(c, s, token):
    _pending(c, s, token)
    c.execute("DELETE FROM state WHERE namespace=? AND key=?", (_NS, private_scope(s) + _SUFFIX + token))
