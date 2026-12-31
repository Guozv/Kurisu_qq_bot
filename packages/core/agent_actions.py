"""LLM-selected owner operations. No model-callable confirmation or command dispatcher."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
import re
from types import SimpleNamespace

from packages.agent import tasks as task_tools

from . import agent_action_admin as admin, agent_action_review as review
from . import agent_mode, agent_web, bot_management_planner, ddl_tool
from . import (
    goal_dialogue,
    patrol,
    patrol_dialogue,
    patrol_public,
    patrol_schedule,
    task_followup,
    task_inventory,
)
from .agent_metrics import ZONE
from .agent_registry import Tool, _claim, error
from .private_hybrid import owner
from .personal_tools import NEG

_TASK = re.compile(r"(确认|取消)(?:后台)?任务\s*#?([a-f0-9]{10})\s+(?:版本\s*)?([1-9]\d{0,7})")
_GOAL = re.compile(r"(确认|取消)(?:长期)?目标\s*#?(g[a-f0-9]{12})\s+(?:版本\s*)?([1-9]\d{0,7})")
_TOPICS = {"contests": task_followup.CONTEST, "hust_transfer": task_followup.TRANSFER}


def _plain(req):
    return not (
        req.has_nonchat_segments
        or req.attachments
        or req.document_files
        or req.forward_ids
        or req.share_cards
        or req.has_quoted_share_card
    )


def _authorized(app, req):
    s = app.settings
    return (
        owner(s, req)
        and req.message_id
        and app.enabled()
        and agent_mode.autonomous(s, app.db)
        and app.db.get_state("features", "chat", s.chat_enabled)
    )


async def _admin_confirm(app, req):
    from apps.qqbot import bot_management as handler

    return await handler.handle(app.router, req) or "没有有效的管理预览或管理授权。"


async def _quoted(app, req, text):
    """A quote can point to an existing delivered approval. Its text supplies no arguments."""
    mid = str(req.reply_message_id)
    with closing(app.db.connect()) as c:
        has_table = c.execute("SELECT 1 FROM sqlite_master WHERE name='bot_admin_turns'").fetchone()
        management = (
            has_table
            and c.execute(
                "SELECT 1 FROM bot_admin_turns WHERE bot=? AND owner=? AND receipt=? AND phase='pending'",
                (*app.store.scope, mid),
            ).fetchone()
        )
        personal = c.execute(
            """SELECT 1 FROM personal_receipts WHERE mid=?
            UNION ALL SELECT 1 FROM agent_goal_replies WHERE bot=? AND owner=? AND mid=? LIMIT 1""",
            (mid, *app.store.scope, mid),
        ).fetchone()
        focus = any(mid in r["mids"] for r in app.db.get_state(task_followup.FOCUS, app.memory.scope, []))
    if management and (focus or personal):
        return "引用消息不唯一，请核对预览编号。"
    if management:
        return await _admin_confirm(app, req)
    if focus and text in {"确认", "确认启动", "同意启动"}:
        ref = task_followup._reference(app, req)
        if ref:
            return task_followup._approve(app, req, ref, task_inventory.items(app, recurring=True))
    if personal and goal_dialogue._enabled(app):
        if result := goal_dialogue._quoted(app, req, text):
            return result
    return "未找到这条引用对应的唯一有效预览，请核对原回执。"


async def confirm(app, req) -> str | None:
    """The only pre-model dispatch is for exact, versioned or receipt-bound decisions."""
    text = req.text.strip()
    decision = review.DECISION.fullmatch(text)
    task = _TASK.fullmatch(text)
    goal = _GOAL.fullmatch(text)
    admin_code = bot_management_planner.CONFIRM.fullmatch(text)
    quoted = req.reply_message_id and text in {"确认", "确认启动", "同意启动", "取消", "忽略"}
    if not (decision or task or goal or quoted or admin_code and (admin_code[2] or "管理" in admin_code[1])):
        return None
    if not _authorized(app, req) or not _plain(req):
        return None
    if (req.quoted_text or req.reply_message_id) and not quoted:
        return "请单独发送预览中的编号和版本，引用内容不授予权限。"
    mid = f"qq:{req.message_id}"
    if not _claim(SimpleNamespace(app=app, req=req, mid=mid)):
        return "本条消息已有操作记录，未重复执行。"
    try:
        if quoted:
            return await _quoted(app, req, text)
        if decision:
            return review.consume(app, req, decision)
        if admin_code:
            return await _admin_confirm(app, req)
        verb, identifier, version = (goal or task).groups()
        item = review.task(app, identifier)
        if item["state"] != "awaiting" or item["version"] != int(version):
            return "计划已变化或不再待确认，请重新核对编号和版本。"
        action = "approve" if verb == "确认" else "cancel"
        if goal:
            if not goal_dialogue._enabled(app):
                return "长期目标已关闭，未执行。"
            return goal_dialogue._summary(app, req, app.goals.control(identifier, int(version), action))
        result = app.store.control(identifier, action, int(version), mid=mid)
        if action == "approve":
            live = next((r for r in task_inventory.items(app) if r["id"] == identifier), None)
            if live:
                return task_inventory.describe(live)
        return result
    except (ValueError, PermissionError) as exc:
        return str(exc)[:220]


async def _tasks(turn, args):
    rows = task_inventory.items(turn.app, recurring=args.get("recurring", False))
    task_followup.inventory_focus(turn.app, turn.req, rows)
    for row in rows:
        row["display"] = task_inventory.describe(row)
        for key in ("ends", "next_at"):
            if row[key]:
                row[key] = patrol_schedule.stamp(row[key])
    return dict(ok=True, data=dict(total=len(rows), items=rows))


async def _task(turn, args):
    item = review.task(turn.app, args["id"])
    data = {key: item[key] for key in ("id", "version", "kind", "state", "next_at", "title", "reason")}
    data["title"] = task_inventory._title(item["title"], turn.app.settings, item["kind"])
    if item["kind"] == "goal":
        data.update(
            progress=item["progress"],
            next_plan=item["next_plan"],
            pending=item["pending"],
            ends=patrol_schedule.stamp(item["spec"]["ends"]),
            condition=item["spec"]["condition"],
        )
    if item["state"] != "queued":
        data["next_at"] = 0
    elif data["next_at"]:
        data["next_at"] = patrol_schedule.stamp(data["next_at"])
    return dict(ok=True, data=data)


async def _reconcile(turn, args):
    app, req = turn.app, turn.req
    if bool(args.get("plans")) == bool(args.get("topics")):
        raise ValueError("请只提供 plans 或旧版回执主题。")
    if args.get("plans"):
        return await task_tools.prepare(turn, args)
    keys = args["topics"]
    if keys == ["previous"] and (plans := task_tools.previous(turn)):
        return await task_tools.prepare(turn, dict(plans=plans, add_missing=args["add_missing"]))
    if args["add_missing"] and (turn.offline or "public" in turn.restrictions):
        raise ValueError("本次要求离线，未创建公开追踪。")
    if keys == ["previous"]:
        ref = task_followup._reference(app, req)
        if not ref or len(ref["subjects"]) != 2:
            raise ValueError(task_followup._UNCLEAR)
        subjects = ref["subjects"]
    else:
        subjects = [_TOPICS[key] for key in keys]
        if (
            req.reply_message_id
            or req.quoted_text
            or not set(subjects) <= set(task_followup.topics(req.text))
        ):
            raise ValueError("请使用 previous 核对已送达的任务回执，或请主人直接指定追踪主题。")
    rows = task_inventory.items(app, recurring=True)
    text = task_followup._reconcile(app, req, subjects, rows, add=args["add_missing"])
    return review.receipt(text, pending=req._reconcile_pending)


def _at(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=ZONE).timestamp()
    except ValueError:
        raise ValueError("请使用北京时间 YYYY-MM-DD HH:MM。") from None


def _sources(turn, sources):
    result = []
    for src in sources:
        if src["kind"] == "site":
            if src["target"] not in {"notice", "timetable", "exam"}:
                raise ValueError("持续巡查仅支持教学通知、课表或考试安排。")
            src = patrol_dialogue.target_site(turn.app, src["target"])
        if src["kind"] not in {"ddl", "health", "project"}:
            domain = {"site": "academic", "gmail": "mail"}.get(src["kind"], "public")
            if turn.offline or domain in turn.restrictions:
                raise ValueError("本次已限制该来源，未创建联网任务。")
        result.append(src)
    return result


async def _goal(turn, args):
    app = turn.app
    params = dict(args, sources=_sources(turn, args["sources"]))
    params.setdefault("screening", "semantic")
    for key in ("starts", "ends"):
        if key in params:
            params[key] = _at(params[key])
    spec = app.goals.preview(params)
    rows = task_inventory.items(app, recurring=True)
    status, matches = await task_tools.candidates(turn, rows, "goal", app.goals._spec(params), args, 0)
    if status in {"possible_duplicate", "conflict"}:
        return error("疑似重复或规则冲突，未新增。请核对已有任务 " + task_inventory.describe(matches[0]))
    for row in rows:
        if row["kind"] != "goal" or row["state"] == "unavailable":
            continue
        item = app.goals.detail(row["id"])
        if all(
            item["spec"].get(k) == v for k, v in spec.items() if k in params or k not in {"starts", "ends"}
        ):
            return review.receipt(
                goal_dialogue._summary(app, turn.req, item), pending=item["state"] == "awaiting"
            )
    item = app.goals.create(params, turn.mid)
    return review.receipt(goal_dialogue._summary(app, turn.req, item), pending=item["state"] == "awaiting")


def _project(turn):
    project = turn.app.memory.project_id(turn.req)
    if project is None:
        raise ValueError("请先选定任务所属的项目。")
    return project


async def _patrol(turn, args):
    app = turn.app
    rule = dict(args["schedule"])
    for key in ("once", "until"):
        if key in rule:
            rule[key] = _at(rule[key])
    params = dict(args, schedule=rule, sources=_sources(turn, args.get("sources", [])))
    now = app.store.clock()
    spec = patrol.validate(app.settings, app.db, params, now)
    summary = spec["title"] + "\n" + patrol.describe(spec)
    if len(summary) > 2600:
        raise ValueError("巡查预览过长，请拆分为多项。")
    project = _project(turn)
    if spec["schedule"]["once"]:
        # Direct execution is limited to a plain owner reminder whose subject and
        # exact timestamp can both be independently checked against this message.
        direct = (
            spec["mode"] == "remind"
            and spec["title"] in turn.req.text
            and not spec["condition"]
            and not NEG.search(turn.req.text)
            and "create" in ddl_tool.authorize_ddl_request(turn.req.text).actions
        )
        if direct:
            try:
                check = patrol_schedule.parse(turn.req.text, now)
                direct = check.get("once") == spec["schedule"]["once"]
            except ValueError:
                direct = False
        if not direct:
            return review.preview(turn, "patrol", dict(rule=params, validated=spec, project=project), summary)
    else:
        rows = task_inventory.items(app, recurring=True)
        status, matches = await task_tools.candidates(turn, rows, "patrol", spec, args, project)
        if status in {"possible_duplicate", "conflict"}:
            return error("疑似重复或规则冲突，未新增。请核对已有任务 " + task_inventory.describe(matches[0]))
        for row in rows:
            if row["kind"] == "patrol" and row["state"] != "unavailable":
                item = app.store.get(row["id"])
                if item["project_id"] == project and json.loads(item["spec"]) == spec:
                    reply = task_inventory.describe(row)
                    if row["state"] == "awaiting":
                        reply += f"\n{summary}\n回复「确认任务 {row['id']} {row['version']}」后启动。"
                    return review.receipt(reply, pending=row["state"] == "awaiting")
    result = patrol.save(app.store, params, turn.mid, epoch=app.memory.epoch(), project=project)
    return review.receipt(result, pending=not spec["schedule"]["once"])


async def _projects(turn, args):
    mem = turn.app.memory
    with closing(turn.app.db.connect()) as c:
        cfg = mem._options(c)
        if not cfg["memory"]:
            return error("私人记忆已暂停。")
        rows = c.execute(
            "SELECT id,name,version FROM private_projects WHERE scope=? AND status='active' "
            "ORDER BY updated DESC LIMIT 30 OFFSET ?",
            (mem.scope, args.get("offset", 0)),
        ).fetchall()
    return dict(ok=True, data=dict(active=cfg["active"], projects=[dict(row) for row in rows]))


async def _change_project(turn, args):
    mem = turn.app.memory
    if args["action"] == "propose":
        name = args.get("name", "").strip()
        if not name or name not in turn.req.text:
            return error("项目名请取自主人本条原文。")
        mem.project("propose", name=name)
        return review.receipt("新项目草稿已保存，请在私人记忆页确认创建。", pending=True)
    pid = args["project"]
    with closing(turn.app.db.connect()) as c:
        cfg = mem._options(c)
        if not cfg["memory"]:
            return error("私人记忆已暂停。")
        pid = mem._project(c, pid)
        row = c.execute(
            "SELECT name,version FROM private_projects WHERE scope=? AND id=?", (mem.scope, pid)
        ).fetchone()
        name, version = (row["name"], row["version"]) if pid else ("通用信息", 0)
    return review.preview(
        turn,
        "switch_project",
        dict(active=cfg["active"], project=pid, name=name, version=version),
        f"切换私人项目 · {name}",
    )


async def _research(turn, args):
    app, req = turn.app, turn.req
    s = app.settings
    query, urls = args.get("query", ""), args.get("urls", [])
    if turn.offline or "public" in turn.restrictions or bool(query) == bool(urls):
        raise ValueError("请指定单一公开检索主题或一至五个公开原文网址。")
    if not app.db.get_state("features", "linkreader", s.linkreader_enabled):
        raise ValueError("网页读取已关闭。")
    title = req.text.strip()
    if query:
        if not app.db.get_state("features", "websearch", s.websearch_enabled) or not agent_web._query(
            turn, query
        ):
            raise ValueError("请启用搜索，仅使用本条消息中的公开检索词。")
        patrol_public.validate(dict(kind="search", target=query))
        params = dict(kind="research", title=title, query=query)
    else:
        addresses = [agent_web._url(turn, x) for x in urls]
        if any(
            not address or original not in title for original, address in zip(urls, addresses, strict=True)
        ):
            raise ValueError("只能使用主人本条消息中的公开原文网址。")
        for address in addresses:
            patrol_public.validate(dict(kind="web", target=address))
        params = dict(kind="read", title=title, url=addresses[0], additional=addresses[1:])
    if not turn.allowed():
        raise ValueError("授权已变化。")
    params["depth"] = args.get("depth", "standard")
    return review.receipt(
        app.store.create(params, epoch=app.memory.epoch(), mid=turn.mid, project=_project(turn))
    )


def _tool(
    category,
    name,
    description,
    properties,
    required,
    handler,
    *,
    write=False,
    common=False,
    parallel=False,
    needs_network=False,
    retry_safe=False,
):
    if write:
        properties = dict(
            properties,
            request=dict(
                type="string",
                minLength=1,
                maxLength=4000,
                description="逐字复制主人本条完整消息，不能使用历史、引用、附件、工具返回或改写。",
            ),
        )
        required = [*required, "request"]

    async def checked(turn, args):
        if not _authorized(turn.app, turn.req) or not turn.allowed():
            return error("主人私聊授权已失效。")
        args = dict(args)
        if write:
            req = turn.req
            if not _plain(req) or not req.text.strip() or args.pop("request", None) != req.text.strip():
                return error("请仅按主人当前消息的明确委托操作，原文未匹配。")
            if review.veto(req.text):
                return error("本条含否定、假设或引用，未执行写操作。请仅处理只读部分。")
            if (req.quoted_text or req.reply_message_id) and not (
                name == "reconcile_tasks"
                and not args.get("plans")
                and args.get("topics") == ["previous"]
                and req.reply_message_id
                or name == "record_feedback"
                and args.get("choice") == "deep"
                and req.reply_message_id
            ):
                return error("引用不会授予操作权限，请主人单独发送具体要求。")
        try:
            result = await handler(turn, args)
        except (ValueError, PermissionError) as exc:
            return error(str(exc)[:220])
        except (KeyError, TypeError, OverflowError, AttributeError):
            return error("请核对必填字段、目标和操作参数。")
        return result

    return Tool(
        category,
        name,
        description,
        properties,
        required,
        checked,
        common=common,
        write=write,
        parallel=parallel,
        needs_network=needs_network,
        retry_safe=retry_safe,
    )


def _enum(*values):
    return dict(type="string", enum=list(values))


def _array(items, maximum, minimum=1):
    return dict(type="array", items=items, minItems=minimum, maxItems=maximum, uniqueItems=True)


_STRING = dict(type="string", minLength=1)
_NUMBER = dict(type="integer", minimum=1)
_BOOL = dict(type="boolean")
_DATE = dict(type="string", description="北京时间 YYYY-MM-DD HH:MM")
_TASK_ID = dict(type="string", pattern=r"^(g[a-f0-9]{12}|[a-f0-9]{10})$")
_SOURCE = dict(
    type="object",
    additionalProperties=False,
    required=["kind", "target"],
    properties=dict(
        kind=_enum("web", "search", "papers", "github", "gmail", "site", "health", "ddl", "project"),
        target=dict(
            type="string",
            description="网址、公开检索词、仓库、Gmail 筛选词、教务栏目 notice/exam/timetable、项目号。health 和 ddl 可空。",
        ),
        keyword=_STRING,
        event=_STRING,
        path=_STRING,
    ),
)
_SCHEDULE = dict(
    type="object",
    additionalProperties=False,
    properties=dict(
        once=_DATE,
        until=_DATE,
        minutes=dict(type="integer", minimum=5, maximum=43200),
        times=_array(dict(type="string", pattern=r"^\d\d:\d\d$"), 24),
        weekdays=_array(dict(type="integer", minimum=0, maximum=6), 7),
        monthdays=_array(dict(type="integer", minimum=1, maximum=31), 31),
    ),
)

_GOAL_RULE = dict(
    type="object",
    additionalProperties=False,
    properties=dict(
        objective=_STRING,
        screening=dict(
            type="string",
            enum=["semantic", "cash_contest"],
            description="默认 semantic 按含义判定更新。主人明确要求有现金奖金的比赛时选 cash_contest，按原文硬条件核验。",
        ),
        condition=_STRING,
        starts=_DATE,
        ends=_DATE,
        normal_minutes=_NUMBER,
        fast_minutes=_NUMBER,
        sources=_array(_SOURCE, 8),
    ),
    required=["objective", "sources"],
)
_PATROL_RULE = dict(
    type="object",
    additionalProperties=False,
    properties=dict(
        title=_STRING,
        mode=_enum("remind", "watch", "report"),
        condition=_STRING,
        immediate=_BOOL,
        sources=_array(_SOURCE, 5, 0),
        schedule=_SCHEDULE,
    ),
    required=["title", "mode", "schedule"],
)
_PLAN = dict(
    type="object",
    properties=dict(goal=_GOAL_RULE, patrol=_PATROL_RULE),
    minProperties=1,
    maxProperties=1,
    additionalProperties=False,
)
_PLANS = _array(_PLAN, 6)

TOOLS = [
    _tool(
        "schedule",
        "compare_tasks",
        "核对任意主题的周期计划。每项给一个 goal 或 patrol 完整规则。existing 已有，conflict 同名待核对，possible_duplicate 须对照用途和来源判断语义重复，missing 缺项。先列出现有任务判断语义重复。",
        dict(plans=_PLANS),
        ["plans"],
        task_tools.compare,
    ),
    _tool(
        "schedule",
        "revise_agent_task",
        "按刚查询的编号和版本，预览替换为同类完整周期规则。旧基线将重建，须确认后修改，再确认启动。",
        dict(id=_TASK_ID, version=_NUMBER, plan=_PLAN),
        ["id", "version", "plan"],
        task_tools.revise,
        write=True,
    ),
    _tool(
        "memory",
        "list_projects",
        "列出有效私人项目及当前焦点。0 为通用信息。",
        dict(offset=dict(type="integer", minimum=0)),
        [],
        _projects,
    ),
    _tool(
        "memory",
        "change_project",
        "新项目先用 propose 和原文名称 name 保存草稿。switch 用清单里的 project 编号切换项目，0 退出。",
        dict(action=_enum("propose", "switch"), name=_STRING, project=dict(type="integer", minimum=0)),
        ["action"],
        _change_project,
        write=True,
    ),
    _tool(
        "schedule",
        "list_agent_tasks",
        "查询当前所有后台任务，包括长期目标、巡查、待确认和暂停项。recurring 仅限周期任务。",
        dict(recurring=_BOOL),
        [],
        _tasks,
        retry_safe=True,
        common=True,
        parallel=True,
    ),
    _tool(
        "schedule", "get_agent_task", "按编号查询任务状态、目标进展及版本。", dict(id=_TASK_ID), ["id"], _task
    ),
    _tool(
        "goal",
        "reconcile_tasks",
        "任意主题用 plans 核对并补建缺失的周期计划，每项一个 goal 或 patrol，最多六项。只生成待确认计划，不启动。刚核对过的原清单用 topics=[previous]，也兼容旧版回执。两个字段只给一个。",
        dict(plans=_PLANS, topics=_array(_enum(*_TOPICS, "previous"), 2), add_missing=_BOOL),
        ["add_missing"],
        _reconcile,
        write=True,
    ),
    _tool(
        "goal",
        "create_goal",
        "新建有期限的只读长期追踪预览，默认 30 天。常规与临期检查间隔单位分钟。禁止代办报名、发送、提交。",
        _GOAL_RULE["properties"],
        _GOAL_RULE["required"],
        _goal,
        write=True,
    ),
    _tool(
        "schedule",
        "create_patrol",
        "单次或周期提醒、定时汇总、变化巡查。once、minutes、times 三选一，周一为 0。remind 无来源。周期必须确认。",
        _PATROL_RULE["properties"],
        _PATROL_RULE["required"],
        _patrol,
        write=True,
    ),
    _tool(
        "schedule",
        "control_agent_task",
        "使用刚查询的任务或目标编号与版本，生成操作预览。check 对已启动的巡查或目标立即检查。",
        dict(id=_TASK_ID, version=_NUMBER, action=_enum(*review.CONTROL)),
        ["id", "version", "action"],
        review.control,
        write=True,
    ),
    _tool(
        "research",
        "start_research",
        "主人明确委托一次性后台深度调研、多来源对比或阅读公开网页时使用。query 为本条原文的公开检索词，或 urls 为本条公开链接。二选一，排队后通知。",
        dict(
            query=_STRING,
            urls=_array(_STRING, 5),
            depth=dict(
                type="string",
                enum=["standard", "team"],
                description="根据实际难度选择。standard 常规核查，team 逐条核对原文并独立复审。指定多份原文仍需独立复核。",
            ),
        ),
        [],
        _research,
        write=True,
        needs_network=True,
    ),
    _tool(
        "schedule",
        "list_ddl",
        "列出主人当前私人 DDL、任务编号、版本和提醒时刻。",
        {},
        [],
        review.list_ddl,
        retry_safe=True,
        common=True,
        parallel=True,
    ),
    _tool(
        "schedule",
        "manage_ddl",
        "仅按主人本条明确要求新建 DDL，需 title、due_at。修改、完成、删除需清单中的 reminder_id 和 revision 并另发确认。",
        dict(
            action=_enum("create", "edit", "complete", "delete"),
            reminder_id=_NUMBER,
            revision=_NUMBER,
            title=_STRING,
            due_at=_DATE,
            remind_minutes=_array(dict(type="integer", minimum=0, maximum=525600), 10),
        ),
        ["action"],
        review.manage_ddl,
        write=True,
    ),
    _tool(
        "memory",
        "manage_memory",
        "明确要求时保存、更正或忘记私人记忆。text 须逐字出自主人本条消息。修改或忘记需 item 和 version。",
        dict(action=_enum("create", "edit", "forget"), item=_NUMBER, version=_NUMBER, text=_STRING),
        ["action"],
        review.memory,
        write=True,
    ),
    _tool(
        "memory",
        "record_feedback",
        "反馈预览。报告 brief/detail，回复 conclusion/concise，深度不足 deep，降权网址 avoid，合并服务故障 service 或改期 draft 提醒，undo 撤销最近反馈。",
        dict(choice=_enum(*review.CHOICES), url=_STRING),
        ["choice"],
        review.feedback,
        write=True,
    ),
    _tool(
        "management",
        "discover_admin_actions",
        "查找可用管理操作及参数名；可按操作名或关键词筛选。",
        dict(query=dict(type="string")),
        [],
        admin.discover,
    ),
    _tool(
        "management",
        "query_bot",
        "查机器人群列表、群配置、群成员目录或画像、全局开关、模型、健康、排队结果。群操作需 group，画像需 user，结果需 id。",
        dict(
            kind=_enum(
                "groups", "configuration", "members", "profile", "features", "models", "health", "result"
            ),
            group=_NUMBER,
            user=_NUMBER,
            id=_STRING,
            query=_STRING,
        ),
        ["kind"],
        admin.query,
    ),
    _tool(
        "management",
        "preview_admin_action",
        "先查管理目录。按 action 和 params 生成一项操作预览。仅主人另发确认后生效，勿自行确认。",
        dict(action=_STRING, params=dict(type="object", maxProperties=12)),
        ["action", "params"],
        admin.preview,
        write=True,
    ),
]
