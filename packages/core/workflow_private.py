"""Owner-input-bound tools. No external search or mutation tools enter a private plan."""

from __future__ import annotations

from contextlib import closing
import re
import time
from pathlib import Path

from packages.core import agent_mode, mail_reader, owner_tools
from packages.core.agent_store import Stale, offline, packed
from packages.core.private_documents import EXPLICIT
from packages.core.patrol_timing import mask_mail
from packages.core.private_hybrid import clean, owner, options
from packages.core.profile_memory import ProfileError
from packages.core.workflow_state import DAY, Grant, TaskPlan
from scripts import sandbox_host

COMPARE = re.compile("比较|对比|区别|不同|差别|差异|异同|共同点|横向|逐份|分别总结")
ANALYSIS = re.compile(
    r"分析|处理|统计|算出|计算|绘图|绘制|画图|画出|画个|柱状图|趋势图|折线图|导出|可视化|生成(?:图表|表格)",
    re.I,
)
DOC_REF = re.compile(r"(?:文件|文档|附件|资料|论文|表格)|\.(?:csv|xlsx|tsv|txt|md|docx|pdf)\b", re.I)
MAIL = re.compile(r"邮件|邮箱|Gmail|发来.{0,6}(?:附件|论文|表格)", re.I)
MAIL_ACTION = re.compile("概括|归纳|总结|摘要|整理|提取|读取附件|分析|汇总")
ATTACHMENT = re.compile(r"附件|附带的|发来的?(?:论文|表格|PDF)|表格|Excel|xlsx|csv|tsv", re.I)
TABLE_ACTION = re.compile(
    r"计算|统计|求和|算出|算一下|分组|排序|去重|合计|汇总|总额|生成|导出|输出|另存|制作|均值|平均|按.+?整理|断网|沙箱",
    re.I,
)
TABLE_TYPE = re.compile("表格|Excel|xlsx|csv|tsv", re.I)
TABLE_SEND = re.compile(r"发给我|发我|发回|发到(?:我的)?[Qq]{2}|传给我|回传|给我发|返回(?:结果)?表格")
GUARD = re.compile(
    "拒绝|等会|示范|仅讨论|忘记|先问|不要处理|不必|暂缓|别动|演示|询问|转发到|发给(?:她|他|群|别人)|发送到群"
)
# Only the words the owner explicitly wrote (or a quoted search filter) go to Gmail.
FILTER = re.compile(
    r'(?<![a-z0-9_-])(from|subject|filename|label|after|before):(?:"([^"\n]{1,200})"|([^\s，。；,;「」“”"]+))',
    re.I,
)
EMAIL = re.compile(r"[A-Za-z0-9._+-]+@[a-zA-Z0-9.-]+\.[A-Za-z]{2,}")
NO_DELIVERY = re.compile(
    r"(?:不|别|无须|无需|禁止|避免|取消|暂停|仅供|暂缓|先不).{0,10}(?:发|传|推|交付|通知|QQ|私聊|回传)"
    r"|(?:只|仅|放在|留在|保存到).{0,16}(?:管理页|管理端|下载|网页|网站|后台|本地|链接)"
    r"|(?:管理页|管理端|网页|网站).{0,12}(?:自己|自行|下载|就好|即可)", re.I,
)
AMBIGUOUS = "邮件筛选条件不明确。请用 from:邮箱、subject:\"主题\" 和带引号的完整附件名，未读取邮件。"
ACTION_SPLIT = re.compile(
    r"[,，。;；]|(?:并且?|然后|并再|再)(?:把|将|提取|阅读|汇总|概括|归纳|总结|分析|整理|读取)"
)


QUOTED_QUERY = re.compile(r'[「“"‘][^”’」"\n]{1,220}[」”’"]')


def purpose_of(text):
    """Operators and quoted subject values never confer another tool, date or read scope."""
    return QUOTED_QUERY.sub(lambda m: " " * len(m[0]), mask_mail(text))


