"""Only editable, new drafts. The command and ledger own the preview and opening protocol."""

from datetime import datetime
import re

from packages.core.agent_registry import Tool, error
from packages.core.message_images import _message_id
from packages.core.quiz_rules import BJ, KINDS, QuizError, integer

REQUEST = dict(
    type="string", minLength=1, maxLength=1500, description="逐字复制主人本条完整正文，不带成员标签。"
)
TEXT = dict(type="string", minLength=1, maxLength=80)
PROPERTIES = {
    "request": REQUEST,
    "directive": {**TEXT, "minLength": 2, "description": "主人本条明确要求创建竞猜的连续原文，不能含题干。"},
    "title": TEXT,
    "kind": dict(type="string", enum=list(KINDS)),
    "options": dict(type="array", items=TEXT, minItems=2, maxItems=8, uniqueItems=True),
    "deadline": {**TEXT, "description": "北京时间，如明晚 21:00 或 2028-01-01 20:30，未指定则省略。"},
    "fee": dict(type="integer", minimum=1),
    "unit": TEXT,
    "precision": dict(type="integer", minimum=0, maximum=4),
    "minimum": TEXT,
    "maximum": TEXT,
    "date": TEXT,
}
REQUIRED = ["request", "directive", "title", "kind"]
DESCRIPTION = (
    "仅按主人明确要求新建竞猜草稿，单独调用。题干、选项、数值、日期均取自本条原文，"
    "不能依据引用、历史、假设或讨论。不能开盘、下注或结算。"
)


def plain(app, req):
    from packages.core import bot_management as ledger
    from packages.core.private_hybrid import clean

    return bool(
        ledger.allowed(app, req)
        and _message_id(req.message_id)
        and req.text.strip()
        and clean("资料 " + req.text, app.settings, limit=1)
        and not (
            req.has_nonchat_segments
            or req.attachments
            or req.document_files
            or req.forward_ids
            or req.share_cards
            or req.has_quoted_share_card
            or req.has_private_share
            or req.quoted_text
            or req.reply_message_id is not None
        )
    )


def save(app, req, args):
    from . import quiz_cards
    from .quiz_rules import draft_day, draft_deadline
    from packages.core.agent_action_review import veto
    from packages.core.bot_management_planner import GROUP_NUM, resolve_admin_target

    raw = req.text.strip()
    if not (
        plain(app, req)
        and not req.mentioned_user_ids
        and app.db.get_state("features", "quiz", True)
        and args["request"] == raw
        and not veto(raw)
    ):
        raise QuizError("请由主人单独发送明确的出题要求，未保存草稿。")
    if req.kind == "private":
        groups = [integer(a or b) for a, b in GROUP_NUM.findall(raw)]
        if len(groups) != 1 or groups[0] not in app.groups:
            raise QuizError("私聊出题请在本条正文指定一个已授权的群号。")
        gid = groups[0]
        base = f"#竞猜 群 {gid}"
    else:
        resolve_admin_target(app, req, raw)
        gid = req.target_id
        base = "#竞猜"
    fields = {k: v for k, v in args.items() if k not in ("request", "directive")}
    directive = args["directive"].strip()
    if len(directive) < 2 or directive not in raw:
        raise QuizError("请核对主人本条出题要求。")
    body = GROUP_NUM.sub("\n", raw.replace(directive, "\n", 1))
    if fields["title"] not in body:
        raise QuizError("出题要求和题干必须分别来自本条原文。")
    allowed = {
        "choice": {"options"},
        "number": {"fee", "precision", "unit", "minimum", "maximum"},
        "time": {"fee", "date", "minimum", "maximum"},
        "duration": {"fee", "minimum", "maximum"},
    }
    if fields.keys() - {"kind", "title", "deadline"} - allowed[fields["kind"]]:
        raise QuizError("该题型不支持所选字段。")
    for key, value in fields.items():
        if key == "kind":
            continue
        for part in value if isinstance(value, list) else [value]:
            raw_part = str(part)
            if raw_part not in body or (
                raw_part.isdecimal() and not re.search(r"(?<!\d)" + raw_part + r"(?!\d)", body)
            ):
                raise QuizError("请只使用主人本条给出的题干、选项和规则。")
    now = datetime.fromtimestamp(app.quiz.clock(), BJ)
    if "date" in fields:
        fields["date"] = draft_day(fields["date"], now).isoformat()
    if "deadline" in fields:
        fields["deadline"] = draft_deadline(fields["deadline"], now)
    op = f"qq:{req.kind}:{req.target_id}:{req.user_id}:{req.message_id}"
    result = app.quiz.manage(gid, req.user_id, "save", fields, op)
    q = result["round"]
    return "\n".join(
        [
            f"【竞猜】{result['message']}",
            f"#{q['id']} {q['title']} · {quiz_cards.KINDS[q['kind']]}",
            quiz_cards.deadline(q),
            *quiz_cards.rules(q),
            *(f"{r['answer']}. {r['label']}" for r in q["distribution"]),
            f"发送 {base} 开盘 {q['id']} 查看预览。",
        ]
    )


async def _private(turn, args):
    if (
        not turn.allowed()
        or turn.req.kind != "private"
        or getattr(turn.req, "_autonomous_revision", None) is None
    ):
        return error("自主私聊授权已变化。")
    try:
        return dict(ok=True, receipt=save(turn.app.router, turn.req, args))
    except ValueError as exc:
        return error(str(exc) if isinstance(exc, QuizError) else "请核对群号、日期和竞猜参数。")


PRIVATE_DRAFT = Tool(
    "management",
    "draft_quiz",
    DESCRIPTION + "主人本条必须指定一个已授权的群号。",
    PROPERTIES,
    REQUIRED,
    _private,
    write=True,
)
