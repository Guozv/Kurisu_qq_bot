"""Route explicit owner requests before chat, DDL writes or generic research."""

from __future__ import annotations

import asyncio
import json
import re
import time
from contextlib import closing

from . import site_reader, agent_mode, patrol, patrol_public, patrol_run, patrol_schedule as timing
from .agent_metrics import PREVIEW
from .agent_research import decode_object
from .agent_store import offline, packed, Stale
from .link_reader import LinkReadUnavailable
from .personal_tools import LINK, GITHUB
from .patrol_timing import MAIL_QUERY, MAIL_SUBJECT, MAIL_OPERATOR, mask_mail
from .private_hybrid import clean
from .personal_delivery import put, state

REPEAT = re.compile(
    r"每(?:个?工作日|个?礼拜|天|日|早|晚|隔|半|周|星期|月|年|个?小时|\d|[一二两三四五六七八九十])|工作日|定时|定期"
)
WATCH = re.compile(
    "盯着|盯一下|关注|巡查|巡检|监控|跟踪|追踪|订阅|有.{0,20}(?:变化|更新|通知|公告).{0,10}(?:提醒|告诉|通知)"
)
DENY = re.compile(
    r"^(?:怎么|如何|是否|如果|假如|比如|能不能|取消|暂停|停止|删除|修改)|(?:不要|别|不能|不需要|不必|请勿|禁止|不用|先不|例子|示例|演示|如何设置|不要实际|可不可以)|(?:下单|报名|自动选课|抢课|发邮件|群发|发送到群|提交表单|自动回复)"
)
SCHOOL = {
    "notice": "教务通知|教学通知|HUB通知",
    "timetable": "课表|调课",
    "exam": "考试安排|考试时间",
    "grade": "成绩",
    "credit": "学分",
}
QUERY = re.compile(
    r"^(?:请|给我|麻烦|帮我|你|去|再|\s)*(?:上网|联网|查网页|搜网页|查一下网页|在网上|网上搜|网上查|搜一下|搜索一下|查查最近|查查最新|查一下最新|查一下最近|读一下这个网页)"
)
FOLLOW = re.compile(
    r"^(?:请|帮我|再|打开|查看|读一下|详细看看|看看|读|看下|\s)*(?:第([一二三四五六七八1-8])(?:个|条|篇|份)|这个网页|上一个网页)(?:链接|网页|原文|看看|说了什么|展开讲讲|呢|吧|[?？。\s])*$"
)
URL_ACTION = re.compile("打开|查|看看|阅读|读一下|讲了什么|说了什么|总结|概括|是什么|分析")
PUBLIC = "https://ugs.hust.edu.cn/tzgg.htm"


def target_site(app, target):
    rows = [
        x for x in patrol.accounts(app.settings, app.db) if x["status"] == "active" and target in x["targets"]
    ]
    if len(rows) != 1:
        raise ValueError("请在「个人助手 → 网站与账号」登录或选择唯一的" + patrol.SITES[target] + "授权。")
    return dict(kind="site", account=rows[0]["account"], target=target)


def explicit(text):
    text = mask_mail(text)
    if DENY.search(text) or offline(text):
        return False
    body = LINK.sub("", text).strip()
    if re.search("^(?:查看|列出|我的).{0,4}(?:监控|巡查|定时)任务", body):
        return False
    command = r"(?:监控|巡查|巡检|跟踪|追踪|订阅|盯着|盯一下|关注|检查|查询|查看|查一下|查查|查找|查|对比|比较|分析|搜|汇总|整理|看看|调研|总结|提醒我|叫我|通知我|发给我|给我发)"
    prefix = r"^(?:麻烦|请|你|帮我|给我|替我|在|从|持续|定时|定期|后台|\s)*"
    if REPEAT.search(body):
        return bool(
            re.match(prefix + r"(?:每|工作日|定时|定期|" + command + r")", body) and re.search(command, body)
        )
    if WATCH.search(body) and re.match(prefix + command, body):
        return True
    if re.search("提醒我|告诉我记得|叫我", body):
        return False
    # An incidental date in a conversation never grants an autonomous one-shot search.
    when = timing.DELAY.search(body)
    if not when and timing.DATE.search(body):
        when = timing.CLOCK.search(body)
    return bool(
        when and re.match(r"[\s，,]*(?:请|你|再|帮我|给我|替我|去|\s)*" + command, body[when.end() :])
    )


def urls(text):
    return list(dict.fromkeys(u.rstrip(",;.") for u in LINK.findall(text)))