def mail_grant(text):
    if offline(text):
        raise ValueError("本轮禁止联网，未发起 Gmail 查询。")
    if re.search(r"https?://|转发|发送邮件|回复邮件|删除邮件", text):
        raise ValueError("只支持查询和整理，请单独指定 Gmail 搜索条件。")
    # Parse filters across clauses. Never silently discard a second selector
    # or use the only file of the right type when a different name was given.
    head = ACTION_SPLIT.split(text, 1)[0]
    fields = {}
    query_parts = []
    remainder = list(text)

    def bind(kind, value):
        if not value or kind in fields or '"' in value or '\n' in value:
            raise ValueError(AMBIGUOUS)
        if kind == "from" and not EMAIL.fullmatch(value):
            raise ValueError(AMBIGUOUS)
        if kind == "filename" and not re.fullmatch(r'[^/\\:*?"<>|]+\.[a-z0-9]{1,10}', value, re.I):
            raise ValueError(AMBIGUOUS)
        fields[kind] = value

    for m in FILTER.finditer(text):
        kind = m[1].lower()
        bind(kind, m[2] or m[3])
        query_parts.append(m[0])
        remainder[m.start():m.end()] = " " * len(m[0])
    exact = False
    for m in QUOTED_QUERY.finditer("".join(remainder)):
        term = m[0][1:-1].strip()
        before = text[:m.start()]
        if re.search(r"主题(?:是|为|包含|叫|有)?\s*$", before):
            bind("subject", term)
            exact = bool(re.search(r"主题(?:是|为|叫)\s*$", before))
            query_parts.append(f'subject:"{term}"')
        elif re.search(r"\.[a-z0-9]{1,10}$", term, re.I):
            bind("filename", term)
        elif m.start() < len(head) and not query_parts:
            bind("keyword", term)
            query_parts.append(term)
        else:
            raise ValueError(AMBIGUOUS)
        remainder[m.start():m.end()] = " " * len(m[0])
    residual = "".join(remainder)
    natural_sender = False
    for m in EMAIL.finditer(residual):
        if re.search(r"(?:接收|收件人|发给|发送至|抄送|寄给)\s*$", residual[:m.start()]):
            raise ValueError(AMBIGUOUS)
        bind("from", m[0])
        natural_sender = True
        query_parts.insert(0, "from:" + m[0])
        remainder[m.start():m.end()] = " " * len(m[0])
    residual = "".join(remainder)
    if (re.search(r"(?<![a-z])(?:from|subject|filename|to|cc|bcc|has|in|is|label|after|before|newer|older|newer_than|older_than)[:：]"
                  r"|[「」“”\"@]|\.(?:xlsx?|csv|tsv|docx?|pdf|txt)(?![a-z0-9])|(?:^|\s)(?:OR|AND)\s", residual, re.I)
            or re.search("或者|排除|不含|不包含|除了|收件人|抄送|文件名|附件名|第[一二三四五六七八九十0-9]+[个份封]", residual)
            or re.search(r"(?:昨天|前天|上周|上个月|最近.{0,3}(?:天|周|月|小时)|近[0-9一二三四五六七八九十]+天)", residual)
            or ("主题" in residual and "subject" not in fields)
            or (re.search("来自|发件人|发来|寄来", residual) and "from" not in fields)):
        raise ValueError(AMBIGUOUS)
    query = " ".join(query_parts)
    if not query and not fields and (m := mail_reader.SEARCH.fullmatch(head)):
        query = re.sub(r"^(?:最近|最新)(?:的)?(?:一封)?\s*", "", m[1].strip())
    if len(query) > 300:
        raise ValueError(AMBIGUOUS)
    if not query or re.fullmatch(r"(?:所有|全部|我的|最近|最新|一封|附件|论文|表格|相关|内容|的)+", query):
        raise ValueError("请写明发件人邮箱或搜索词，例如「搜索邮件“课程更新”并总结最新一封的附件」。")
    purpose = purpose_of(text)
    source = re.split("生成|输出|导出|另存|制作", purpose, maxsplit=1)[0]
    latest = bool(re.search("最近一封|最新一封|最近的?一[份封]|最新的?一[份封]", purpose))
    # Preserve Gmail's own from: search semantics for legacy single-filter summaries.
    # Mailbox addresses in natural language, table requests or compound filters require
    # an exact From header match as well, before requesting the message body.
    exact_sender = natural_sender or len(fields) > 1 or TABLE_TYPE.search(text)
    return Grant(
        "mail",
        "查询本轮指定邮件并读取匹配内容",
        dict(query=query, latest=latest, attachment=bool(ATTACHMENT.search(source) or "filename" in fields),
             subject=fields.get("subject"), exact_subject=exact,
             sender=fields.get("from") if exact_sender else None,
             filename=fields.get("filename")),
    )


