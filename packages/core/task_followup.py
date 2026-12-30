"""Owner task reconciliation. Resolve references locally, never grant via history."""

from __future__ import annotations

from contextlib import closing
import json
import re

from . import goal_intent, patrol, task_inventory, transfer_watch
from .agent_store import offline
from .personal_delivery import put, state
from .private_hybrid import owner, private_scope

FOCUS = "task_reconciliation"
TRANSFER = "强基转段"
CONTEST = "奖金比赛"
_LIST = re.compile(
    r"(?>请|你|帮我|给我|能不能|可以|能否|麻烦|先|看下|查一下|查查|看看|检查一下|检查|核对|查看|列出|列一下|显示|告诉我|一下|我|现在|目前|当前|都|的|有|哪些|什么|几项|多少|在跑|进行中|执行中|所有|全部|已开启|后台|设置了|安排了|正在运行)*"
    r"(?:长期(?:追踪|监控|巡查|定时)?(?:任务|计划|追踪|监控)|追踪任务|跟踪任务|在追踪(?:什么|哪些)|在监控什么|任务(?:有哪[些几]|清单)|有哪些任务)"
    r"(?:清单|列表|进展|进度|状态|有哪些|在运行|在跑|了|吗|呢|没有)*"
)
_ASK = re.compile(
    r"有没有|哪些|是否|几项|在跑吗|了吗|了没|状态|进度|查一下|看一下|检查一下|查查|看看|正在(?:跟踪|追踪|监控)|[呢吗?？]$"
)
_PAIR = re.compile(r"(?:这|那|刚才(?:说的)?|上面(?:说的)?|之前(?:说的)?)?(?:两个|两项|两条|俩|2个|2项|2条)")
_SUPPLY = re.compile(
    r"(?:补上|补齐|补全|补建|加上|补回来|安排上|补一下|加回来|建起来|建上|补起来|安排一下|一起安排)"
)
_TRACK = re.compile(r"(?:跟踪|追踪|盯一下|盯着|盯下|持续关注|持续留意|监控|长期关注|巡查|监测)")
_DENY = re.compile(
    r"不(?:用|要|必|需要|许|想|再|希望|打算|愿|应该|同意)|别|禁止|如果|假如|假设|示例|翻译|如何|怎么|举例|暂停|取消|删除|停止|撤销|发给别人|发到群|改到|改为|修改|代报|自动报|代我|帮我报名"
)
_TRACK_WORDS = re.compile("追踪|跟踪|监控|监测|巡查|任务|盯着|盯一下|提醒|长期|持续")
_UNCLEAR = (
    "没能确定你说的是哪两项，请引用刚才的任务回执，或把两个任务名称一起发给我。当前没有新增或修改任务。"
)


def topics(text):
    found = []
    if re.search(
        "强基.{0,24}转段|本研(?:衔接)?转段|华科.{0,15}转段|转段(?:政策|通知|事宜|追踪|公告|进展|任务)|转段(?:和|与|及)比赛|比赛(?:和|与|及)转段",
        text,
    ):
        found.append(TRANSFER)
    if re.search(r"比赛|赛事|竞赛|挑战赛|大赛|奖金赛|黑客松|Kaggle|AtCoder", text, re.I):
        found.append(CONTEST)
    return found


def _tag(row):
    labels = topics(row["title"])
    if len(labels) == 1:
        if (
            labels[0] == TRANSFER
            and re.search(r"大学|高校", row["title"])
            and not re.search("华中科技大学|华科", row["title"])
        ):
            return "#" + row["id"]
        if labels[0] != CONTEST or re.search(
            "奖金|现金|算法|运筹|AI|程序设计|kaggle|atcoder", row["title"], re.I
        ):
            return labels[0]
    return "#" + row["id"]


def _remember(req, subjects, answer, approval=None):
    req._task_focus = (list(subjects), answer, approval)
    return answer


def inventory_focus(app, req, rows):
    """Only task IDs and fixed topic labels may be referenced by a future tool call."""
    req._inventory_focus = (
        app.memory.epoch(),
        {row["id"]: _tag(row) for row in rows if row["frequency"] != "单次"},
    )


