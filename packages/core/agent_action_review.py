"""Private operation previews. Only a separate, exact owner message consumes a draft."""

from __future__ import annotations

from contextlib import closing
import json
import re
import secrets
import time
import unicodedata

from . import agent_mode, agent_quality, ddl_tool, patrol, private_entities, private_memory
from . import goal_dialogue, owner_tools
from .agent_registry import error
from .search_evidence import without_source_limits
from .personal_delivery import put, state

DRAFTS = "private_action_previews"
TTL = 300
CHOICES = dict(
    brief="report",
    detail="report",
    conclusion="reply",
    concise="reply",
    deep="depth",
    avoid="source",
    service="quiet",
    draft="quiet",
    undo="undo",
)
CONTROL = dict(pause="暂停", resume="恢复", retry="重试", cancel="取消", complete="结束", check="立即检查")
DECISION = re.compile(r"(确认|取消)操作\s+([a-f0-9]{16})")


# The outer instruction can deny authorization. A word inside a task title
# (e.g. a translation assignment) is not itself an instruction to the bot.
_REFUSAL = re.compile(
    r"不要|不必|不许|不准|请勿|禁止|不允许|不希望|不想|不需要|无需|无须|暂不|先不|先别|"
    r"^不用$|不用(?!$)|(?<![分识个性特判区类级差错])别(?![的人名处])"
)
_FRAME = re.compile(
    r"(?:^|[,。!?！？])(?:请|帮我|给我|麻烦你|先|仅|只){0,5}"
    r"(?:假如|假设|假使|如果我(?:说|想|让|要|叫|请)|举例|比如|讨论|只是问|"
    r"转述|引用|原话|(?:翻译|改写|演示|示例|例子)(?=[:：这那下给一下如何怎么「“])|这句话|[他她你]说|别人说|[说写][道着]?:|"
    r"[“‘「『\x60\"]|(?:怎么|如何)(?:才能|可以|设置|创建|操作))"
)
_ENGLISH_VETO = re.compile(
    r"\b(?:do\s+not|don['’]t|never|hypothetically|what\s+if|for\s+example|suppose)\b", re.I
)


def veto(text):
    raw = unicodedata.normalize("NFKC", text)
    raw = "".join(c for c in raw if unicodedata.category(c) != "Cf")
    compact = owner_tools._NO_NET.sub("", "".join(raw.split())).lstrip("，,。 ")
    instruction = without_source_limits(compact).strip(",")
    return not instruction or bool(
        _REFUSAL.search(instruction) or _FRAME.search(instruction) or _ENGLISH_VETO.search(raw)
    )


def receipt(text, *, pending=False):
    return dict(ok=True, receipt=text, pending=pending)


def _drafts(c, app):
    now = app.store.clock()
    return {
        k: v for k, v in state(c, DRAFTS, app.memory.scope, {}).items() if now < v["expires"] <= now + TTL
    }


def preview(turn, kind, params, summary):
    app = turn.app
    if len(summary) > 2600 or "[CQ:" in summary:
        raise ValueError("预览过长或包含不支持的格式，请缩短后重试。")
    with app.db.transaction() as c:
        policy = agent_mode.autonomous_policy(c, app.settings)
        if not policy["enabled"]:
            raise ValueError("自主工具已关闭。")
        drafts = _drafts(c, app)
        key = next((k for k, v in drafts.items() if v["mid"] == turn.mid), None)
        if not key:
            key = secrets.token_hex(8)
            drafts[key] = dict(
                mid=turn.mid,
                incoming=str(turn.req.message_id),
                kind=kind,
                params=params,
                expires=app.store.clock() + TTL,
                authorization=policy["revision"],
                revision=app.memory._options(c)["revision"],
                generation=agent_mode.current(c, app.settings)["revision"],
            )
            put(c, DRAFTS, app.memory.scope, drafts)
        elif drafts[key]["kind"] != kind or drafts[key]["params"] != params:
            raise ValueError("本条消息已生成其他预览，请重新核对。")
    return receipt(
        f"操作预览，尚未执行。\n{summary}\n五分钟内单独发送「确认操作 {key}」或「取消操作 {key}」。",
        pending=True,
    )