def calculate_artifact(app, req, view, doc):
    """Queue one calculation on a generated table. Source IDs are revocation guards only."""
    from packages.core.workflow import eligible

    text = req.text.strip()
    if (
        not owner(app.settings, req)
        or not app.enabled()
        or not eligible(req)
        or GUARD.search(text)
        or owner_tools.NEGATIVE.search(owner_tools._NO_NET.sub("", text))
        or EXPLICIT.search(text)
        or MAIL.search(text)
        or re.search(r"https?://|GitHub|联网查询|网络搜索|查找论文", text, re.I)
    ):
        raise ProfileError("请单独说明需要对这份副本做的计算。")
    goal = clean(text, app.settings, limit=800)
    if not goal:
        raise ProfileError("请移除敏感参数后再委托。")
    if view.memory is not app.memory:
        raise ProfileError("这份副本不在本次授权内。")
    ref = view.artifact_context
    if ref["format"] not in ("csv", "xlsx") or ref["size"] > sandbox_host.INPUT_BYTES:
        raise ProfileError("副本计算只支持 20 MiB 以内的 CSV 或 XLSX 表格。")
    from packages.core.academic_review import sensitive, overview

    parts = view.parts(doc)
    if sensitive(parts, doc["name"]):
        return overview(parts)
    plan = TaskPlan(
        goal,
        "副本数据分析与结果核对",
        [Grant("python", "仅使用本次指定的表格副本进行断网计算")],
        ["完成指定计算", "检查结果格式与可读性", "核对实际输出"],
        ref["tools"],
        min(time.time() + DAY, ref["expires"]),
        ref["mode"],
        docs=ref["sources"],
        policy=ref["policy"],
        pin=ref["pin"],
        artifact=ref,
    )
    try:
        return app.store.create(
            None, epoch=app.memory.epoch(), mid="qq:" + str(req.message_id), project=ref["project"], plan=plan
        )
    except ValueError as exc:
        raise ProfileError("副本或授权已变化，请重新指定资料。") from exc