def _sent_inventory(app, req, text):
    # A model-composed list can identify the two subjects. It cannot be an
    # approval receipt even if it includes a real ID or an imperative sentence.
    focus = getattr(req, "_inventory_focus", None)
    if (
        not focus
        or not isinstance(text, str)
        or focus[0] != app.memory.epoch()
        or getattr(req, "_goal_approval", None)
        or getattr(req, "management_receipt", None)
    ):
        return
    listed = focus[1]
    referenced = {label for identifier, label in listed.items() if identifier in text}
    shown = set(topics(text))
    specified = set(topics(req.text))
    # The two supported templates can also be missing from the actual inventory.
    # Retain those names only when the delivered answer and question or standard
    # public descriptions identify the same pair.
    if TRANSFER in shown and re.search("华科|华中科技大学", text):
        specified.add(TRANSFER)
    if CONTEST in shown and re.search("现金奖|奖金", text):
        specified.add(CONTEST)
    referenced.update(shown & (specified | set(listed.values())))
    if len(referenced) == 2:
        return sorted(referenced), text, None


def confirm(app, req, result):
    if not owner(app.settings, req) or result.state != "sent" or not result.receipts:
        return
    snapshot = getattr(req, "_task_focus", None) or _sent_inventory(app, req, result.text)
    if not snapshot or snapshot[1] != result.text:
        return
    with app.db.transaction() as c:
        scope = app.memory.scope
        now = app.store.clock()
        entries = [r for r in state(c, FOCUS, scope, []) if r["at"] > now - 86400]
        entries.append(
            dict(
                at=now,
                epoch=app.memory.epoch(),
                incoming=str(req.message_id),
                mids=list(map(str, result.receipts)),
                subjects=snapshot[0],
                approval=snapshot[2],
            )
        )
        put(c, FOCUS, scope, entries[-12:])


def _reference(app, req):
    mid = str(req.reply_message_id or "")
    with closing(app.db.connect()) as c:
        c.execute("BEGIN")
        scope = app.memory.scope
        entries = state(c, FOCUS, scope, [])
        now = app.store.clock()
        deliveries = c.execute(
            """SELECT incoming, state, receipts FROM chat_deliveries
            WHERE scope=? AND sender=? AND created_at BETWEEN ? AND ?
              AND (?='' OR EXISTS(SELECT 1 FROM json_each(receipts) WHERE CAST(value AS TEXT)=?))
            ORDER BY created_at DESC,rowid DESC LIMIT 2""",
            (scope, req.user_id, now - 86400, now + 1, mid, mid),
        ).fetchall()
        if mid and any(mid in r["mids"] for r in entries):
            if (
                len(deliveries) != 1
                or c.execute(
                    """SELECT 1 FROM personal_receipts WHERE mid=? UNION ALL
                SELECT 1 FROM agent_goal_replies WHERE bot=? AND owner=? AND mid=? LIMIT 1""",
                    (mid, req.bot_id, req.user_id, mid),
                ).fetchone()
            ):
                raise ValueError("这条回执已失效或引用不唯一，请用任务编号和版本确认。")
        if not deliveries or (mid and len(deliveries) != 1) or deliveries[0]["state"] != "sent":
            return None
        d = deliveries[0]
        receipts = list(map(str, json.loads(d["receipts"])))
        for item in reversed(entries):
            if str(d["incoming"]) == item["incoming"] and receipts == item["mids"]:
                if 0 <= now - item["at"] <= 86400 and app.memory.epoch() == item["epoch"]:
                    return item
                return None
        # Compatibility with pre-upgrade replies: only recover two known topic
        # labels from a delivered discussion. No URLs, frequency or permissions.
        if req.quoted_text and not mid:
            return None
        prior = goal_intent._history(c, app, req)
        if prior:
            question, reply = prior
            if (_PAIR.search(question) or _LIST.fullmatch(question) or _TRACK_WORDS.search(question)) and (
                _TRACK_WORDS.search(reply)
                and len(topics(reply)) == 2
                and re.search("现金奖|奖金", reply)
                and re.search("华科|华中科技大学", reply)
            ):
                return dict(subjects=[TRANSFER, CONTEST], approval=None)
    return None


def _propose(app, req, topic):
    mid = f"qq:{req.message_id}:reconcile:{'transfer' if topic == TRANSFER else 'competition'}"
    if topic == TRANSFER:
        params = transfer_watch.params(app.store.clock())
        patrol.save(app.store, params, mid, epoch=app.memory.epoch())
        with closing(app.db.connect()) as c:
            return c.execute(
                "SELECT task FROM agent_commands WHERE bot=? AND owner=? AND mid=?", (*app.store.scope, mid)
            ).fetchone()[0]
    now = app.goals.clock()
    params = dict(
        goal_intent.contest_params(), starts=now, ends=now + 30 * 86400, normal_minutes=360, fast_minutes=360
    )
    return app.goals.create(params, mid)["id"]