async def plan(app, text, *, allowed):
    if (
        not isinstance(text, str)
        or len(text) > 800
        or not clean(text, app.settings, limit=800)
        or not explicit(text)
    ):
        raise ValueError("请说明只读目标和执行时间，例如「每天八点汇总今天的课表」。")
    now = app.store.clock()
    masked = mask_mail(text)
    addr = urls(masked)
    intent = LINK.sub("", masked)
    sources = []
    watch = bool(WATCH.search(intent) or re.search("有.{0,12}才|变化时|只在|异常时", intent))
    if not re.search("汇总|整理|报告|总结|每次都|定时发", intent) and re.search(
        "有没有更新|是否更新|成绩|学分|运行状态|有变化|有更新|异常|新邮件|最新发布", intent
    ):
        watch = True
    mode = "watch" if watch else "report"
    if (
        re.search("提醒我|叫我", intent)
        and not watch
        and not re.search("检查|查询|汇总|收集|搜索|查一下", intent)
    ):
        if addr:
            raise ValueError("请明确是提醒还是巡查网页。")
        mode = "remind"
    condition = ""
    if mode != "remind":
        repos = list(GITHUB.finditer(masked))
        for repo in repos:
            event = next(
                (
                    v
                    for k, v in [
                        ("提交", "commit"),
                        ("标签|tag", "tag"),
                        ("大版本", "major"),
                        ("不兼容", "breaking"),
                    ]
                    if re.search(k, intent, re.I)
                ),
                "release",
            )
            sources.append(dict(kind="github", target=repo[1].removesuffix(".git"), event=event))
        sources.extend(
            dict(kind="web", target=u)
            for u in addr
            if not any("github.com/" + repo[1] in u for repo in repos)
        )
        if re.search("学校教务网|本科生院|华科教务网|华中科技大学教务网", intent) and not addr:
            sources.append(dict(kind="web", target=PUBLIC))
        if re.search("DDL|待办|日程|截止事项", intent, re.I):
            sources.append(dict(kind="ddl", target=""))
        if re.search("(机器人|服务|GPT|bot|容器).{0,12}(健康|运行|状态|积压|异常|连接|网络)", intent, re.I):
            only_bad = re.search(
                r"异常(?:时|了|才|再|就|提醒|通知|告诉|发)|(?:只有|只在|只报|仅在|只提醒|仅提醒|只通知|仅通知).{0,6}异常",
                intent,
            ) and not re.search("恢复(?:时|也|和|都|均)|异常和恢复", intent)
            sources.append(dict(kind="health", target="abnormal" if only_bad else ""))
        if re.search("Gmail|邮箱|邮件", intent, re.I):
            if "附件" in intent:
                raise ValueError("定时邮件查询只读标题、时间和发件人。")
            match = MAIL_QUERY.search(text)
            subject = MAIL_SUBJECT.search(text)
            operators = MAIL_OPERATOR.findall(text)
            query = (
                match[1].strip()
                if match
                else 'in:inbox subject:"' + subject[1] + '"'
                if subject
                else " ".join(operators)
                if operators
                else "in:inbox"
            )
            if query.count('"') % 2 or any(
                query.count(a) != query.count(b) for a, b in (("“", "”"), ("「", "」"), ("‘", "’"))
            ):
                raise ValueError("请补全 Gmail 筛选条件的引号。")
            sources.append(dict(kind="gmail", target=query))
            if (
                not match
                and not subject
                and not operators
                and re.search("有关|关于|主题|来自|包含|发件人", intent)
            ):
                raise ValueError("请在 Gmail 后用冒号给出筛选条件，例如「每小时巡查 Gmail: subject:选课」。")
        for key, token in SCHOOL.items():
            if re.search(token, intent, re.I) and (
                not sources or re.search("我的|个人|登录|HUB|课表|成绩|学分|考试安排", intent, re.I)
            ):
                sources.append(target_site(app, key))
        if (
            watch
            and not re.search("成绩|学分", intent)
            and any(src["kind"] not in ("ddl", "health", "gmail") for src in sources)
        ):
            condition = intent.strip()[:350]
        if not sources:
            if re.search(
                r"我的|私人|邮件|文件|附件|账号|群聊|刚才|这个|上一个|隐私|@|电话|家人|同学|密码|内网", intent
            ):
                raise ValueError("请提供具体网址或独立的公开关键词。")
            ask = patrol_run.model(app, allowed)
            prompt = (
                '把公开只读任务解析为 JSON {"kind":"papers或search或official","target":"原话中的连续公开关键词","condition":"匹配条件"}。'
                "去掉时间、动作和私人信息。论文选papers，需查明官方网站栏目选official，禁止生成网址。"
            )
            result = decode_object((await ask(prompt, intent))["content"])
            target = result.get("target")
            if type(target) is not str or target not in intent or len(target) < 2:
                raise ValueError("请明确可公开搜索的关键词。")
            kind = result.get("kind")
            if kind == "official":
                found = await patrol_public.candidates(app, target, allowed=allowed, ask=ask)
                if not found:
                    raise ValueError("未定位到可核验官网，请提供栏目网址。")
                sources = [dict(kind="web", target=f["url"]) for f in found[:3]]
            elif kind in ("papers", "search"):
                sources = [dict(kind=kind, target=target)]
            else:
                raise ValueError("请指定公开来源。")
            condition = result.get("condition", "")
    default = min((patrol.DEFAULT[src["kind"]] for src in sources), default=30)
    schedule = timing.parse(text, now, default)
    for source in sources:
        if source["kind"] == "ddl":
            source["target"] = timing.ddl_target(masked, now, schedule)
    if schedule["once"]:
        mode = "report" if mode != "remind" else mode
    if (
        mode == "remind"
        and not re.search("每天|每周|星期|工作日|每月|每日|每隔|每.{0,5}(小时|分钟|天)|礼拜", text)
        and not schedule["once"]
    ):
        raise ValueError("请提供提醒时间。")
    return patrol.validate(
        app.settings,
        app.db,
        dict(
            title=text,
            mode=mode,
            sources=sources,
            condition=condition,
            schedule=schedule,
            immediate=bool(re.search("立即|立刻|马上|随时|第一时间", intent)),
        ),
        now,
    )


