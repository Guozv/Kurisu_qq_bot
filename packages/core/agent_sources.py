"""Owner-only, on-demand evidence for the GPT planner. Never forward provider objects."""

from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import date, datetime
import hashlib
import shlex
import time

from . import agent_mode, mail_reader, owner_tools, personal_hub, site_reader
from .agent_metrics import ZONE, today
from .agent_registry import Tool, error
from .agent_source_files import REQUEST, bound_request, TOOLS as FILE_TOOLS, bind_files, ingest as ingest
from .message_images import _message_id
from .private_hybrid import clean, options, owner
from .workflow_state import Grant, TaskPlan


def _data(turn, data):
    if not turn.allowed():
        return error("本轮授权已变更。")
    turn.req._private_tool_used = True
    return {"ok": True, "data": data}


async def read_gpt_usage(turn, args):
    """One private response only. No polling, user identifiers or shared quota cache."""
    metrics = turn.app.metrics
    day = today()
    with closing(turn.app.db.connect()) as c:
        row = c.execute(
            "SELECT requests FROM agent_usage WHERE bot=? AND owner=? AND day=?",
            (metrics.bot, metrics.owner, day),
        ).fetchone()
    limit = turn.app.db.get_state("agent_limits", metrics.key, {}).get("limit", 0)
    windows = []
    for item in turn.refs.get("rate_limits", []):
        if item["reset_at"] > time.time():
            reset = datetime.fromtimestamp(item["reset_at"], ZONE).isoformat(timespec="seconds")
            windows.append(
                dict(
                    window=item["window"],
                    reset_beijing=reset,
                    minutes=item.get("minutes"),
                    used_percent=item.get("used_percent"),
                )
            )
    return _data(
        turn,
        dict(
            source="机器人当前登录账号的 Codex 响应。本地后台计数与服务商额度独立。",
            windows=windows,
            note="每个窗口分别列出，不代表其他产品或统一重置。"
            if windows
            else "本轮没有有效的账号重置时间，不能推算。",
            local_background=dict(day_beijing=day, requests=row[0] if row else 0, daily_limit=limit or None),
        ),
    )


async def read_tibo_notice(turn, args):
    app = turn.app
    service = getattr(app.router, "tibo", None)
    if service is None or not app.db.get_state("features", "tibo", app.settings.tibo_enabled):
        return error("Tibo 公告监控未开启。")
    turn.guard(lambda: app.db.get_state("features", "tibo", app.settings.tibo_enabled))
    return _data(
        turn, dict(source="本地留存的最近一条 Tibo 公开公告，不代表个人额度", notice=service.latest())
    )


async def read_hub(turn, args):
    app, req = turn.app, turn.req
    s, db = app.settings, app.db
    target = args["target"]
    if not owner(s, req) or not turn.allowed() or target not in site_reader.TARGETS:
        return error("本次请求没有对应的教务权限。")
    day = None
    if target == "timetable":
        try:
            day = (
                date.fromisoformat(args["date"])
                if args.get("date")
                else datetime.fromtimestamp(app.store.clock(), ZONE).date()
            )
            if args.get("date", day.isoformat()) != day.isoformat():
                raise ValueError
        except (TypeError, ValueError):
            return error("请用北京时间的有效日期 YYYY-MM-DD。")
    try:
        source, rows = await personal_hub.read(
            app,
            req,
            target,
            day=day,
            suffix=args.get("account"),
            allowed=turn.allowed,
            binding=turn.refs.setdefault(("hub", target), {}),
        )
    except personal_hub.HubError as exc:
        return error(str(exc))
    turn.guard(lambda: site_reader.valid(s, db, source))
    req._site_grant = source
    req._hub_query = True
    if target == "timetable":
        return _data(turn, personal_hub.annotate(rows, source))
    scores = target in {"grade", "credit"}
    offset = args.get("offset", 0)
    page = rows[offset : offset + 30]
    lines = []
    for row in page:
        if isinstance(row, dict) and row.get("column", target) == target and not row.get("empty"):
            title, body = row.get("title"), row.get("text", "")
            if not isinstance(title, str) or not isinstance(body, str):
                continue
            line = " · ".join(filter(None, (title, body)))
        elif scores and isinstance(row, str):
            line = row
        else:
            continue
        if line := clean(line, s, limit=750):
            lines.append(line)
    empty = (
        len(rows) == 1
        and isinstance(rows[0], dict)
        and rows[0].get("column") == target
        and (rows[0].get("empty") is True and rows[0].get("complete") is True)
    )
    if not lines and not empty:
        return error("该页没有可安全核实的教务记录，不能判断整个栏目为空。")
    data = {
        "source": "HUB " + site_reader.TARGETS[target] + "（当前可见列表）",
        "rows": lines,
        "empty": empty,
        "complete": empty
        or (len(rows) == len(lines) and all(isinstance(r, dict) and r.get("complete") is True for r in rows)),
        "next_offset": offset + len(page) if offset + len(page) < len(rows) else None,
    }
    if empty and target == "exam":
        data["message"] = (
            "留档时考试安排列表为空。" if source["kind"] == "hub_archive" else "考试安排列表为空。"
        )
    return _data(turn, personal_hub.annotate(data, source))