def _approval(app, row):
    identifier, version = row["id"], row["version"]
    if row["kind"] == "patrol":
        job = app.store.get(identifier)
        spec = json.loads(job["spec"])
        if (
            spec.get("template") == transfer_watch.TEMPLATE
            and job["version"] == version
            and job["state"] == "awaiting"
        ):
            return (
                f"任务 #{identifier} · 待确认，尚未启动\n"
                + patrol.describe(spec)
                + f"\n截止日为暂定的转段季结束时间。确认后生效。\n发送「确认任务 {identifier} {version}」。"
            )
    if row["kind"] == "goal":
        spec = app.goals.detail(identifier)["spec"]
        template = goal_intent.contest_params()
        if all(spec.get(k) == v for k, v in template.items()):
            return (
                task_inventory.describe(row)
                + "\n"
                + spec["condition"]
                + "\n"
                + "\n".join("公开搜索 · " + x["target"] for x in spec["sources"])
                + f"\n到期时间（北京时间）{patrol.timing.stamp(spec['ends'])}。发送「确认目标 {identifier} {version}」。"
            )
    return None


def _reconcile(app, req, subjects, rows, *, add):
    lines = []
    pending = []
    awaiting = 0
    for topic in subjects:
        matches = [r for r in rows if topic in {_tag(r), "#" + r["id"]}]
        if not matches and add and topic in (CONTEST, TRANSFER):
            try:
                identifier = _propose(app, req, topic)
                matches = [r for r in task_inventory.items(app, recurring=True) if r["id"] == identifier]
            except ValueError as exc:
                lines.append(f"{topic} · 未建成待确认计划。{str(exc)[:120]}")
                continue
        if not matches:
            lines.append(f"{topic} · 未找到当前任务。")
            continue
        for row in matches:
            awaiting += int(row["state"] == "awaiting")
            prompt = _approval(app, row) if add and row["state"] == "awaiting" else None
            if prompt:
                pending.append([row["kind"], row["id"], row["version"]])
                lines.append(prompt)
            else:
                lines.append(task_inventory.describe(row))
    req._reconcile_pending = bool(pending)
    approval = pending[0] if len(pending) == awaiting == 1 else None
    if approval:
        lines.append(f"也可引用这条完整回执回复「确认」，只启动 #{approval[1]}。")
    elif pending:
        lines.append("有多项计划待确认，请分别按编号和版本确认。")
    elif not add and any("未找到" in line for line in lines):
        lines.append("需要补建时请说明具体任务，确认前不会启动。")
    return _remember(req, subjects, "\n\n".join(lines), approval)


def _approve(app, req, ref, rows):
    approval = ref.get("approval")
    if not approval:
        return "这条回执没有唯一可确认的计划。请逐项核对编号和版本，当前未启动新任务。"
    kind, identifier, version = approval
    row = next((r for r in rows if r["id"] == identifier and r["kind"] == kind), None)
    if not row or row["state"] != "awaiting" or row["version"] != version or not _approval(app, row):
        return "计划已变化或不再等待确认，请重新核对。未重复启动。"
    if kind == "goal":
        app.goals.control(identifier, version, "approve")
    else:
        app.store.control(identifier, "approve", version, mid="qq:" + str(req.message_id))
    current = next((r for r in task_inventory.items(app, recurring=True) if r["id"] == identifier), None)
    if not current:
        return "计划状态已变化，请查看任务列表核对。"
    return "已确认。" + task_inventory.describe(current)


# Only recognized task words may select a ready-made plan. In particular,
# do not silently ignore a different university, a document instruction,
# or a different schedule. A proposal is still inert until approval.
_TRANSFER_WORDS = re.compile(
    r"华中科技大学|华科大?|HUST|应数|数学与统计学院|计算机科学与技术学院|人工智能与自动化学院|数院|计院|研招网|官网|公告|通知|名额|跨院|考核|报名|接收|政策|招生|事宜|动态|变化|进展|时间|要求|条件|"
    r"强基(?:计划|班)?|本研(?:衔接)?|转段|2028年?(?:的)?转段季结束|持续到|直到|到|北京时间|"
    r"(?:每天|每日)(?:早上?|上午)?(?:0?9[:：]00|[9九]点)|"
    r"有奖金|现金奖金|奖金|算法|运筹优化|比赛|竞赛|赛事|AI|"
    r"请|再|帮忙|一下|帮我|给我|补建|补齐|补上|补全|补回来|加上|安排上|安排一下|一起安排|"
    r"创建|新建|跟踪|追踪|盯着|盯一下|盯下|关注|留意|监控|巡查|监测|提醒|长期|任务|持续|"
    r"之前|刚才|这两项|这两个|那两个|那个|这个|两个|两项|这俩|两个都|把|将|都|的|和|与|及|一起|也|你|我是|我要|想|让|要|我|了|吧|一下|只|有|新增|新|或|私聊|[、：:；;]",
    re.I,
)


