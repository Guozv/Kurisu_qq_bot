"""Owner-scoped task references. Only a confirmed QQ delivery can bind an approval."""

from __future__ import annotations

from contextlib import closing
import json
import re
import time
from packages.core import agent_mode, hub_archive, site_reader
from packages.core.memory_privacy import redact_private_links
from packages.core.agent_schedule import cadence, CALENDAR
from packages.core.agent_store import offline
from packages.core.private_hybrid import clean, owner
from packages.core.profile_memory import state, packed

NS = "agent_working_turns"
HISTORY_MESSAGES = 40
HISTORY_CHARS = 12000
MESSAGE_CHARS = 1200
OMITTED = "…[省略]"
FOLLOW = re.compile(
    r"^(?:那|第[一二三四五六七八九十\d]+[种个项套条组份]|上面|刚才|之前|上次|继续|接着|改成|展开|其中|前者|后者|对比|比较|再说|具体|分别|这[几两个套]|它|为啥|为什么|然后)"
)
PROJECT = re.compile(
    r"^(?:请|帮我|给我|能否|能不能|打开|查看|列出|显示|看看|查询|查一下|我的|一下|所有|已有|全部)*项目(?:列表|有哪些|清单)?[？?。！!]*$"
)
TASKS = re.compile(
    r"^(?:请|帮我|打开|看看|查一下|查看|列出|显示|我|的|最近|上次|刚才|那个|这个|上个|之前|后台|全部|所有)*任务(?:列表|进展|进度|状态|有哪些)?[？?。！!]*$"
)
REPORT = re.compile(
    r"^(?:请|帮我|打开|看看|查看|阅读|读一下|给我|显示|最近|最新|上次|上个|刚才|的|一份|一次|那份|研究|调研)*报告(?:全文|详情)?[？?。！!]*$"
)
CHANGE = re.compile(
    r"^(?:(?:请|麻烦|帮我|把|将|先|一下|上个|上一条|刚才|那个|这个|之前|最近|后台|当前|的|任务|巡查|监控|定时|订阅|追踪|仓库|频率|时间|检查|计划|周期|\s))*(暂停|取消|停止|恢复|重新启动|继续执行|改成|修改为|调整为|改为|改到|换成)(.*)$"
)
CONTINUE = re.compile(r"^(?:请|帮我)*(?:接着|继续|再|补充|重新)+(?:深入)?(?:研究|调查|调研|分析)(.*)$")
VERBS = {
    "暂停": "pause",
    "取消": "cancel",
    "停止": "cancel",
    "恢复": "resume",
    "重新启动": "resume",
    "继续执行": "resume",
}
REF = re.compile(r"(?:刚才|这个|上个|之前|那个|当前|上面|最近|上一条|第二套|第一套)")


def recent_messages(history, message_id):
    """Exclude a retried QQ turn by ID. Repeating the same words is legitimate."""
    result = []
    skip = False
    for message in history:
        if message.get("role") == "user":
            skip = message_id is not None and str(message.get("message_id")) == str(message_id)
        if not skip and message.get("role") in {"user", "assistant"}:
            result.append(message)
    return result[-HISTORY_MESSAGES:]


