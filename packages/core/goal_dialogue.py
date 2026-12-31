"""Owner private goal proposals and explicit, versioned approvals."""

from __future__ import annotations

import calendar
from contextlib import closing
from datetime import datetime, timedelta
import re

from . import agent_mode, goal_delivery, goal_intent, goal_store, patrol, patrol_dialogue, patrol_run
from . import patrol_schedule as timing
from .agent_metrics import PREVIEW, ZONE
from .agent_research import decode_object
from .agent_schedule import NUM, number
from .agent_store import Stale, offline, packed
from .gpt_recovery import GPTFailure
from .llm_errors import LLMUnavailable
from .personal_delivery import route
from .personal_tools import GITHUB, LINK
from .patrol_timing import MAIL_OPERATOR, MAIL_QUERY, MAIL_SUBJECT, mask_mail
from .private_hybrid import clean, owner

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_goal_replies(
 bot INTEGER, owner INTEGER, mid TEXT, goal TEXT REFERENCES agent_goals(id) ON DELETE CASCADE,
 version INTEGER, expires REAL, PRIMARY KEY(bot, owner, mid));
"""
_PERIOD = rf"(?:接下来|未来|在)?(?:{NUM}个?(?:天|周|星期|月)|这个月|本月|这学期|本学期)"
_PREFIX = re.compile(
    rf"^(?:请|麻烦|帮我|给我|替我|你|\s)*(?:"
    rf"(?:{_PERIOD}[，,\s]*(?:请|帮我|给我|替我)?)?(?:持续|长期)(?:关注|跟进|追踪|跟踪|留意)|"
    rf"{_PERIOD}[，,\s]*(?:请|帮我|给我|替我)?(?:关注|跟进|追踪|跟踪|留意)|"
    r"(?:新建|创建|设立)长期目标|#目标|长期目标(?=[:：])|跟进(?=这个项目[，,].*定期))"
    r"[：:\s]*"
)
_DENY = re.compile(
    r"示例|例子|演示|如何|怎么|假如|假设|不要|别(?:再|去|查|看|读|用|执行)|禁止|请勿|"
    r"无需|不准|不许|不用|不需要|附件|自动选课|抢课|报名|发送邮件|发邮件|提交表单|代选|群发|"
    r"转发到|发到群|自动回复|删除邮件|成绩单?|学号|账号密码|[?？]"
)
_ACTIONS = {
    "确认": "approve",
    "暂停": "pause",
    "恢复": "resume",
    "继续": "resume",
    "取消": "cancel",
    "结束": "complete",
    "立即检查": "check",
    "检查": "check",
    "查看": "view",
}
_CONTROL = re.compile(
    r"(" + "|".join(_ACTIONS) + r")(?:长期)?目标\s*#?(g[a-f0-9]{12})(?:\s+(?:版本\s*)?(\d{1,8}))?"
)
_LIST = re.compile(r"(?:查看|列出|我的|看看)?(?:长期目标|#目标)(?:列表|有哪些|状态)?[？?]?")
_STATES = dict(
    awaiting="待确认",
    queued="已排队",
    running="运行中",
    paused="已暂停",
    cancelled="已取消",
    done="已结束",
    expired="已到期",
)


def _enabled(app):
    s = app.settings
    with closing(app.db.connect()) as c:
        return bool(
            route(c, s)
            and app.enabled()
            and app.db.get_state("features", "chat", s.chat_enabled)
            and agent_mode.enabled(s, app.db)
            and goal_store.settings(c, s)["enabled"]
        )


def _period(text, now):
    base = datetime.fromtimestamp(now, ZONE)
    end = now + 30 * 86400
    date = re.search(
        r"(?:持续到|跟进到|直到|截至|截止到|有效期至|到期日)\s*(" + timing.DATE.pattern + ")", text
    )
    if date:
        day = timing._date(timing.DATE.fullmatch(date[1]), base)
        clock = timing.CLOCK.match(text, date.end())
        hm = timing._clock(clock, text) if clock else "23:59"
        end = day.replace(hour=int(hm[:2]), minute=int(hm[3:]), second=0, microsecond=0).timestamp()
    elif re.search("这个月|本月", text):
        last = base.replace(
            day=calendar.monthrange(base.year, base.month)[1], hour=0, minute=0, second=0, microsecond=0
        )
        end = (last + timedelta(days=1)).timestamp()
    elif m := re.search(rf"(?<!每)(?<!每隔)({NUM})个?(天|周|星期|月)(?!\d|[份日号])", text):
        n = number(m[1])
        if m[2] == "月":
            if not 1 <= n <= 12:
                raise ValueError("请指定一年内的有效期。")
            yr, mo = divmod(base.month - 1 + n, 12)
            last = calendar.monthrange(base.year + yr, mo + 1)[1]
            end = base.replace(year=base.year + yr, month=mo + 1, day=min(last, base.day)).timestamp()
        else:
            end = now + n * (1 if m[2] == "天" else 7) * 86400
    intervals = [timing._minutes(m) for m in timing.INTERVAL.finditer(text)]
    normal = intervals[0] if intervals else 360
    fast = intervals[1] if len(intervals) > 1 else min(60, normal)
    if len(intervals) > 2 or re.search("每周|每天.{0,4}点|工作日|每月", text):
        raise ValueError("请在长期目标中指定常规和临近截止的检查间隔，固定时刻可使用定时任务。")
    return dict(starts=now, ends=end, normal_minutes=normal, fast_minutes=fast)


def _mail(text, intent):
    queries = MAIL_QUERY.findall(text)
    operators = MAIL_OPERATOR.findall(text)
    subject = MAIL_SUBJECT.search(text)
    if len(queries) > 1:
        raise ValueError("请在管理页分别确认各个邮箱条件。")
    if queries:
        return queries[0].strip()
    if operators:
        return " ".join(operators)
    if subject:
        return "subject:" + subject[1]
    if not re.search("来自|发件人|主题|包含|筛选|@", intent) and (
        topic := re.search("选课|补选|退课", intent)
    ):
        return "subject:" + topic[0]
    raise ValueError("请指定收件箱筛选条件，例如「Gmail: subject:选课」，只读取命中邮件的正文。")


def _sources(app, req, intent):
    text = req.text.strip()
    sources = []
    for target, pattern in (
        ("notice", "教务(?:系统|通知|公告|网)|教学通知|(?<![a-z])HUB(?![a-z])"),
        ("exam", "考试安排|考试时间"),
        ("timetable", "课表|调课|课程调整"),
    ):
        if (
            target == "notice"
            and re.search("考试安排|考试时间|课表|调课|课程调整", intent)
            and not re.search("选课|通知|公告|补选|退课", intent)
        ):
            # HUB names the system, not an additional grant to read notices.
            continue
        if re.search(pattern, intent, re.I):
            sources.append(patrol_dialogue.target_site(app, target))
    if re.search("Gmail|邮件|邮箱", intent, re.I):
        sources.append(dict(kind="gmail", target=_mail(text, intent)))
    if not any(x["kind"] == "gmail" or x["target"] == "notice" for x in sources) and re.search(
        "选课|补选|退课|考试通知", intent
    ):
        sources.append(patrol_dialogue.target_site(app, "notice"))
    if re.search(r"DDL|已有提醒|待办|日程|提醒我|别让我错过截止|截止.{0,6}提醒", intent, re.I):
        sources.append(dict(kind="ddl", target=""))
    if re.search(r"(?:机器人|服务|GPT|bot|容器).{0,10}(?:状态|健康|异常|积压)", intent, re.I):
        sources.append(dict(kind="health", target=""))
    if re.search(r"这个项目|私人知识库|项目资料|项目\s*#", intent):
        match = re.search(r"项目\s*#(\d{1,18})", intent)
        project = int(match[1]) if match else app.memory.project_id(req)
        word = re.search(r"[「“\"]([^」”\"]{1,120})[」”\"]|(新进展|未解决问题)", intent)
        if not project or not word:
            raise ValueError("请指定私人项目和引号内的检索词。")
        sources.append(dict(kind="project", target=str(project), keyword=word[1] or word[2]))
    public = mask_mail(text)
    for repo in GITHUB.findall(public):
        sources.append(
            dict(
                kind="github",
                target=repo.removesuffix(".git"),
                event="commit" if "提交" in intent else "release",
            )
        )
    for url in patrol_dialogue.urls(public):
        if not GITHUB.search(url):
            sources.append(dict(kind="web", target=url))
    if not sources and re.search(r"公开|开源|llama\.cpp|arXiv|论文", intent, re.I):
        term = _PREFIX.sub("", intent).strip(" ，,。；;")
        sources.append(dict(kind="papers" if re.search("论文|arXiv", term, re.I) else "search", target=term))
    if not sources or any(src["kind"] not in goal_store.KINDS for src in sources):
        raise ValueError("请在「个人助手 → 长期目标」选择具体的可用来源并核对授权。")
    return sources


async def _refine(app, intent, params):
    """GPT can order owner-specified reads and quote a completion condition, never add grants."""
    sources = params["sources"]
    llm = getattr(app.router.chat, "gpt_llm", None)
    text = clean(intent, app.settings, limit=1000, for_model=True)
    if not text or not getattr(llm, "configured", False) or (len(sources) < 2 and len(text) < 80):
        return
    if not app.db.get_state("features", "gpt", app.settings.chatgpt_chat_enabled):
        return
    prompt = (
        "为长期目标安排只读核对顺序。仅返回 JSON，order 必须是所有给定编号的排列，编号从零开始。"
        'condition 摘录主人原话中明确的完成条件，没有则为空，例如 {"order":[0,1],"condition":""}。'
        "不允许添加账号、来源、网址、参数、外部写操作。"
    )
    content = packed(
        dict(objective=text, tools=[dict(index=i, kind=v["kind"]) for i, v in enumerate(sources)])
    )
    token = PREVIEW.set(True)
    try:
        with app.metrics.track("agent"):
            result = await patrol_run.model(app, lambda: _enabled(app))(prompt, content)
        data = decode_object(result.get("content", ""))
    except TimeoutError:
        raise ValueError("模型请求超时，状态待核对。本次没有创建长期目标。") from None
    except GPTFailure as exc:
        if exc.uncertain:
            raise ValueError("模型请求状态不明，请先核对。本次没有创建长期目标。") from None
        return
    except (ValueError, TypeError, AttributeError, LLMUnavailable):
        return
    finally:
        PREVIEW.reset(token)
    order, condition = data.get("order"), data.get("condition")
    if (
        set(data) == {"order", "condition"}
        and isinstance(order, list)
        and all(type(i) is int for i in order)
        and sorted(order) == list(range(len(sources)))
        and isinstance(condition, str)
        and len(condition) <= 200
        and condition in text
    ):
        params["sources"] = [sources[i] for i in order]
        if condition.strip():
            params["condition"] = condition.strip()


async def _propose(app, req, intent):
    text = req.text.strip()
    if (
        len(text) > 1000
        or not clean(text, app.settings, limit=1000)
        or _DENY.search(intent)
        or offline(intent)
    ):
        raise ValueError("请明确只读目标，移除敏感信息和外部操作。未创建长期目标。")
    params = dict(
        objective=text,
        condition="持续核对变化并跟进至目标到期",
        sources=_sources(app, req, intent),
        links=[],
        **_period(intent, app.goals.clock()),
    )
    # Verify every source locally before requesting planning. Check the binding again at creation.
    app.goals.preview(params)
    await _refine(app, intent, params)
    if not _enabled(app):
        raise Stale
    return app.goals.create(params, "qq:" + str(req.message_id))


def _scope(src):
    kind, target = src["kind"], src["target"]
    if kind == "site":
        return patrol.SITES[target] + " · 教务账号尾号 " + src["account"][-5:]
    if kind == "gmail":
        return (
            "Gmail 账号标识尾号 "
            + src["mailbox"][-5:]
            + " · 收件箱 "
            + target
            + "，只读命中邮件正文，不下载附件"
        )
    if kind == "ddl":
        return "私人 DDL · 核对在办提醒，新增或修改须单独确认"
    if kind == "project":
        return f"私人项目 #{target} · 检索词 {src['keyword']}"
    return " · ".join(
        filter(None, [patrol.NAMES[kind], target, src.get("event"), src.get("path"), src.get("keyword")])
    )


def _summary(app, req, g):
    from packages.agent.goal_screen import LABELS

    gid, version = g["id"], g["version"]
    with closing(app.db.connect()) as c:
        scope = app.goals.get(c, gid, version)["spec"]
    lines = [
        f"长期目标 #{gid} · 版本 {version} · {_STATES[g['state']]}",
        scope["objective"],
        "完成条件 · " + scope["condition"],
        *([LABELS[scope["screening"]]] if scope.get("screening") in LABELS else []),
        "北京时间 " + timing.stamp(scope["starts"]) + " 至 " + timing.stamp(scope["ends"]) + "，到期停止。",
        (f"每 {scope['normal_minutes']} 分钟检查。"
         if scope["fast_minutes"] == scope["normal_minutes"]
         else f"每 {scope['normal_minutes']} 分钟检查，截止前 48 小时每 {scope['fast_minutes']} 分钟检查。"),
        "仅允许以下只读来源",
        *["• " + _scope(src) for src in scope["sources"]],
    ]
    if g["state"] == "awaiting":
        if scope.get("links") or len("\n".join(lines)) > 2900:
            lines.append("请在管理页核对全部授权和关联任务后确认。")
        else:
            lines.append(f"引用本条回复“确认”，或发送「确认目标 {gid} {version}」后启动。")
            req._goal_approval = (gid, version, "\n".join(lines))
    else:
        lines.extend(filter(None, [g.get("progress"), g.get("reason"), g.get("next_plan")]))
        if g.get("next_at"):
            lines.append("下次检查 · " + timing.stamp(g["next_at"]))
    return "\n".join(lines)


def confirm(app, req, result):
    from . import task_followup

    task_followup.confirm(app, req, result)
    ref = getattr(req, "_goal_approval", None)
    if (
        not ref
        or not owner(app.settings, req)
        or result.state != "sent"
        or not result.receipts
        or result.text != ref[2]
        or not _enabled(app)
    ):
        return
    with app.db.transaction() as c:
        now = app.goals.clock()
        c.execute("DELETE FROM agent_goal_replies WHERE expires<=?", (now,))
        for mid in result.receipts:
            if re.fullmatch(r"-?[1-9][0-9]*", str(mid)):
                c.execute(
                    """INSERT INTO agent_goal_replies VALUES(?,?,?,?,?,?)
                ON CONFLICT(bot,owner,mid) DO UPDATE SET expires=0 WHERE goal!=excluded.goal OR version!=excluded.version""",
                    (req.bot_id, req.user_id, str(mid), ref[0], ref[1], now + 86400),
                )


def _quoted(app, req, text):
    mid = str(req.reply_message_id)
    with closing(app.db.connect()) as c:
        c.execute("BEGIN")
        draft = goal_delivery.quoted(c, app.settings, mid)
        approval = c.execute(
            """SELECT goal,version,expires FROM agent_goal_replies
        WHERE bot=? AND owner=? AND mid=?""",
            (req.bot_id, req.user_id, mid),
        ).fetchone()
        if approval and c.execute("SELECT 1 FROM personal_receipts WHERE mid=?", (mid,)).fetchone():
            raise ValueError("引用消息不唯一，请在管理页核对。")
    if draft and text in ("确认", "忽略"):
        return app.goals.decide(*draft, "confirm" if text == "确认" else "ignore")
    if approval and text in ("确认", "确认启动"):
        if approval["expires"] <= app.goals.clock():
            raise ValueError("目标确认已过期，请在管理页核对。")
        return _summary(app, req, app.goals.control(approval["goal"], approval["version"], "approve"))


async def handle(app, req):
    if (
        not owner(app.settings, req)
        or not req.message_id
        or req.has_nonchat_segments
        or req.attachments
        or req.document_files
        or req.forward_ids
        or req.share_cards
        or req.has_quoted_share_card
    ):
        return
    from . import task_followup

    try:
        if response := task_followup.handle(app, req):
            return response
    except ValueError as exc:
        return str(exc)[:220]
    text = req.text.strip()
    quote = req.reply_message_id and text in ("确认", "确认启动", "忽略")
    action = _CONTROL.fullmatch(text)
    listing = _LIST.fullmatch(text)
    watch = goal_intent.wants_tracking(text)
    capability = goal_intent.capability_question(text)
    if not (quote or action or listing or _PREFIX.match(text) or watch or capability):
        return
    if not _enabled(app):
        if (
            watch
            and not _PREFIX.match(text)
            and not (req.reply_message_id or goal_intent.conditional(text))
        ):
            return None
        return None if quote else "长期目标或多步执行已关闭，未执行。"
    try:
        if quote:
            return _quoted(app, req, text)
        if capability:
            return "可以持续追踪、定时巡查，有符合条件的新消息时主动私聊你。告诉我追踪主题和筛选条件，我会先生成待确认计划。已安排的可发「查看长期目标」核对。"
        if watch:
            matched, params = goal_intent.reference(app, req)
            if matched:
                if not params:
                    return goal_intent.clarify(text)
                now = app.goals.clock()
                schedule = re.sub(r"\s+", "", text)
                bounds = _period(schedule, now)
                if len(timing.INTERVAL.findall(schedule)) < 2:
                    bounds["fast_minutes"] = bounds["normal_minutes"]
                params.update(bounds)
                # Repeated corrections must show the actual state, not create another watcher.
                for goal in app.goals.overview()["goals"]:
                    rule = goal["spec"]
                    if (
                        goal["state"] in {"queued", "running", "awaiting", "paused"}
                        and rule["ends"] > now
                        and (goal["state"] != "awaiting" or now - goal["updated"] < 86400)
                        and rule["sources"] == params["sources"]
                        and rule["objective"] == params["objective"]
                        and rule["normal_minutes"] == params["normal_minutes"]
                        and rule["fast_minutes"] == params["fast_minutes"]
                        and not re.search(_PERIOD, text)
                    ):
                        return _summary(app, req, goal)
                g = app.goals.create(params, "qq:" + str(req.message_id))
                return _summary(app, req, g)
            if not _PREFIX.match(text):
                return None
        if req.reply_message_id or req.quoted_text:
            return "请单独发送目标要求，引用内容不会授予权限。"
        if action:
            verb, gid, version = action.groups()
            if verb == "查看":
                return _summary(app, req, app.goals.detail(gid))
            if verb == "确认" and not version:
                return "请同时指定目标编号和当前版本，或引用待确认的完整计划回复“确认”。"
            version = int(version) if version else app.goals.detail(gid)["version"]
            return _summary(app, req, app.goals.control(gid, version, _ACTIONS[verb]))
        if listing:
            rows = app.goals.overview()["goals"]
            return (
                "\n".join(
                    f"#{g['id']} {_STATES[g['state']]} · {g['spec']['objective'][:60]}" for g in rows[:10]
                )
                or "还没有长期目标。"
            )
        intent = LINK.sub("", mask_mail(text))
        with closing(app.db.connect()) as c:
            prior = c.execute(
                "SELECT goal FROM agent_goal_commands WHERE bot=? AND owner=? AND mid=?",
                (req.bot_id, req.user_id, "qq:" + str(req.message_id)),
            ).fetchone()
        g = app.goals.detail(prior[0]) if prior else await _propose(app, req, intent)
        return _summary(app, req, g)
    except (ValueError, PermissionError) as exc:
        return str(exc)[:220]
    except Stale:
        return "授权已变化，请重新核对长期目标。"