def consume(app, req, match):
    action, key = match.groups()
    with app.db.transaction() as c:
        drafts = _drafts(c, app)
        draft = drafts.get(key)
        if not draft or draft["incoming"] == str(req.message_id):
            return "未找到可确认的预览，可能已过期或已处理。"
        # Consume before crossing another service's transaction boundary. On an unknown
        # outcome the same approval can never cause an automatic second attempt.
        del drafts[key]
        put(c, DRAFTS, app.memory.scope, drafts)
        if action == "取消":
            return "已取消操作预览。"
        if (
            agent_mode.autonomous_policy(c, app.settings)
            != {"enabled": True, "revision": draft["authorization"]}
            or draft["revision"] != app.memory._options(c)["revision"]
            or draft["generation"] != agent_mode.current(c, app.settings)["revision"]
        ):
            return "权限或记忆已变化，请重新核对。"
    params, kind, mid = draft["params"], draft["kind"], draft["mid"]
    if kind == "switch_project":
        with app.db.transaction() as c:
            cfg = app.memory._options(c)
            if not cfg["memory"] or cfg["active"] != params["active"]:
                raise ValueError("当前私人项目已变化，请重新核对。")
            project = app.memory._project(c, params["project"])
            if project:
                row = c.execute(
                    "SELECT version FROM private_projects WHERE scope=? AND id=?", (app.memory.scope, project)
                ).fetchone()
                private_memory._require_version(row, params["version"])
            app.memory._activate(c, cfg, project, bool(project))
        return "已切换到" + params["name"] + "。"
    if kind == "file_save":
        from .agent_source_files import confirm_save

        return confirm_save(app, req, params)
    if kind == "ddl":
        return _apply_ddl(app, params, mid)
    if kind == "revise_task":
        from packages.agent.tasks import apply_revision

        return apply_revision(app, req, params, mid)
    if kind == "control":
        return _apply_control(app, req, params, mid)
    if kind == "memory":
        return _apply_memory(app, req, params, mid)
    if kind == "feedback":
        return _apply_feedback(app, params, mid)
    if kind == "patrol":
        fresh = patrol.validate(app.settings, app.db, params["rule"], app.store.clock())
        if fresh != params["validated"]:
            raise ValueError("来源或账户已变化，请重新预览。")
        return patrol.save(
            app.store, params["rule"], mid, epoch=app.memory.epoch(), project=params["project"]
        )
    raise ValueError("此操作已失效。")


def _ddl(app):
    if not app.db.get_state("features", "ddl", app.settings.ddl_enabled):
        raise ValueError("DDL 功能已关闭。")
    return app.router.reminders


async def list_ddl(turn, args):
    service = _ddl(turn.app)
    now = time.time()
    items = [
        dict(ddl_tool._format_row(row, service.tz, now), revision=row["revision"])
        for row in service.list(turn.req.user_id)
    ]
    return dict(ok=True, data=dict(items=items, total=len(items)))


async def manage_ddl(turn, args):
    from .chat import ConversationScope

    app, req = turn.app, turn.req
    service = _ddl(app)
    action = args["action"]
    if action == "create":
        # The model selects the tool. The existing DDL validator then compares the
        # actual title, date, clock and lead times against this owner message alone.
        tool = ddl_tool.DdlTool(
            app.router.chat,
            ConversationScope(req.bot_id, req.kind, req.target_id),
            user_id=req.user_id,
            owner_text=req.text,
            authorize=turn.allowed,
            message_id=req.message_id,
        )
        if set(args) - {"action", "title", "due_at", "remind_minutes"}:
            return error("新增提醒不使用现有提醒编号或版本。")
        # Only a fully matched command can write directly. A typed proposal
        # with valid parameters can always be *reviewed* by its owner.
        if "create" in tool._authorization().actions:
            result = tool.call(args, call_id=turn.mid)
            if result.get("ok"):
                return receipt(ddl_tool.format_ddl_receipt([result]))
            return result
        now = time.time()
        proposed = service._validate(args["title"], args["due_at"], args.get("remind_minutes"), now)
        if not ddl_tool.DdlTool._has_future_window(proposed["due_at"], proposed["remind_minutes"], now):
            return error("提醒时间已过，请重新核对。")
        if not turn.safe(proposed["title"]) or any(c in proposed["title"] for c in "\r\n"):
            return error("提醒标题含敏感信息或换行，请重新核对。")
        return preview(
            turn,
            "ddl",
            dict(action="create", **proposed),
            f"新增私人提醒 · {proposed['title']} · {service._format_time(proposed['due_at'])}"
            f" · 提前分钟 {proposed['remind_minutes']}",
        )
    rid = args["reminder_id"]
    if type(rid) is not int or rid <= 0:
        raise ValueError("请使用清单中的提醒编号。")
    row = service.get_active(req.user_id, rid)
    if not row or type(args["revision"]) is not int or row["revision"] != args["revision"]:
        raise ValueError("提醒已更新，请重新读取清单。")
    params = dict(action=action, reminder_id=rid, revision=row["revision"])
    verb = {"edit": "修改", "complete": "完成", "delete": "删除"}[action]
    summary = f"{verb} DDL #{rid} · {row['title']} · {service._format_time(row['due_at'])}"
    if action == "edit":
        if not (args.keys() & {"title", "due_at", "remind_minutes"}):
            raise ValueError("请指定要修改的字段。")
        now = time.time()
        params.update(
            service._validate(
                args.get("title", row["title"]),
                args.get("due_at", row["due_at"]),
                args.get("remind_minutes", json.loads(row["remind_minutes"])),
                now,
            )
        )
        if len(params["remind_minutes"]) > 10 or not ddl_tool.DdlTool._has_future_window(
            params["due_at"], params["remind_minutes"], now
        ):
            raise ValueError("请核对提前分钟和未来提醒时间。")
        summary += f"\n改为 {params['title']} · {service._format_time(params['due_at'])} · 提前分钟 {params['remind_minutes']}"
    elif set(args) - params.keys():
        raise ValueError("完成或删除只需要编号和版本。")
    return preview(turn, "ddl", params, summary)


