"""Owner requests whose timing and targets must be resolved before any reader runs."""

from __future__ import annotations

from copy import copy
import re

from . import agent_mode, agent_public, patrol_dialogue, patrol_schedule as timing, workflow, workflow_private
from .agent_dialogue import CHANGE
from .private_hybrid import owner
from .personal_tools import GITHUB
from .profile_memory import ProfileError

SCHEDULED = object()
_ACTION = re.compile(
    "查|搜|找|看|读|检查|核对|分析|整理|总结|统计|计算|导出|汇总|对比|比较|监控|巡检|订阅|调研|研究|报告|跟踪|打开|提取"
)
_NEXT_DAY = re.compile(r"明早|明天|明晚|明日|后天|下(?:个)?(?:周|月|星期|礼拜)|今晚")
_UNSUPPORTED = re.compile(
    r"(?<![A-Za-z])(?:tomorrow|tonight|later|next\s+(?:week|month|day|[a-z]+day)|"
    r"(?:in|after)\s+\d+\s*(?:mins?|minutes?|hours?|hrs?|days?)|at\s+\d{1,2}(?::\d\d)?|"
    r"\d{1,2}(?::\d\d)?\s*[ap]\.?m\.?)(?![a-z])"
    r"|日后|改天|明日|下(?:个)?(?:星期|礼拜|月)|下周(?![一二三四五六日天])"
    r"|稍后|过一会儿?|晚点|待会儿?|以后再|过几天|过两天|等.{0,24}再|(?:后|结束|完成|空闲|有空)再"
    r"|(?:周|星期|礼拜)[一二三四五六日天1-7]\s*再",
    re.I,
)
_EN_ACTION = re.compile(
    r"(?<![A-Za-z])(?:search|inspect|find|check|read|generate|sort|group|summari[sz]e|deduplicate|export|process|send)(?![a-z])",
    re.I,
)
_TIME_ERROR = "请写明一个未来的北京时间，例如「明天上午九点」。没有立即执行或创建任务。"


def _masked(text):
    body = workflow_private.purpose_of(text) if workflow_private.MAIL.search(text) else text
    return agent_public.PUBLIC_URL.sub(lambda m: " " * len(m[0]), body)


def is_scheduled(text):
    body = _masked(text)
    # A time range after a read verb qualifies the requested reminders.
    # Require the entire utterance to be a query, so an extra delayed
    # instruction cannot be smuggled into the immediate path.
    if re.fullmatch(
        r"(?:请|麻烦|给我|帮我|现在|想|我|能不能|可以|先|\s)*(?:看看|看一下|查看|查询|查查|列出|查一下|查|核对)"
        r"(?:我|的|\s)*(?:下周|明天|后天|明日|下个月|下星期|下礼拜)(?:[一二三四五六日天])?"
        r"(?:我|的|都|有|哪些|什么|多少|几条|几个|\s)*(?:提醒|日程|待办|任务|DDL)(?:事项|安排|吗|呢|[？?。！!\s])*",
        body, re.I,
    ):
        return False
    if (
        CHANGE.fullmatch(body)
        or not (_ACTION.search(body) or workflow_private.TABLE_ACTION.search(body) or _EN_ACTION.search(body))
        or re.search(r"^(?:[/#]|暂停|取消|继续任务|恢复任务|删除|查看任务)", body)
    ):
        return False
    if re.match(
        r"^(?:那就|请|帮我|继续)*(?:跟踪|监控|追踪|订阅)(?:这个|刚才|上次|上述|第[一二三四五六七八九十0-9]+套|这份)",
        body,
    ):
        return False
    if (
        re.search("提醒我|叫我", body)
        and not patrol_dialogue.REPEAT.search(body)
        and not workflow_private.MAIL.search(text)
    ):
        return False
    if (
        patrol_dialogue.REPEAT.search(body)
        or _UNSUPPORTED.search(timing.DELAY.sub("", body))
        or timing.DELAY.search(body)
        or re.search("预约|定时|稍后执行|过一会儿?再", body)
    ):
        return True
    if _NEXT_DAY.search(body) and (
        workflow_private.MAIL.search(text)
        or re.search(r"(?:^|，|,)(?:请|帮我|在|给我|麻烦|从|\s)*(?:" + _NEXT_DAY.pattern + ")", body)
    ):
        return True
    # “查今天的新闻” is a query, not a delegation for a later time.
    for clock in timing.CLOCK.finditer(body):
        if timing.DATE.search(body) or re.match(r"\s*(?:再|才|执行|安排|开始|帮我)", body[clock.end() :]):
            return True
        if workflow_private.MAIL.search(text) or clock[1] or clock[3] or clock.start() <= 6:
            if not re.search(r"过去|昨天|之前|以来|一点(?:点|儿)?$", body):
                return True
    return False