async def search_memory(turn, args):
    mem, req = turn.app.memory, turn.req
    if not turn.allowed() or not owner(mem.settings, req):
        return error("私人记忆权限已变更。")
    query = clean(args["query"], mem.settings, limit=320)
    project = mem.project_id(req)
    if project is None or not query:
        return error("请明确当前项目和检索词。")
    with closing(mem.db.connect()) as c:
        cfg = mem._options(c)
    if not cfg["memory"]:
        return error("私人记忆已关闭。")
    rows = await asyncio.to_thread(mem._candidates, project, _message_id(req.reply_message_id))
    vectors = None
    if getattr(mem.semantic, "ready", False) and any(r["vector"] for r in rows):
        vectors = await mem.semantic._encode([query], 0.16)
    evidence, hits = await asyncio.to_thread(mem._rank, rows, query, vectors, project)
    ctx = dict(scope=mem.scope, epoch=cfg["epoch"], project_id=project, hits=hits)
    turn.guard(lambda: mem.valid(ctx) and mem.project_id(req) == project)
    return _data(
        turn,
        {
            "count": len(hits),
            "evidence": clean(evidence, mem.settings, limit=2400),
            "hits": [dict(item=mid, version=version) for mid, version in hits],
        },
    )


async def read_report(turn, args):
    app, req = turn.app, turn.req
    if not owner(app.settings, req) or not turn.allowed():
        return error("报告权限已变更。")
    with closing(app.db.connect()) as c:
        if args.get("id"):
            row = c.execute(
                "SELECT * FROM agent_reports WHERE bot=? AND owner=? AND project_id=? AND id=?",
                (*app.store.scope, app.memory.project_id(req), args["id"]),
            ).fetchone()
        else:
            row = app.dialogue._report(c, req)
    if not row or not app.project_available(row["project_id"]):
        return error("找不到对应的研究报告，请核对项目或引用原回执。")
    ctx = {"report": row["id"]}
    turn.guard(lambda: app.dialogue.valid(ctx))
    req._report_id = row["id"]
    body = clean(row["body"], app.settings, limit=120000)
    if not body:
        return error("报告正文无法安全展示。")
    start = args.get("offset", 0)
    return _data(
        turn,
        dict(
            id=row["id"],
            title=clean(row["title"], app.settings, limit=180),
            body=body[start : start + 4000],
            more=len(body) > start + 4000,
        ),
    )


def _mail_query(turn, query):
    """Only owner-supplied content and bounded Gmail filters may leave this process."""
    if (
        not query.strip()
        or not clean(query, turn.app.settings, limit=300)
        or any(ch in query for ch in ("\r", "\n", "\x00", "://"))
    ):
        raise ValueError
    words = shlex.split(query)
    if not words:
        raise ValueError
    for word in words:
        if word in {"in:inbox", "is:unread", "has:attachment", "in:sent", "is:starred"}:
            continue
        key, sep, value = word.partition(":")
        if sep and key in {"after", "before"}:
            date.fromisoformat(value.replace("/", "-"))
            continue
        if sep and key in {"newer_than", "older_than"} and value[-1:] in {"d", "m", "y"}:
            if value[:-1].isdecimal() and 1 <= int(value[:-1]) <= 365:
                continue
        if sep and key not in {"subject", "filename", "from", "label"}:
            raise ValueError
        term = value if sep else key
        if not term or term.casefold() not in turn.req.text.casefold():
            raise ValueError
    return query.strip()