def submit(app, req, *, due=0, original=""):
    from packages.core.page_selection import wants_export
    from packages.core.workflow import eligible

    text = req.text.strip()
    from .workflow_dialogue import is_scheduled

    if not due and is_scheduled(text):
        return
    purpose = purpose_of(text)
    table = bool(TABLE_TYPE.search(purpose) and TABLE_ACTION.search(purpose))
    is_mail = (
        MAIL.search(text)
        and (MAIL_ACTION.search(purpose) or table)
        and re.search(
            "搜索|查找|查询|帮我|把|找|提取|阅读|整理|总结|分析|归纳|概括|汇总|生成|导出|计算|读取", purpose
        )
    )
    if is_mail and NO_DELIVERY.search(text):
        return "你限制了文件发送方式，本次未读取邮件或安排投递。"
    if is_mail and re.search("刚才|之前|上次|前面|那封|这封", text) and not re.search("查询|查找|搜索", text):
        return
    compare = COMPARE.search(text)
    calculate = ANALYSIS.search(re.sub("数学与统计学院|统计学(?:专业|院)?", "", text))
    if not is_mail and not ((compare or calculate) and (DOC_REF.search(text) or req.reply_message_id)):
        return
    if (
        not owner(app.settings, req)
        or not app.enabled()
        or not eligible(req)
        or not agent_mode.enabled(app.settings, app.db)
        or not app.db.get_state("features", "chat", app.settings.chat_enabled)
        or GUARD.search(text)
        or owner_tools.NEGATIVE.search(owner_tools._NO_NET.sub("", text))
        or wants_export(text)
    ):
        return
    mid = "qq:" + str(req.message_id)
    if prior := app.store.receipt(mid):
        return prior
    if not clean(text, app.settings, limit=800):
        return "请移除敏感参数后再委托。"
    if is_mail and (req.reply_message_id or EXPLICIT.search(text)):
        return "请将邮箱条件和已上传的文件分开指定，避免混用资料。"
    with closing(app.db.connect()) as c:
        cfg = options(c, app.settings)
        revision = owner_tools.policy(c, app.settings)["revision"]
        generation = agent_mode.current(c, app.settings)["revision"]
        account = mail_reader.current(c, app.settings) if is_mail else None
    docs = []
    facts = []
    constraints = []
    deadline = time.time() + DAY
    table_delivery = False
    if is_mail:
        tool = mail_grant(text)
        if not account or not account[-1]:
            return "请先在邮件中心启用并完成一次 Gmail 只读查询，再指定邮件。"
        if tool.target["attachment"] and not cfg["documents"]:
            return "私人知识库已暂停，不能导入附件。"
        grants = [tool]
        title = "指定邮件附件阅读" if tool.target["attachment"] else "指定邮件归纳"
        constraints = ["核实搜索条件与邮件身份", "按指定范围核对原文"]
        if table:
            if not tool.target["attachment"]:
                raise ValueError("请明确指定本次计算的邮件附件。")
            source = re.split("生成|输出|导出|另存|制作", purpose, maxsplit=1)[0]
            tool.target["table_ext"] = [
                ext
                for expr, ext in (("Excel|xlsx", ".xlsx"), ("csv", ".csv"), ("tsv", ".tsv"))
                if re.search(expr, source, re.I)
            ] or [".xlsx", ".csv", ".tsv"]
            grants.append(Grant("python", "仅在断网沙箱内计算本次指定的表格附件"))
            title = "邮件附件计算与结果核对"
            constraints = [
                "核实搜索条件与邮件身份",
                "核对唯一匹配的表格附件",
                "完成断网计算",
                "核对输出及依据",
            ]
            table_delivery = bool(
                TABLE_SEND.search(purpose) or re.search("生成|输出|导出|另存|制作", purpose)
            )
            if table_delivery:
                constraints.append("生成一份可读取的 CSV 或 XLSX 文件并私聊交付")
        deadline = (due or time.time()) + mail_reader.EXPIRE
        project = 0
    else:
        if MAIL.search(text) or re.search(r"https?://|GitHub|联网查询|网络搜索|查找论文", text, re.I):
            return
        rows = app.memory.library.resolve(req)
        if not rows:
            if EXPLICIT.search(text) or (compare and re.search("两份|多个|这几份", text)):
                return "请明确给出目标文件编号，例如「比较文件 #1 和 #2」。"
            return
        if any(d["status"] != "ready" for d in rows):
            return "所选文件尚未解析完或已失败，请在私人知识库确认状态。"
        if len({d["project"] for d in rows if d["project"]}) > 1:
            return "这些资料分属不同项目，请先确认归属后再合并分析。"
        project = next((d["project"] for d in rows if d["project"]), 0)
        docs = [dict(id=d["id"], version=d["version"]) for d in rows]
        deadline = min(deadline, *[d["expires"] or deadline for d in rows])
        if (
            calculate
            and not (compare and any(d["name"].lower().endswith(".pdf") for d in rows))
            and (
                re.search(r"python|数据|表格|画|统计|计算|可视化|绘图|生成图表", text, re.I)
                or all(Path(d["name"]).suffix.lower() in (".csv", ".xlsx", ".tsv") for d in rows)
            )
        ):
            if sum(d["size"] for d in rows) > sandbox_host.INPUT_BYTES:
                return "计算文件合计超过了 20 MiB，请拆分后重试。"
            if not all(
                Path(d["name"]).suffix.lower() in (".csv", ".tsv", ".xlsx", ".json", ".txt", ".md", ".log")
                for d in rows
            ):
                return "表格计算只支持 CSV、TSV、XLSX、JSON 或文本，请先转换文件。"
            from packages.core.academic_review import protected_input

            with closing(app.db.connect()) as c:
                if any(protected_input(c, row) for row in rows):
                    return "成绩资料仅在本地核算。请将成绩单与培养方案一同指定，或引用成绩单查看本地统计。"
            title = "数据分析与结果核对"
            grants = [Grant("python", "仅使用已授权输入文件进行断网计算")]
            constraints = ["完成指定计算", "检查结果格式与可读性", "核对实际输出"]
        elif compare and len(rows) > 1:
            from packages.core.workflow_documents import bind_facts

            facts = bind_facts(app.memory.library, req, rows)
            title = "多文档比较"
            grants = [Grant("document", f"核实文件 #{d['id']} 的原文", d) for d in docs]
            constraints = ["逐份定位相关片段", "核验各文件的引文与比较依据"]
        else:
            return
    # Search filters are sent only to Gmail. No mailbox IDs/addresses enter the model.
    goal = clean(text, app.settings, limit=800)
    if is_mail:
        goal = clean(" ".join(purpose.split()), app.settings, limit=800)
    plan = TaskPlan(
        goal,
        title,
        grants,
        constraints,
        revision,
        deadline,
        generation,
        docs,
        cfg["revision"],
        cfg["active"],
        account[-1] if account else "",
        facts,
        combination=bool(due or (is_mail and table)),
        due=due,
        table_delivery=table_delivery,
        original=clean(original or text, app.settings, limit=800) if due or is_mail else "",
    )
    return app.store.create(None, epoch=app.memory.epoch(), mid=mid, project=project, plan=plan)