async def query(app, question, targets, *, allowed):
    async with asyncio.timeout(260):
        return await patrol_public.query(
            app, question, targets, allowed=allowed, ask=patrol_run.model(app, allowed)
        )


def confirm(app, req, result):
    if not result.receipts or req.kind != "private" or req.user_id != app.settings.owner_qq:
        return
    if not hasattr(req, "_patrol_refs"):
        if app.db.get_state("patrol_reference", app.memory.scope, {}):
            with app.db.transaction() as c:
                c.execute(
                    "DELETE FROM state WHERE namespace='patrol_reference' AND key=?", (app.memory.scope,)
                )
        return
    with app.db.transaction() as c:
        put(
            c,
            "patrol_reference",
            app.memory.scope,
            dict(
                at=time.time(),
                mids=list(map(str, result.receipts)),
                urls=req._patrol_refs,
                epoch=app.memory.epoch(),
                project=app.memory.project_id(req),
            ),
        )


def reference(app, req, match):
    with closing(app.db.connect()) as c:
        last = state(c, "patrol_reference", app.memory.scope, {})
    if (
        last.get("at", 0) < time.time() - 1800
        or last.get("epoch") != app.memory.epoch()
        or last.get("project") != app.memory.project_id(req)
        or req.reply_message_id
        and str(req.reply_message_id) not in last.get("mids", [])
    ):
        return []
    i = timing.number(match[1]) if match[1] else 1
    return last["urls"][i - 1 : i]