def _mail_headers(s, item):
    return dict(
        subject=clean(item["subject"], s, limit=300) or "（主题已隐藏）",
        sender=clean(item["sender"], s, limit=100) or "（发件地址已隐藏）",
        date=datetime.fromtimestamp(item["stamp"], ZONE).isoformat(timespec="seconds"),
    )


async def _mail(turn, kind, args):
    app, req = turn.app, turn.req
    s, db = app.settings, app.db
    if not owner(s, req) or not turn.allowed():
        return error(mail_reader.NOTICE)
    with closing(db.connect()) as c:
        scope = mail_reader.current(c, s)
        if kind == "attachment" and not options(c, s)["documents"]:
            return error("私人知识库已关闭，不能导入附件。")
    if not scope or not scope[2]:
        return error("请先在邮件中心启用 Gmail 只读查询并完成账号验证。")
    try:
        if kind == "search":
            params = dict(query=_mail_query(turn, args["query"]))
        else:
            parent = turn.refs.get("mail_ids", {}).get(args["id"])
            if not parent:
                if len(args["id"]) != 16 or args["id"] not in req.text:
                    return error("请先搜索邮件或由主人指定有效查询编号。")
                parent = args["id"]
            params = dict(parent=parent, index=args["index"] - 1)
        digest = hashlib.sha256(str((turn.mid, kind, params)).encode()).hexdigest()[:36]
        rid = mail_reader.new(s, db, kind, "agent:" + digest, expected_account=scope[2], **params)
    except ValueError:
        return error("请核对主人提供的搜索词、邮件编号、序号或只读权限。")
    deadline = time.monotonic() + 40
    while turn.allowed():
        with closing(db.connect()) as c:
            row = mail_reader.read(c, s, rid)
        if not row or row["account"] != scope[2] or row["kind"] != kind:
            return error(mail_reader.NOTICE)
        if row["status"] == "ready":
            break
        if row["status"] == "failed":
            return error("邮件查询失败，请核对 Gmail 授权和附件格式。")
        if time.monotonic() >= deadline:
            return error("仍在等待 Gmail，只读查询编号 #" + rid + "，请稍后到邮件中心核对。")
        await asyncio.sleep(0.3)
    else:
        return error(mail_reader.NOTICE)

    def current():
        with closing(db.connect()) as c:
            return mail_reader.current(c, s) == scope and bool(mail_reader.read(c, s, rid))

    turn.guard(current)
    # The model gets only a turn-local reference, never a mailbox ID or URL.
    ids = turn.refs.setdefault("mail_ids", {})
    ref = f"M{len(ids) + 1}"
    ids[ref] = rid
    data = mail_reader.output(row)
    if kind == "search":
        turn.refs.setdefault("mail_queries", {})[ref] = params["query"]
    result = {"id": ref}
    if kind in ("search", "thread"):
        result["items"] = [dict(index=i, **_mail_headers(s, m)) for i, m in enumerate(data["items"], 1)]
    elif kind == "open":
        result.update(_mail_headers(s, data))
        text = clean(data["text"], s, limit=100000)
        query = turn.refs.get("mail_queries", {}).get(args["id"])
        if query and text and not data["truncated"] and len(text) <= 4800:
            turn.refs.setdefault("opened_mail", set()).add(query)
        result.update(
            text=text[:4800] or "（无可安全展示的正文）",
            truncated=bool(data["truncated"] or len(text) > 4800),
            files=[
                dict(index=i, name=clean(f["name"], s, limit=160), size=f["size"])
                for i, f in enumerate(data["files"], 1)
            ],
        )
    else:
        lib = app.memory.library
        with closing(db.connect()) as c:
            doc = lib._get(c, data["document"], 1)
        bind_files(turn, [doc])
        result.update(file_id=doc["id"], name=clean(doc["name"], s, limit=180), status=doc["status"])
    return _data(turn, result)


async def search_mail(turn, args):
    return await _mail(turn, "search", args)


async def read_mail(turn, args):
    return await _mail(turn, "thread" if args.get("thread") else "open", args)


async def read_attachment(turn, args):
    return await _mail(turn, "attachment", args)