def _once(text, now):
    body = _masked(text)
    if (
        (timing.CLOCK.search(body) and not timing.DATE.search(body))
        or len(timing.DATE.findall(body)) > 1
        or len(timing.CLOCK.findall(body)) > 1
        or (timing.DELAY.search(body) and (timing.CLOCK.search(body) or timing.DATE.search(body)))
        or len(timing.DELAY.findall(body)) > 1
    ):
        raise ValueError(_TIME_ERROR)
    due = timing.parse(body, now)["once"]
    if not due:
        raise ValueError(_TIME_ERROR)
    if re.search(r"稍后执行|过一会儿?再", body):
        raise ValueError(_TIME_ERROR)
    # Use offsets into a masked copy so a quoted subject or Gmail filter is never modified.
    for regex in (timing.DATE, timing.DELAY, timing.CLOCK):
        for m in regex.finditer(body):
            text = text[: m.start()] + " " * len(m[0]) + text[m.end() :]
    goal = re.sub(r"^(?:请|帮我|在|于|预约|定时执行|北京时间|[\s，,：:])+", "", text)
    return due, goal.strip()


def route(app, req):
    if not owner(app.settings, req) or not app.enabled() or not req.message_id:
        return
    text = req.text.strip()
    if CHANGE.fullmatch(text) or text.startswith(("#", "/")):
        return
    timed = is_scheduled(text)
    masked = _masked(text)
    mail = bool(workflow_private.MAIL.search(text))
    attachment = mail and bool(workflow_private.ATTACHMENT.search(masked))
    if not timed and not attachment and not workflow.MULTI.search(text):
        return
    if not agent_mode.enabled(app.settings, app.db) or not app.db.get_state(
        "features", "chat", app.settings.chat_enabled
    ):
        return "请先开启个人助手和聊天功能。没有执行定时委托。" if timed else None
    if (
        req.attachments
        or req.forward_ids
        or req.share_cards
        or req.document_files
        or req.has_nonchat_segments
    ):
        return "定时委托请单独发送文字条件，未读取资料。" if timed else None
    mid = "qq:" + str(req.message_id)
    if prior := app.store.receipt(mid):
        return prior
    if timed and mail and re.search("提醒我|叫我", masked) and attachment:
        return "请将提醒与邮件附件计算分开指定，未读取邮件。"
    if timed and _UNSUPPORTED.search(timing.DELAY.sub("", masked)):
        return _TIME_ERROR
    repeat = bool(patrol_dialogue.REPEAT.search(masked) or patrol_dialogue.WATCH.search(masked))
    if repeat:
        if attachment:
            return "周期邮件巡查仅支持摘要信息，不会下载附件。请单独指定一次读取或计算的时间。"
        if GITHUB.search(text) and "监控" in text and "最新发布" in text and not mail:
            # Keep the dedicated, confirmation-gated repository subscription path.
            return
        if timed and not patrol_dialogue.explicit(text):
            return _TIME_ERROR
        return SCHEDULED if timed else None
    if timed and (req.reply_message_id or req.quoted_text):
        return "定时任务请在本条明确指定来源，未读取旧资料。"
    if (
        timed
        and not attachment
        and not agent_public.PUBLIC_URL.search(text)
        and re.search("DDL|日程|待办|课表|考试安排|成绩|机器人|健康", masked, re.I)
    ):
        return SCHEDULED
    if mail and not attachment:
        return SCHEDULED if timed else None
    combinations = app.db.get_state("features", "workflow_combinations", True)
    try:
        work = copy(req)
        due = 0
        if timed:
            if patrol_dialogue.DENY.search(masked):
                return "没有执行或创建定时任务。"
            due, work.text = _once(text, app.store.clock())
        if attachment and (timed or workflow_private.TABLE_TYPE.search(masked)):
            if not combinations:
                return "多工具委托已关闭，未读取附件。"
            return (
                workflow_private.route(app, work, due=due, original=text)
                or "请明确说明 Gmail 搜索条件和本次要处理的附件，未执行。"
            )
        if not workflow.eligible(work) or work.reply_message_id or work.quoted_text:
            return SCHEDULED if timed else None
        grants = workflow.public_steps(work.text, app.settings)
        if len(grants) > 1 and all(g.key in ("read", "github", "papers", "search") for g in grants):
            if not combinations and (timed or len({g.key for g in grants}) > 1):
                return "多工具委托已关闭，未执行资料检索。"
            return workflow.create(app, work, mid, due=due, original=text)
        if timed:
            return SCHEDULED if patrol_dialogue.explicit(text) else _TIME_ERROR
    except (ProfileError, ValueError) as exc:
        return (
            str(exc)[:160] if isinstance(exc, ProfileError) or type(exc) is ValueError else "请检查委托范围。"
        )