async def handle(app, req, mid):
    if (
        req.attachments
        or req.forward_ids
        or req.share_cards
        or req.document_files
        or not agent_mode.enabled(app.settings, app.db)
    ):
        return
    text = req.text.strip()
    if not text or offline(text) or DENY.search(mask_mail(text)):
        return
    if re.fullmatch(
        r"(?:查看|列出|我的|看看|有哪些)?(?:巡查|定时|监控)(?:任务)?(?:列表|有哪些|状态)?[？?]?", text
    ) and text not in ("巡查", "监控", "定时"):
        from .agent_store import LABELS

        with closing(app.db.connect()) as c:
            rows = c.execute(
                "SELECT id,title,state,next_at FROM agent_jobs WHERE bot=? AND owner=? AND kind='patrol' AND state NOT IN ('cancelled','done') ORDER BY updated DESC LIMIT 12",
                app.store.scope,
            )
            return (
                "\n".join(
                    f"#{r['id']} {LABELS[r['state']]} {r['title'][:60]}"
                    + (" · " + timing.stamp(r["next_at"]) if r["state"] == "queued" else "")
                    for r in rows
                )
                or "当前没有巡查或定时任务。"
            )
    if re.search("^(?:跟踪|监控|追踪|订阅)(?:这个|刚才|这份)", text) and req.reply_message_id:
        return
    # Keep ordinary DDL operations, explicit file commands and project actions on their original path.
    targets = urls(text)

    def allowed():
        return app.enabled() and agent_mode.enabled(app.settings, app.db)

    if explicit(text):
        if re.search("提醒我|叫我", text) and not REPEAT.search(text) and not WATCH.search(text):
            return
        if (
            re.search("^(?:帮我)?(?:每天|每周|每隔|工作日|监控)", text)
            and GITHUB.search(text)
            and len(targets) == 1
            and len(timing.CLOCK.findall(text)) <= 1
            and "最新发布" in text
            and "监控" in text
            and not re.search("截止|直到|持续到|到期", text)
            and "巡查" not in text
        ):
            return
        spec = await plan(app, text, allowed=allowed)
        project = app.memory.project_id(req)
        if project is None:
            raise ValueError("请先选择任务归属的项目。")
        return patrol.save(app.store, patrol.visible(spec), mid, project=project, epoch=app.memory.epoch())
    if re.fullmatch(
        r"(?:请|帮我|给我)?(?:查一下|查查|查询|查看|看看|打开|查)(?:我的|个人|本学期|HUB|教务系统|最新|一下)*(成绩|学分|课表|考试安排|教务通知)[。？?]?",
        text,
        re.I,
    ):
        key = next(k for k, v in SCHOOL.items() if re.search(v, text))
        src = target_site(app, key)
        if key in ("grade", "credit"):
            items = await site_reader.local_scores(app.settings, app.db, src, allowed=allowed)
        else:
            rows = await site_reader.collect(app.settings, app.db, src, allowed=allowed)
            items = [r["title"] + " " + r["text"] for r in rows]
        req._site_grant = src
        return ("教务查询 · " + patrol.SITES[key] + "\n" + "\n".join(items))[:3000]
    follow = FOLLOW.search(text)
    if not targets and follow and (previous := reference(app, req, follow)):
        targets = previous
    elif not QUERY.search(text) and not (
        targets
        and URL_ACTION.search(text)
        and not re.search(
            "对比|比较|综合|总结|分析|GitHub|github.com|论文|PDF|浏览器|动态|邮件|附件|文件|资料库",
            text,
            re.I,
        )
    ):
        return
    if re.search(r"邮件|邮箱|Gmail|附件|日程|待办|论文|GitHub|提醒|文件 #", text, re.I):
        return
    data = await query(app, text, targets, allowed=allowed)
    req._patrol_refs = [src["url"] for src in data["sources"]]
    return (
        data["answer"]
        + "\n\n"
        + "\n".join(f"[{i}] {src['title']}\n{src['url']}" for i, src in enumerate(data["sources"], 1))
    )


async def safe_handle(app, req, mid):
    try:
        return await handle(app, req, mid)
    except (site_reader.SiteUnavailable, LinkReadUnavailable) as exc:
        return str(exc)[:160]
    except (
        Stale,
        TimeoutError,
        RuntimeError,
        KeyError,
        TypeError,
        json.JSONDecodeError,
    ):
        return "未能完成核验，请检查来源和授权后重试。没有启动新任务。"


async def console(app):
    if getattr(app, "_purge_patrol_at", 0) <= time.monotonic():
        patrol.purge_pending(app.settings, app.db)
        app._purge_patrol_at = time.monotonic() + 60
    if not app.enabled():
        return
    with closing(app.db.connect()) as c:
        row = c.execute(
            "SELECT * FROM patrol_requests WHERE bot=? AND owner=? AND status='pending' AND expires>? ORDER BY expires LIMIT 1",
            (*app.store.scope, time.time()),
        ).fetchone()
    if not row:
        return
    rid = row["id"]
    with app.db.transaction() as c:
        if not c.execute(
            "UPDATE patrol_requests SET status='running' WHERE id=? AND status='pending'", (rid,)
        ).rowcount:
            return

    def guard():
        with closing(app.db.connect()) as c:
            return (
                app.enabled()
                and agent_mode.enabled(app.settings, app.db)
                and bool(
                    c.execute(
                        "SELECT 1 FROM patrol_requests WHERE id=? AND expires>?", (rid, time.time())
                    ).fetchone()
                )
            )

    op, args = row["op"], json.loads(row["args"])
    preview = PREVIEW.set(op in ("preview", "trial", "simulate"))
    try:
        with app.metrics.track("agent"):
            async with asyncio.timeout(270):
                if op == "query":
                    result = await query(app, args["question"], args["urls"], allowed=guard)
                elif op == "preview":
                    result = patrol.preview(await plan(app, args["text"], allowed=guard), time.time())
                elif op == "simulate":
                    result = await patrol_run.simulate(app, args, guard, rid)
                else:
                    result = await patrol_run.trial(app, args["spec"], guard, rid)
                if not guard():
                    raise Stale
    except Exception as exc:
        result = dict(
            error=str(exc)[:140]
            if type(exc) is ValueError or isinstance(exc, (LinkReadUnavailable, site_reader.SiteUnavailable))
            else "查询失败，请检查来源和授权。"
        )
    finally:
        PREVIEW.reset(preview)
    with app.db.transaction() as c:
        c.execute(
            "UPDATE patrol_requests SET result=?,args='{}',status='done' WHERE id=?", (packed(result), rid)
        )