async def run_mail_workflow(turn, args):
    app, req = turn.app, turn.req
    s = app.settings
    if not bound_request(turn, args) or not owner(s, req):
        return error("请核对主人本条邮件处理委托，不能从引用或附件发起。")
    try:
        query = _mail_query(turn, args["query"])
        if args["operation"] == "summary" and query in turn.refs.get("opened_mail", ()):
            return error("本轮已有该查询的完整正文，可直接归纳。若需继续处理附件可选择附件或表格操作。")
        selectors = {}
        for part in shlex.split(query):
            key, sep, val = part.partition(":")
            if sep and key in {"subject", "from", "filename"}:
                if key in selectors or (key == "from" and "@" not in val):
                    raise ValueError
                selectors[key] = val
    except ValueError:
        return error("请使用主人给出的关键词、发件地址或完整附件名。")
    goal = clean(req.text, s, limit=800)
    if not goal or len(req.text) > 800:
        return error("请缩短委托并移除敏感参数。")
    with closing(app.db.connect()) as c:
        mailbox = mail_reader.current(c, s)
        cfg = options(c, s)
        revision = owner_tools.policy(c, s)["revision"]
        mode = agent_mode.current(c, s)
    if not mailbox or not mailbox[2]:
        return error("请先在邮件中心完成 Gmail 只读验证。")
    table = args["operation"] == "table"
    attachment = table or args["operation"] == "attachment"
    if attachment and not cfg["documents"]:
        return error("私人知识库已暂停，不能导入附件。")
    if (not attachment and "filename" in selectors) or (
        not table and (args.get("deliver") or args.get("format"))
    ):
        return error("指定附件时请选择附件操作，仅表格任务支持文件投递。")
    target = dict(
        query=query,
        latest=args.get("latest", False),
        attachment=attachment,
        subject=selectors.get("subject"),
        exact_subject=args.get("exact_subject", False),
        sender=selectors.get("from"),
        filename=selectors.get("filename"),
    )
    grants = [Grant("mail", "核对指定邮件身份并读取匹配内容", target)]
    checks = ["核实搜索条件与邮件身份", "核对指定资料"]
    title = "指定邮件附件阅读" if attachment else "指定邮件归纳"
    if table:
        target["table_ext"] = ["." + args["format"]] if args.get("format") else [".xlsx", ".csv", ".tsv"]
        grants.append(Grant("python", "断网计算指定邮件表格"))
        checks.extend(["核实唯一匹配的表格附件", "核对计算结果"])
        title = "邮件附件计算与结果核对"
        if args.get("deliver"):
            checks.append("校验 CSV 或 XLSX 文件并私聊交付")
    plan = TaskPlan(
        goal,
        title,
        grants,
        checks,
        revision,
        time.time() + mail_reader.EXPIRE,
        mode["revision"],
        policy=cfg["revision"],
        pin=cfg["active"],
        account=mailbox[2],
        original=goal,
        combination=table,
        table_delivery=args.get("deliver", False),
    )
    try:
        receipt = app.store.create(None, epoch=app.memory.epoch(), mid=turn.mid, plan=plan)
    except ValueError:
        return error("任务所需的邮件、组合或计算权限已关闭，请核对工具与权限。")
    return {"ok": True, "receipt": receipt}


async def calculate(turn, args):
    if not bound_request(turn, args):
        return error("请核对主人本条计算要求，不能从引用或附件发起。")
    tool = owner_tools.OwnerTools(turn.app, turn.req, turn.allowed, calculation=True)
    if not tool.valid():
        return error("断网计算工具已关闭或本次输入不适用。")
    result = await tool.call("analyze_files", {"code": args["code"]}, turn.mid)
    if result.get("ok"):

        def current():
            with closing(turn.app.db.connect()) as c:
                return owner_tools._enabled(c, turn.app.settings, "python", tool.revision)

        turn.guard(current)
        if tool.footer:
            # The authenticated admin download location is only for the owner.
            return {"ok": True, "receipt": result["data"]["text"] + "\n" + tool.footer}
    return result