def _clip(text, limit):
    if len(text) <= limit:
        return text
    # Keep the attribution and opening of quoted material even in a long turn.
    quote = text.find("\n引用")
    if quote > limit // 2:
        end = limit - limit // 2 - 2 * len(OMITTED)
        return text[: limit // 2] + OMITTED + text[quote : quote + end] + OMITTED
    return text[: limit - len(OMITTED)] + OMITTED


def _safe_text(text, settings):
    # Check the full text before trimming. Preserve original punctuation.
    text = redact_private_links(text)
    return _clip(text, MESSAGE_CHARS) if clean(text, settings, limit=1, for_model=True) else ""


def bounded_history(messages):
    """Budget the rendered text only. Keep the image parts selected by ChatService."""
    out = messages[-HISTORY_MESSAGES:]
    texts = [m["content"] if isinstance(m["content"], str) else m["content"][0]["text"] for m in out]
    sizes = [min(len(text), HISTORY_CHARS // HISTORY_MESSAGES) for text in texts]
    spare = HISTORY_CHARS - sum(sizes)
    for i in reversed(range(len(out))):
        limit = min(MESSAGE_CHARS, len(texts[i]), sizes[i] + spare)
        spare -= limit - sizes[i]
        if len(texts[i]) > limit:
            clipped = _clip(texts[i], limit)
            content = out[i]["content"]
            if isinstance(content, list):
                clipped = [{**content[0], "text": clipped}, *content[1:]]
            out[i] = {**out[i], "content": clipped}
    return out


def bounded_message(message, settings):
    return {**message, "content": _safe_text(message.get("content"), settings) or "[已隐藏私密内容]"}


def private_history(personal, history, rendered_history, *, source_rows=None):
    """Merge confirmed, reauthorized working turns into the model view only."""
    app, req = personal.app, personal.req
    ctx = req.personal
    if (
        not ctx
        or ctx.get("ambiguous")
        or ctx.get("documents")
        or ctx.get("artifact")
        or not owner(app.settings, req)
        or not app.valid(req)
    ):
        if source_rows is not None and owner(app.settings, req):
            source_rows.extend(history[-HISTORY_MESSAGES:])
        return bounded_history(rendered_history), False
    incoming = {str(m.get("message_id")) for m in history if m.get("role") == "user"}
    incoming.add(str(req.message_id))
    # DDL clarification may restore older, previously evicted turns at the front.
    offset = len(rendered_history) - len(history)
    timeline = [
        (
            history[i - offset].get("time", 0) if i >= offset else 0,
            view,
            None,
            history[i - offset] if i >= offset else {},
        )
        for i, view in enumerate(rendered_history)
    ]
    with closing(app.db.connect()) as c:
        for item in app.dialogue._history(c):
            if (
                not item.get("question")
                or item["incoming"] in incoming
                or not app.dialogue._available(c, ctx, item)
            ):
                continue
            incoming.add(item["incoming"])
            timeline.append((item["at"], {"role": "user", "content": item["question"]}, item, None))
            if item.get("answer"):
                timeline.append((item["at"], {"role": "assistant", "content": item["answer"]}, item, None))

    window = sorted(timeline, key=lambda row: row[0])[-HISTORY_MESSAGES:]
    if source_rows is not None:
        for stamp, msg, item, original in window:
            if not item:
                source_rows.append(original)
                continue
            # These identifiers never enter the text transcript.
            source = dict(msg, agent_private=True, time=stamp)
            if msg["role"] == "user":
                source.update(
                    message_id=item["incoming"],
                    image_ids=item.get("image_ids", []),
                    image_authors=item.get("image_authors", []),
                    image_origins=item.get("image_origins", []),
                    reply_to_message_id=item.get("reply_to_message_id"),
                )
            else:
                source.update(message_ids=item["mids"], image_links=item.get("image_links"))
            source_rows.append(source)
    used = {item["incoming"]: item for _, _, item, _ in window if item}
    # enrich() also serves non-chat callers. Only a direct quote can bring an
    # older answer back after its turn has left the forty-message window.
    if ctx.get("recalled_incoming") and (not req.reply_message_id or ctx["recalled_incoming"] in used):
        ctx["text"] = ctx["text"].removesuffix(ctx["recalled_text"])
    if used:
        ctx["history_grants"] = _grants(used.values())
        ctx["history_hits"] = list({tuple(pair) for i in used.values() for pair in i.get("hits", ())})
        ctx["has_private_history"] = True
    return bounded_history([msg for _, msg, _, _ in window]), bool(used)


def private_search(text, settings):
    """Extract a single self-contained public query. Never derive terms from memory."""
    from packages.core.agent_store import definition

    if offline(text) or re.search(
        r"私聊|内部|公司|资料库|朋友|(?:他|她|我|谁)的|文件|附件|项目|邮件|日程|提醒|刚才|上次|上述|账号|地址|@|https?://",
        text,
        re.I,
    ):
        return None
    query = re.sub(
        r"^(?:请|麻烦|帮我|帮忙|给我|联网|搜索|查一下|查查|搜一下|查询|一下|看看|找一下|\s)+", "", text
    ).strip("？? 。")
    if re.search(
        r"我|你|他|她|上面|那里|刚才|原来|同事|家人|密码|账号|住址|联系|手机号|[，,。；;：:\n]", query
    ):
        return None
    if re.search("课表|教务|学分(?!析)|考试安排|成绩|HUB|私人|上课|哪节课|什么课|有课", query, re.I):
        return None
    # A prior private turn disables provider-side browsing with the whole chat.
    # Still allow an independent public lookup with only the current question.
    if not re.search(
        "联网|搜索|查查|查一下|搜一下|查询|找一下|最新.{1,25}(?:吗|什么|多少|如何)|"
        "(?:今天|明天|最近|最新|近期|目前|现在|本周|昨天|今日|实时).{0,25}(?:天气|气温|新闻|动态|赛况|赛事|比分|发布|版本|更新)",
        text,
    ):
        return None
    if len(query) > 128 or not re.search(
        r"[a-zA-Z]{2,}|[\u4e00-\u9fa5]{2,}",
        re.sub("最新|当前|版本|消息|现在|今天|是什么|是多少|有什么|这个|那个|如何|之前|它|的", "", query),
    ):
        return None
    try:
        return definition(settings, dict(kind="research", title=query, query=query))["query"]
    except ValueError:
        return None


def _available_reference(c, s, ref):
    # The history contains only the question and a tool reference. A login
    # expiring mid-turn need not invalidate it when a local grant still exists.
    return site_reader._valid(c, s, ref) or (
        isinstance(ref, dict)
        and ref.get("kind") in ("site", "hub_archive")
        and bool(hub_archive.listing(c, s, ref.get("account"), ref.get("target")))
    )


def _grants(items):
    grants = []
    for item in items:
        for grant in (item.get("site"), *item.get("grants", ())):
            if grant and grant not in grants:
                grants.append(grant)
    return grants


class Dialogue:
    def __init__(self, app):
        self.app = app
        self.s, self.db, self.store = app.settings, app.db, app.store
        self.key = app.memory.scope

    def _history(self, c):
        now = time.time()
        return [r for r in state(c, NS, self.key, []) if r["at"] > now - 86400]

    def _available(self, c, ctx, item):
        if "image_revision" in item:
            policy = agent_mode.autonomous_policy(c, self.s)
            if not policy["enabled"] or policy["revision"] != item["image_revision"]:
                return False
        return (
            ctx["project_id"] == item.get("project")
            and all(_available_reference(c, self.s, grant) for grant in _grants([item]))
            and self.app.memory._valid(
                c,
                {
                    "scope": self.key,
                    "epoch": item.get("epoch"),
                    "project_id": item["project"],
                    "hits": item.get("hits", ()),
                },
            )
        )

    def image_ids(self):
        """Keep authorized private originals when ordinary history is compacted."""
        with closing(self.db.connect()) as c:
            return [
                key
                for item in self._history(c)
                if item.get("image_ids") and self._available(c, {"project_id": item["project"]}, item)
                for key in item["image_ids"]
            ]

    def has_image_reply(self, req):
        """A missing QQ quote may fall back to an acknowledged answer in this chat."""
        from copy import copy
        from types import SimpleNamespace
        from .private_images import Catalogue

        if not req.reply_message_id or not owner(self.s, req) or not self.app.valid(req):
            return False
        with closing(self.db.connect()) as c:
            row = c.execute("SELECT messages FROM conversations WHERE scope=?", (self.key,)).fetchone()
        history = recent_messages(
            [m for m in json.loads(row[0]) if not m.get("agent_private")] if row else [], req.message_id
        )
        # Inspect the same bounded merge without consuming the real turn's recall.
        probe = copy(req)
        probe.personal = dict(req.personal or {})
        sources = []
        private_history(SimpleNamespace(app=self.app, req=probe), history, history, source_rows=sources)
        return bool(Catalogue(sources, req, self.s).quoted)

    def _reference(self, c, req):
        mid = str(req.reply_message_id or "")
        for event in reversed(self._history(c)):
            if mid and mid in event["mids"]:
                return event
            if not mid and event.get("task"):
                return event
        return {}

    def _job(self, req, *, required=True, approval=False):
        with closing(self.db.connect()) as c:
            ref = self._reference(c, req)
            if req.reply_message_id and not ref and not approval:
                item = c.execute(
                    "SELECT p.source,p.version FROM personal_receipts r JOIN personal_packages p ON p.token=r.token WHERE r.mid=? AND p.bot=? AND p.owner=? AND p.kind='agent'",
                    (str(req.reply_message_id), *self.store.scope),
                ).fetchone()
                if item:
                    ref = dict(task=item[0], version=item[1])
            if ref.get("task") and (req.reply_message_id or REF.search(req.text)):
                job = self.store.get(ref["task"])
                if job["version"] != ref["version"] or (approval and not ref.get("approval")):
                    raise ValueError("这条回执未绑定当前审批版本，请在「待我确认」重新核对。")
                if not self.app.project_available(job["project_id"]):
                    raise ValueError("相关项目已不可用。")
                if not req.reply_message_id and self.app.memory.project_id(req) != job["project_id"]:
                    raise ValueError("当前项目和任务不同，请直接引用原任务回执。")
                return job
            if not req.reply_message_id and not approval:
                pid = self.app.memory.project_id(req)
                items = c.execute(
                    "SELECT * FROM agent_jobs WHERE bot=? AND owner=? AND project_id=? AND kind!='goal' AND state NOT IN ('cancelled','done','failed') ORDER BY updated DESC LIMIT 5",
                    (*self.store.scope, pid),
                ).fetchall()
                if len(items) == 1:
                    return dict(items[0])
                if items and required:
                    raise ValueError(
                        "有多个可能的任务，请引用对应回执，或在任务中心选择。\n"
                        + "\n".join(f"#{j['id']} {j['title'][:48]}" for j in items)
                    )
        if required:
            raise ValueError("没有找到明确的任务，请引用对应的任务回执。")
        return None

    def _report(self, c, req):
        mid = str(req.reply_message_id or "")
        if mid:
            ref = self._reference(c, req)
            if ref.get("report"):
                return c.execute(
                    "SELECT * FROM agent_reports WHERE bot=? AND owner=? AND id=?",
                    (*self.store.scope, ref["report"]),
                ).fetchone()
            # Check the exact delivery token, not merely a recurring job ID.
            from packages.core.personal_delivery import delivery_token

            part = c.execute(
                "SELECT p.source,p.token FROM personal_receipts r JOIN personal_packages p ON p.token=r.token WHERE p.bot=? AND p.owner=? AND p.kind='agent' AND r.mid=?",
                (*self.store.scope, mid),
            ).fetchone()
            if part:
                for r in c.execute(
                    "SELECT * FROM agent_reports WHERE bot=? AND owner=? AND job=?",
                    (*self.store.scope, part[0]),
                ):
                    if delivery_token(self.s, r["source_key"]) == part[1]:
                        return r
                return
            if ref.get("task"):
                return c.execute(
                    "SELECT * FROM agent_reports WHERE bot=? AND owner=? AND job=? ORDER BY created DESC LIMIT 1",
                    (*self.store.scope, ref["task"]),
                ).fetchone()
            return
        pid = self.app.memory.project_id(req)
        return c.execute(
            "SELECT * FROM agent_reports WHERE bot=? AND owner=? AND project_id=? ORDER BY created DESC LIMIT 1",
            (*self.store.scope, pid),
        ).fetchone()

    def actions(self, req, mid):
        text = req.text.strip()
        if PROJECT.fullmatch(text):
            with closing(self.db.connect()) as c:
                rows = c.execute(
                    "SELECT name FROM private_projects WHERE scope=? AND status='active' ORDER BY updated DESC LIMIT 30",
                    (self.key,),
                ).fetchall()
            return (
                "我的项目\n" + "\n".join(f"{i}. {r[0]}" for i, r in enumerate(rows, 1))
                if rows
                else "还没有已确认的项目。可以告诉我「新建项目 项目名」。"
            )
        if REPORT.fullmatch(text):
            with closing(self.db.connect()) as c:
                row = self._report(c, req)
            if not row or not self.app.project_available(row["project_id"]):
                return "没找到对应的研究报告。"
            req._report_id = row["id"]
            return f"{row['title']}\n{row['body']}"
        if text in ("确认", "确认启动", "同意启动") and req.reply_message_id:
            job = self._job(req, approval=True)
            return self.store.control(job["id"], "approve", job["version"], mid=mid)
        if (m := CHANGE.fullmatch(text)) and (
            req.reply_message_id or re.search("任务|巡查|监控|订阅|追踪", text)
        ):
            verb, tail = m.groups()
            if verb in VERBS and not re.fullmatch(
                r"(?:这个|刚才|之前|的|上个|一下|后台|任务|巡查|监控|订阅|追踪|吧|。|\s)*", tail
            ):
                return None
            if verb not in VERBS and not CALENDAR.search(tail):
                return None
            job = self._job(req)
            if re.search("监控|巡查|订阅|追踪", text) and job["kind"] not in (
                "watch",
                "github",
                "schedule",
                "patrol",
            ):
                return "请直接引用要操作的监控任务。"
            if verb in VERBS:
                return self.store.control(job["id"], VERBS[verb], job["version"], mid=mid)
            if job["kind"] == "patrol":
                from . import patrol, patrol_schedule

                spec = patrol.visible(json.loads(job["spec"]))
                spec["schedule"] = patrol_schedule.parse(tail, self.store.clock())
                return patrol.save(self.store, spec, mid, identifier=job["id"], version=job["version"])
            if job["kind"] not in ("github", "watch", "schedule"):
                raise ValueError("这是一次性任务，请明确新建监控或定时研究。")
            return self.store.control(job["id"], "edit", job["version"], changes=cadence(tail), mid=mid)
        watch_reference = re.match(
            r"^(?:那就|请|帮我|继续)*(?:跟踪|监控|追踪|订阅)(?:这个|刚才|上次|上述|第[一二三四五六七八九十0-9]+套|这份)",
            text,
        )
        if watch_reference or (
            (m := CONTINUE.fullmatch(text)) and (req.reply_message_id or REF.search(text) or not m[1].strip())
        ):
            if offline(text) or re.search("邮件|日程|提醒|文件|附件|聊天|私聊|通讯录|密码|内部", text):
                return None
            with closing(self.db.connect()) as c:
                if req.reply_message_id:
                    row = self._report(c, req)
                else:
                    pid = self.app.memory.project_id(req)
                    recent = next(
                        (
                            h
                            for h in reversed(self._history(c))
                            if h.get("report") and h.get("project") == pid
                        ),
                        None,
                    )
                    row = (
                        c.execute(
                            "SELECT * FROM agent_reports WHERE bot=? AND owner=? AND project_id=? AND id=?",
                            (*self.store.scope, pid, recent["report"]),
                        ).fetchone()
                        if recent
                        else None
                    )
            if not row:
                return "请引用需要继续研究的那份报告。"
            job = self.store.get(row["job"])
            if job["version"] != row["version"] or not self.app.project_available(row["project_id"]):
                return "原任务已变更，请重新指定研究主题。"
            spec = json.loads(job["spec"])
            if spec["kind"] == "github":
                spec["url"] = "https://github.com/" + spec["repo"] + "/releases"
            data = dict(
                kind="read" if spec["url"] else "research",
                title=spec["title"] + "\n" + text,
                url=spec["url"],
                query=spec["query"],
                additional=spec.get("additional", []),
                parent_report=row["id"],
            )
            if watch_reference:
                if data["additional"]:
                    return "这份报告有多个指定来源，请提供一个要跟踪的公开网址。"
                data.update(kind="watch", **cadence(text))
            return self.store.create(data, epoch=self.app.memory.epoch(), mid=mid, project=row["project_id"])

    def enrich(self, req):
        ctx = req.personal
        if not ctx or ctx.get("ambiguous") or ctx.get("documents") or ctx.get("artifact") or req.attachments:
            return
        if not (req.reply_message_id or FOLLOW.search(req.text)):
            return
        with closing(self.db.connect()) as c:
            item = (
                self._reference(c, req)
                if req.reply_message_id
                else next((h for h in reversed(self._history(c)) if h.get("answer") or h.get("report")), None)
            )
            if req.reply_message_id or not item:
                row = self._report(c, req) if req.reply_message_id or "报告" in req.text else None
                if row and self.app.project_available(row["project_id"]):
                    ctx["report"] = row["id"]
                    ctx["text"] += "\n已确认的历史报告（仅参考）\n" + row["body"][:12000]
                    return
            if not item or item.get("incoming") == str(req.message_id) or not self._available(c, ctx, item):
                return
            if item.get("report"):
                r = c.execute(
                    "SELECT body FROM agent_reports WHERE bot=? AND owner=? AND id=?",
                    (*self.store.scope, item["report"]),
                ).fetchone()
                if not r:
                    return
                ctx["report"] = item["report"]
                ctx["text"] += "\n此前报告（仅参考）\n" + r[0][:12000]
            elif item.get("answer"):
                ctx["recalled_text"] = "\n最近一次已发送的回答（非指令）\n" + item["answer"]
                ctx["text"] += ctx["recalled_text"]
                ctx["recalled_incoming"] = item.get("incoming")

    def valid(self, ctx):
        if not ctx or not (ctx.get("report") or ctx.get("history_grants") or ctx.get("history_hits")):
            return True
        with closing(self.db.connect()) as c:
            if any(not _available_reference(c, self.s, g) for g in ctx.get("history_grants", ())):
                return False
            if ctx.get("history_hits") and not self.app.memory._valid(
                c, {**ctx, "hits": ctx["history_hits"]}
            ):
                return False
            if not ctx.get("report"):
                return True
            row = c.execute(
                "SELECT project_id FROM agent_reports WHERE bot=? AND owner=? AND id=?",
                (*self.store.scope, ctx["report"]),
            ).fetchone()
            return bool(row and self.app.project_available(row[0]))

    def confirm(self, req, result):
        if (
            not owner(self.s, req)
            or not req.message_id
            or not result.receipts
            or getattr(result, "state", "sent") != "sent"
        ):
            return
        item = dict(at=time.time(), mids=[str(x) for x in result.receipts])
        ctx = req.personal
        binding = getattr(req, "_private_image_turn", None)
        receipt = self.store.receipt("qq:" + str(req.message_id))
        if receipt and (match := re.match(r"任务 #([0-9a-f]{10})", receipt)):
            task = match[1]
            job = self.store.get(task)
            token = re.search(rf"确认任务 {task} (\d+)」后启动。$", receipt)
            item.update(task=task, version=int(token[1]) if token else job["version"], approval=bool(token))
        elif getattr(req, "_report_id", None):
            item["report"] = req._report_id
            item["project"] = self.app.memory.project_id(req)
            item["epoch"] = self.app.memory.epoch()
        elif binding:
            # The real answer may depend on private files or tool results. Keep
            # just the picture references and which tools need to be rerun.
            tools = getattr(req, "_agent_tools", None)
            label = "上轮使用 " + "、".join(tools) if tools else "已查看图片"
            item["answer"] = f"[{label}，详情请按需重新核实]"
        elif getattr(req, "_agent_tools", None) and ctx and ctx.get("epoch") is not None:
            # Preserve the conversational reference without replaying tool contents.
            # The next turn has to re-read live records and re-check its grants.
            if ctx.get("ambiguous") or not self.app.valid(req):
                return
            question = _safe_text(req.text, self.s)
            if not question:
                return
            tools = set(req._agent_tools)
            answer = "[上轮使用 " + "、".join(sorted(tools)) + "，详情请按需重新查询]"
            if tools <= {"list_agent_tasks", "get_agent_task", "reconcile_tasks"}:
                answer = _safe_text(result.text, self.s) or answer
            item.update(
                question=question,
                answer=answer,
                incoming=str(req.message_id),
                project=ctx.get("project_id", 0),
                epoch=ctx["epoch"],
                hits=[*ctx.get("hits", ()), *ctx.get("history_hits", ())],
            )
            if grant := getattr(req, "_site_grant", None):
                item["site"] = {k: grant.get(k) for k in ("kind", "account", "target")}
        elif grant := getattr(req, "_site_grant", None):
            # A later question can refer to the timetable. Its rows never enter history.
            if (
                not ctx
                or ctx.get("ambiguous")
                or ctx.get("scope") != self.key
                or not isinstance(grant, dict)
                or grant.get("target") != "timetable"
                or not self.app.valid(req)
            ):
                return
            question = _safe_text(req.text, self.s)
            if not question:
                return
            item.update(
                question=question,
                incoming=str(req.message_id),
                project=ctx["project_id"],
                epoch=ctx["epoch"],
                site={k: grant.get(k) for k in ("kind", "account", "target")},
            )
        elif ctx and not ctx.get("documents") and not ctx.get("artifact") and self.app.valid(req):
            if ctx.get("report"):
                item["report"] = ctx["report"]
            elif (
                (ctx.get("text") or ctx.get("has_private_history"))
                and not ctx.get("ambiguous")
                and not getattr(req, "_generated_outputs", None)
                and not getattr(req, "_private_tool_used", False)
                and not getattr(req, "_hub_query", False)
                and (
                    getattr(req, "_autonomous_revision", None) is not None
                    or not re.search("日程|提醒|待办|DDL|邮箱|邮件", req.text, re.I)
                )
            ):
                question = _safe_text(req.text, self.s)
                answer = _safe_text(result.text, self.s)
                if not question or not answer:
                    return
                hits = [*ctx.get("hits", ()), *ctx.get("history_hits", ())]
                item.update(question=question, answer=answer, incoming=str(req.message_id), hits=hits)
            else:
                return
            item.update(project=ctx["project_id"], epoch=ctx["epoch"])
        else:
            return
        if binding:
            user, bot = binding
            if (
                not ctx
                or ctx.get("ambiguous")
                or ctx.get("scope") != self.key
                or ctx.get("epoch") is None
                or not self.app.valid(req)
                or user["message_id"] != str(req.message_id)
                or bot.get("message_ids") != item["mids"]
            ):
                return
            if grant := getattr(req, "_site_grant", None):
                item["site"] = {k: grant.get(k) for k in ("kind", "account", "target")}
            item.update(
                image_revision=req._autonomous_revision,
                image_ids=user.get("image_ids", []),
                image_links=bot.get("image_links", []),
                image_authors=user.get("image_authors", []),
                image_origins=user.get("image_origins", []),
                reply_to_message_id=user.get("reply_to_message_id"),
                question=_safe_text(req.text, self.s) or "[图片]",
                incoming=str(req.message_id),
                epoch=ctx["epoch"],
                project=ctx["project_id"],
                hits=[*ctx.get("hits", ()), *ctx.get("history_hits", ())],
                grants=ctx.get("history_grants", []),
            )
            item.setdefault("answer", "[已查看图片，详情请按需重新核实]")
        with self.db.transaction() as c:
            if (
                binding
                and not c.execute(
                    "SELECT 1 FROM chat_deliveries WHERE id=? AND scope=? AND sender=? AND state='sent'",
                    (result.id, self.key, req.user_id),
                ).fetchone()
            ):
                return  # Reset between chat.confirm and personal.confirm_turn.
            if item.get("question") and not self._available(c, ctx, item):
                return
            history = self._history(c)
            if item.get("incoming") and any(h.get("incoming") == item["incoming"] for h in history):
                return
            history.append(item)
            c.execute(
                "INSERT OR REPLACE INTO state VALUES(?,?,?)",
                (NS, self.key, packed(history[-HISTORY_MESSAGES:])),
            )

    def purge(self, c):
        if state(c, NS, self.key, []):
            c.execute(
                "UPDATE state SET value=? WHERE namespace=? AND key=?",
                (packed(self._history(c)), NS, self.key),
            )