def route(app, req, *, due=0, original=""):
    try:
        return submit(app, req, due=due, original=original)
    except (ValueError, ProfileError) as exc:
        return str(exc)[:150] if isinstance(exc, ProfileError) or type(exc) is ValueError else "请检查输入。"


async def doc_evidence(worker, ref, query=""):
    from packages.core.workflow_documents import evidence

    return await evidence(worker, ref, query)


async def execute(worker, grant, args):
    if grant.key == "document":
        return await doc_evidence(worker, grant.target, args.get("query", ""))
    if grant.key == "mail":
        from packages.core.workflow_mail import collect

        return await collect(worker, grant.target)
    if grant.key == "python":
        from packages.core.workflow_calculation import calculate

        return await calculate(worker, args["code"])
    raise Stale


def schema(worker, grant):
    if grant.key == "document":
        return "可提供当前文件内的检索关键词，留空时使用原任务。", {
            "query": {"type": "string", "maxLength": 160}
        }
    if grant.key == "python":
        from packages.core.workflow_calculation import inputs

        return owner_tools.TOOLS["python"].description + (
            " 生成且只生成一个 CSV 或 XLSX 表格，含原列名及数据行，按要求打印行数和关键统计。按月汇总时使用月份列 YYYY-MM，每月一行，对原数值列求和，列名不变，不输出额外合计行、公式、索引或空行。"
            if worker.plan.table_delivery
            else ""
        ) + " 必须读取以下对应路径，打印关键数据，文件写到当前目录。" + packed(inputs(worker)), {
            "code": {"type": "string", "maxLength": 3500}
        }
    return "", {}


def valid_args(grant, args):
    if grant.key == "python":
        return set(args) == {"code"} and isinstance(args["code"], str) and 1 <= len(args["code"]) <= 3500
    if grant.key == "document" and "query" in args:
        return set(args) == {"query"} and isinstance(args["query"], str) and len(args["query"]) <= 160
    return not args