_OFFSET = {"type": "integer", "minimum": 0, "maximum": 120000}
_MAIL = {
    "query": {
        "type": "string",
        "minLength": 1,
        "maxLength": 300,
        "description": "只用主人原话中的词，支持 subject:、from:完整地址、filename:完整文件名、after:YYYY/MM/DD、is:unread、in:inbox 等。",
    }
}
_INDEX = {
    "id": {"type": "string", "pattern": "^(M[1-9][0-9]?|[a-f0-9]{16})$"},
    "index": {"type": "integer", "minimum": 1, "maximum": 40},
}
TOOLS = [
    Tool(
        "management",
        "read_gpt_usage",
        "查看机器人当前 GPT 账号的 Codex 用量窗口和北京时间重置时间（若服务端提供），另列本地后台计数。",
        {},
        [],
        read_gpt_usage,
        retry_safe=True,
        common=True,
        parallel=True,
        cacheable=False,
    ),
    Tool(
        "management",
        "read_tibo_notice",
        "查看本地最近的 Tibo 公开公告，可涉及额度、套餐或新功能。",
        {},
        [],
        read_tibo_notice,
        retry_safe=True,
        parallel=True,
    ),
    Tool(
        "academic",
        "read_hub",
        "查询一个已授权 HUB 栏目。课表按北京日期逐日查，其他栏目返回列表。实时读取失败可返回课表、考试安排或学分的本地留档，须说明留档时间及非实时性。缺失或不完整不能推断无课。",
        {
            "target": {"type": "string", "enum": list(site_reader.TARGETS)},
            "date": {"type": "string", "description": "课表日期 YYYY-MM-DD，默认今天", "maxLength": 10},
            "account": {
                "type": "string",
                "description": "仅主人明确指定的授权尾号",
                "pattern": "^[0-9a-f]{5}$",
            },
            "offset": _OFFSET,
        },
        ["target"],
        read_hub,
        needs_network=True,
        common=True,
        parallel=True,
    ),
    Tool(
        "memory",
        "search_memory",
        "检索当前项目及通用私人记忆（含主人确认资料和历史报告）。",
        {"query": {"type": "string", "minLength": 1, "maxLength": 320}},
        ["query"],
        search_memory,
        common=True,
    ),
    Tool(
        "memory",
        "read_report",
        "阅读明确引用的研究报告，未引用时取当前项目最新报告。可用 offset 翻页。",
        {"id": {"type": "string", "maxLength": 64}, "offset": _OFFSET},
        [],
        read_report,
    ),
    Tool(
        "mail",
        "search_mail",
        "按主人指定范围只读搜索 Gmail，返回查询编号、序号和邮件标题。",
        _MAIL,
        ["query"],
        search_mail,
        needs_network=True,
    ),
    Tool(
        "mail",
        "read_mail",
        "凭搜索结果 id 和 index（从 1 起）读正文、附件列表。thread=true 列出会话。",
        {**_INDEX, "thread": {"type": "boolean"}},
        ["id", "index"],
        read_mail,
        needs_network=True,
    ),
    Tool(
        "mail",
        "read_attachment",
        "凭正文结果 id 和附件序号 index（从 1 起），将指定附件临时导入私人知识库。再用 read_file 读取 file_id。",
        _INDEX,
        ["id", "index"],
        read_attachment,
        needs_network=True,
        exclusive=True,
    ),
    Tool(
        "mail",
        "run_mail_workflow",
        "后台处理指定邮件、唯一匹配附件或表格计算。latest 仅限主人指定最新一封，deliver 仅限要求私聊交付表格。",
        {
            **_MAIL,
            "operation": {"type": "string", "enum": ["summary", "attachment", "table"]},
            "latest": {"type": "boolean"},
            "exact_subject": {"type": "boolean"},
            "deliver": {"type": "boolean"},
            "request": REQUEST,
            "format": {
                "type": "string",
                "enum": ["xlsx", "csv", "tsv"],
                "description": "主人指定的输入表格格式，Excel 选 xlsx。",
            },
        },
        ["query", "operation", "request"],
        run_mail_workflow,
        needs_network=True,
        write=True,
    ),
    Tool(
        "compute",
        "calculate",
        "无输入文件时在断网沙箱运行 Python 计算或生成新文件，打印简短结果。文件分析请用 run_document 的 table 操作。",
        {"code": {"type": "string", "minLength": 1, "maxLength": 3500}, "request": REQUEST},
        ["code", "request"],
        calculate,
        write=True,
        timeout=90,
    ),
    *FILE_TOOLS,
]