def _apply_ddl(app, p, mid):
    service = _ddl(app)
    uid = app.settings.owner_qq
    if p["action"] == "create":
        if not ddl_tool.DdlTool._has_future_window(p["due_at"], p["remind_minutes"], time.time()):
            raise ValueError("提醒时间已过，请重新核对。")
        row, _ = service.create_with_snapshot(
            uid,
            p["title"],
            p["due_at"],
            p["remind_minutes"],
            require_feature=True,
            idempotency=(app.memory.scope, mid, "create:confirmed"),
        )
        return f"已新增 DDL #{row['id']} · {row['title']} · {service._format_time(row['due_at'])}"
    rid = p["reminder_id"]
    options = dict(
        expected_revision=p["revision"],
        require_feature=True,
        idempotency=(app.memory.scope, mid, p["action"] + ":" + str(rid)),
    )
    if p["action"] == "edit":
        if not ddl_tool.DdlTool._has_future_window(p["due_at"], p["remind_minutes"], time.time()):
            raise ValueError("提醒时间已过，请重新核对。")
        row, _ = service.edit_with_snapshot(uid, rid, p["title"], p["due_at"], p["remind_minutes"], **options)
    else:
        status = {"complete": "completed", "delete": "deleted"}[p["action"]]
        row, _ = service.finish_with_snapshot(uid, rid, status, **options)
    verb = {"edit": "已修改", "complete": "已完成", "delete": "已删除"}[p["action"]]
    return f"{verb} DDL #{rid} · {row['title']} · {service._format_time(row['due_at'])}"


async def memory(turn, args):
    app, req = turn.app, turn.req
    action = args["action"]
    if action in ("create", "edit"):
        value = args["text"].strip()
        if not value or value not in req.text:
            raise ValueError("记忆内容必须来自主人本条消息的原文。")
        private_memory._validate(app.settings, value, 600)
    if action == "create":
        # Preserve the original explicit-memory syntax as a narrow direct grant.
        grant = private_memory._EXPLICIT.fullmatch(req.text.strip())
        if grant and grant[1].strip() == value:
            return receipt(_apply_memory(app, req, dict(action=action, text=value), turn.mid))
        project = app.memory.project_id(req)
        if project is None:
            raise ValueError("项目归属不明确，请先指定项目。")
        return preview(
            turn,
            "memory",
            dict(action=action, text=value, project=project),
            f"保存私人记忆 · 项目 #{project or '通用'}\n{value}",
        )
    with closing(app.db.connect()) as c:
        row = c.execute(
            "SELECT text,version FROM private_memories WHERE scope=? AND id=?",
            (app.memory.scope, args["item"]),
        ).fetchone()
    private_memory._require_version(row, args["version"])
    params = dict(action=action, item=args["item"], version=row["version"])
    verb = {"edit": "修改", "forget": "忘记"}[action]
    summary = f"{verb}私人记忆 #{args['item']} · {row['text']}"
    if action == "edit":
        params["text"] = value
        summary += f"\n改为 {value}"
    return preview(turn, "memory", params, summary)


def _apply_memory(app, req, params, mid):
    mem = app.memory
    with app.db.transaction() as c:
        cfg = mem._options(c)
        if not cfg["memory"]:
            raise ValueError("私人记忆已暂停。")
        source = private_memory._stamp("agent", mid)
        if not mem._register(c, source):
            return "这条记忆请求已处理。"
        if params["action"] == "create" and "project" not in params:
            return private_entities.save_explicit(mem, c, req, cfg, params["text"], source)
        item = mem._record(c, **params, source=source)
        verb = {"create": "已记住", "edit": "已更正", "forget": "已忘记"}[params["action"]]
        return f"{verb}私人记忆 #{item}。"