def _standard_transfer_request(text):
    return not _TRANSFER_WORDS.sub("", text)


def handle(app, req):
    raw = req.text.strip()
    if not 1 <= len(raw) <= 250 or raw.startswith(("#", "/")):
        return
    text = re.sub(r"[\s，。！!,]+", "", raw)
    listing = _LIST.fullmatch(text.rstrip("？?"))
    quote = req.reply_message_id and text in {"确认", "确认启动", "同意启动"}
    pair = _PAIR.search(text)
    named = topics(text)
    asking = bool(_ASK.search(text)) and bool(_TRACK_WORDS.search(text))
    supplement = bool(_SUPPLY.search(text))
    tracking = bool(_TRACK.search(text))
    if not (listing or quote or (pair or named) and (asking or supplement or tracking)):
        return
    if not owner(app.settings, req) or not app.enabled() or not req.message_id:
        return
    if listing:
        rows = task_inventory.items(app, recurring=True)
        if not rows:
            return "当前没有长期任务。"
        answer = (
            "当前长期任务（共 "
            + str(len(rows))
            + " 项）\n"
            + "\n".join(task_inventory.describe(r) for r in rows[:12])
        )
        if len(rows) > 12:
            answer += "\n其余任务可在管理页查看。"
        return _remember(req, ["#" + r["id"] for r in rows[:12]], answer)
    if quote:
        if not app.db.get_state(FOCUS, private_scope(app.settings), []):
            return
        ref = _reference(app, req)
        if ref:
            return _approve(app, req, ref, task_inventory.items(app, recurring=True))
        return
    if _DENY.search(text):
        return
    if (supplement or tracking) and offline(raw):
        return "本次不联网，未创建或修改任何追踪。"
    if pair and not named:
        if req.quoted_text and not req.reply_message_id:
            return _UNCLEAR
        ref = _reference(app, req)
        if not ref or len(ref["subjects"]) != 2:
            return _UNCLEAR
        named = ref["subjects"]
    if not named:
        return
    # Leave existing, explicitly parameterized contest proposals to their parser.
    if named == [CONTEST] and not (asking or supplement):
        return
    if asking and (not supplement or text.endswith(("吗", "?", "？"))):
        return _reconcile(app, req, named, task_inventory.items(app, recurring=True), add=False)
    if not (supplement or tracking):
        return
    if topics(text) and (
        re.search("足球|篮球|电竞|球赛|游戏|赛事战报|视频|录播|翻译|帮我写", text)
        or named == [CONTEST]
        and not re.search("追踪|任务|跟踪|监控|奖金|算法|运筹|AI", text, re.I)
    ):
        return "请说明要补建的任务和范围。没有创建或修改任何追踪。"
    if TRANSFER in topics(text) and not _standard_transfer_request(text):
        return "目前可直接补建华科强基转段巡查，按北京时间每天 09:00 检查四个官网。你的时间或范围要求可能不同，未创建或修改任务。"
    if re.search(
        r"邮箱|邮件|群发|发到|给别人|https?:|登录|私密|账号|密码|附件|文件|Gmail|DDL|别联网|禁止联网|不联网",
        raw,
        re.I,
    ):
        return "请单独说明需要补齐的公开追踪任务，未执行任何修改。"
    if (
        pair
        and not topics(text)
        and not re.fullmatch(
            r"(?:请|帮我|帮忙|把|将|你|那就|这|那|刚才|上面|之前|的|2|两|个|项|条|任务|追踪|监控|长期|一起|全|也|都|先|给我|补上|补齐|补全|补建|加上|补回来|安排上|补一下|加回来|建起来|建上|补起来|安排一下|吧|了|俩)+",
            text,
        )
    ):
        return _UNCLEAR
    return _reconcile(app, req, named, task_inventory.items(app, recurring=True), add=True)