async def feedback(turn, args):
    app, req = turn.app, turn.req
    choice = args["choice"]
    category = CHOICES[choice]
    summary = agent_quality.LABELS.get(choice, "撤销反馈")
    target = ""
    with closing(app.db.connect()) as c:
        if not agent_quality._enabled(c, app.settings):
            raise ValueError("反馈记录已暂停。")
        if choice == "undo":
            row = c.execute(
                "SELECT id,choice FROM agent_feedback WHERE bot=? AND owner=? AND removed=0 ORDER BY id DESC LIMIT 1",
                app.store.scope,
            ).fetchone()
            if not row:
                raise ValueError("暂无可以撤销的反馈。")
            target = row["id"]
            summary += f" #{target} · {agent_quality.LABELS[row['choice']]}"
        elif choice == "deep":
            target = agent_quality._depth(c, app.settings, req)
            if not target:
                raise ValueError("请引用需要纠正的近期私聊回复。")
            summary += f" · 回复 #{target}"
        elif choice == "avoid":
            url = args["url"]
            if not url or url not in req.text:
                raise ValueError("请在本条消息中指定公开网址。")
            target = agent_quality._origin(url)
            summary += " · " + url
    params = dict(category=category, choice=choice, target=str(target))
    return preview(turn, "feedback", params, summary)


def _apply_feedback(app, params, mid):
    with app.db.transaction() as c:
        if not agent_quality._enabled(c, app.settings):
            raise ValueError("反馈记录已暂停。")
        nonce = agent_quality._hash(mid)
        if c.execute(
            "SELECT 1 FROM agent_feedback WHERE bot=? AND owner=? AND nonce=?", (*app.store.scope, nonce)
        ).fetchone():
            return "这条反馈已处理。"
        if params["choice"] == "undo":
            row = c.execute(
                "SELECT * FROM agent_feedback WHERE bot=? AND owner=? AND id=? AND removed=0",
                (*app.store.scope, int(params["target"])),
            ).fetchone()
            if not row:
                raise ValueError("原反馈已经撤销或不存在。")
            agent_quality._undo(c, app.settings, app.memory, row)
        return agent_quality._save_choice(c, app, nonce, **params)


def task(app, identifier):
    if re.fullmatch(r"g[a-f0-9]{12}", identifier):
        item = app.goals.detail(identifier)
        return dict(kind="goal", title=item["spec"]["objective"], **item)
    if not re.fullmatch(r"[a-f0-9]{10}", identifier):
        raise ValueError("任务编号无效。")
    item = app.store.get(identifier)
    if not app.project_available(item["project_id"]):
        raise ValueError("任务项目已不可用。")
    return item


async def control(turn, args):
    app = turn.app
    item = task(app, args["id"])
    if type(args["version"]) is not int or args["version"] != item["version"]:
        raise ValueError("任务版本已变化，请重新查看。")
    action = args["action"]
    summary = f"{CONTROL[action]} #{item['id']} · 版本 {item['version']} · {item['title']}"
    if item["state"] == "awaiting" and action != "cancel":
        raise ValueError("此任务尚未启动，请核对原预览后由主人确认。")
    return preview(turn, "control", dict(args, state=item["state"], kind=item["kind"]), summary)


def _apply_control(app, req, p, mid):
    item = task(app, p["id"])
    if item["state"] != p["state"] or item["version"] != p["version"] or item["kind"] != p["kind"]:
        raise ValueError("任务已变化，请重新核对。")
    action = p["action"]
    is_goal = item["kind"] == "goal"
    if is_goal:
        response = app.goals.control(p["id"], p["version"], action)
    else:
        response = app.store.control(
            p["id"], "run_now" if action == "check" else action, p["version"], mid=mid
        )
    # Never re-submit when a scheduler or another owner operation raced the receipt.
    expected = {
        "pause": {"paused"},
        "cancel": {"cancelled"},
        "complete": {"done"},
        "resume": {"queued", "running"},
        "retry": {"queued", "running"},
        "check": {"queued", "running"},
    }
    try:
        actual = task(app, p["id"])
        version = response["version"] if is_goal else p["version"] + int(action != "check")
        if actual["version"] == version and actual["state"] in expected[action]:
            return goal_dialogue._summary(app, req, actual) if is_goal else response
    except (ValueError, PermissionError, KeyError):
        pass
    return f"#{p['id']} 的操作结果待核对，请查看当前状态。未自动重试。"
