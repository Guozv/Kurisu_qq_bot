"""QQ quiz commands and receipt-bound shortcuts, independent of chat turns."""
import re
from datetime import datetime

from apps.qqbot.quiz_draft import KINDS, draft, natural_request
from apps.qqbot.registry import BackgroundTaskSpec, PluginSpec
from packages.core import quiz_cards
from packages.core.qq_commands import split_command
from packages.core.quiz_rules import BJ, QuizError


HELP = """群竞猜 · 无需 @，竞猜币仅供群内娱乐
#竞猜 查看本群题目，#竞猜 12 查看规则和自己的参与记录。
#竞猜 12 A 100 选 A 投入 100。#竞猜 追加 12 50、#竞猜 修改 12 B 100、#竞猜 撤回 12 均须在封盘前操作。
#竞猜 13 1250 猜数字，#竞猜 14 23:42 猜时刻，#竞猜 15 1:23:45 猜时长。时刻按北京时间，可带日期。时长用 分:秒 或 时:分:秒。
引用本群开盘公告可直接发送 A 100、1250、23:42 或 1:23:45。
选择题猜中者按投入分奖池，无人猜中则退回。其余题按统一入场费参与，误差最小者获奖，并列平分。
首次成功参与获得 1000 竞猜币。#竞猜 余额 查看可用和锁定金额。总资产不足 100 时每天可用 #竞猜 救济 补到 100。
#竞猜 流水、#竞猜 战绩 查看本人近期记录。#竞猜 排行 [财富/盈利/胜率/场次]，胜率榜须满 10 场。"""
OWNER_HELP = """
主人在群内只管理本群。私聊时每条命令都要指定群，例如 #竞猜 群 123456 开盘 12。
#竞猜 出题 选择 今晚谁赢 | NAVI | Vitality
#竞猜 出题 数字 观众人数 | 单位 人 | 精度 0 | 范围 0 5000 | 入场 100
#竞猜 出题 时刻 几点到达 | 日期 明天
#竞猜 出题 时长 比赛用时 | 截止 明天 20:00
也可说“帮我建个竞猜：今晚谁赢？NAVI 还是 Vitality，今晚 21:00 截止”。仅生成草稿。
#竞猜 编辑 12 题目 新题目 | 截止 2028-12-31 20:00（截止 手动 可取消自动封盘）
#竞猜 开盘 12、#竞猜 封盘 12、#竞猜 结算 12 A、#竞猜 取消 12。开盘、结算、取消均须核对预览后按提示确认。"""

BOARDS = {"财富": "wealth", "盈利": "profit", "胜率": "rate", "场次": "plays"}
STATUS = {"draft": "草稿", "open": "进行中", "closed": "已封盘", "settled": "已结算", "cancelled": "已取消"}
LABEL = {v: k for k, v in KINDS.items()}
ADMIN = {"出题", "编辑", "设置", "开盘", "封盘", "结算", "取消", "确认"}
# A shortcut must consume the entire message. A quote's visible text is never authoritative.
SHORTCUT = re.compile(
    r"[A-Ha-h]\s+[0-9]{1,12}|[+-]?[0-9]{1,20}(?:\.[0-9]{1,8})?"
    r"|(?:[0-9]{4}-[0-9]{2}-[0-9]{2}\s+)?[0-9]{1,8}[:：][0-9]{2}(?:[:：][0-9]{2})?"
)


def argument(app, req):
    command, args = split_command(req.text)
    if command == "竞猜":
        return args.strip()
    if command or req.bot_id != app.settings.bot_qq or req.user_id == req.bot_id:
        return None
    text = req.text.strip()
    if (req.user_id == app.settings.owner_qq and (req.kind == "private" or req.explicit_at)
            and (result := natural_request(text)) is not None):
        if not app.db.get_state("features", "bot_management", True):
            return "自然语言管理已关闭"
        return result
    if (req.kind == "group" and req.reply_message_id is not None and SHORTCUT.fullmatch(text)
            and req.target_id in app.groups and not app.blacklist.blocked(req.target_id, req.user_id)):
        qid = app.quiz.quoted(req.target_id, req.reply_message_id)
        if qid is not None:
            return f"{qid} {text}"
    return None


def hidden_from_history(app, gid, message):
    text = message["text"].strip()
    if message["role"] == "assistant":
        return text.startswith("【竞猜】")
    if split_command(text)[0] == "竞猜":
        return True
    if message["speaker_id"] == app.settings.owner_qq and natural_request(text) is not None:
        return True
    reply = message["reply_to_message_id"]
    return bool(reply and SHORTCUT.fullmatch(text) and app.quiz.quoted(gid, reply) is not None)


def guide(owner):
    return HELP + (OWNER_HELP if owner else "")


def _title(q):
    return f'#{q["id"]} {q["title"]} · {LABEL[q["kind"]]} · {STATUS[q["status"]]}'


def _detail(q):
    rows = [_title(q), quiz_cards.deadline(q), f'{q["count"]} 人参与，奖池 {q["pool"]}', *quiz_cards.rules(q)]
    for d in q["distribution"]:
        line = f'{d["answer"]}. {d["label"]} · {d["count"]} 人 / {d["amount"]} 币'
        if d["amount"]:
            line += f' · 含本金 {d["multiplier"]} 倍'
        rows.append(line)
    if q.get("mine"):
        rows.append(f'我的答案 {q["mine"]["answer"]}，投入 {q["mine"]["amount"]}')
    if q["status"] == "open":
        rows.append(f'参与示例 #竞猜 {q["id"]} {quiz_cards.example(q)}')
    if q["status"] == "settled":
        rows.append(f'答案 {quiz_cards.answer(q)}，获奖 {q["winners"]} 人')
        if q["nearest"]:
            rows.append(f'最小误差 {q["nearest"]}')
        rows.extend(f'{p["name"]} · {p["answer"]} · 获得 {p["payout"]}' for p in q["top"][:5])
    return "\n".join(rows)


def _read(store, gid, uid, words, owner):
    action = words[0] if words else "列表"
    if action in {"排行", "排行榜"}:
        label = words[1] if len(words) > 1 else "财富"
        if label not in BOARDS or len(words) > 2:
            return "用法 #竞猜 排行 [财富/盈利/胜率/场次]"
        view = store.view(gid, uid=uid, board=BOARDS[label])
        rows = [label + "榜" + ("（满 10 场）" if label == "胜率" else "")]
        for u in view["board"]:
            value = str(u[BOARDS[label]]) + ("%" if label == "胜率" else "")
            rows.append(f'{u["rank"]}. {u["name"]} · {value}')
        rows.append(f'我的排名 {view["rank"] or "暂无"}')
        return "\n".join(rows)
    if len(words) > 1:
        return "请发送 #help 竞猜 查看用法。"
    if action in {"余额", "战绩", "流水"}:
        view = store.view(gid, uid=uid)
        u = view["account"]
        if not u:
            return "尚未开户，首次成功参与将获得 1000 竞猜币。"
        if action == "余额":
            return f'可用 {u["balance"]}，锁定 {u["locked"]}，总资产 {u["wealth"]} 竞猜币。'
        if action == "流水":
            rows = ["我的竞猜币流水（最近 10 条，北京时间）"]
            for entry in view["ledger"][:10]:
                stamp = datetime.fromtimestamp(entry["at"], BJ).strftime("%m-%d %H:%M")
                qid = f' #{entry["qid"]}' if entry["qid"] else ""
                rows.append(f'{stamp}{qid} {entry["reason"]} {entry["delta"]:+d}，余额 {entry["balance"]}')
            return "\n".join(rows)
        rows = [f'{u["plays"]} 场，获奖 {u["wins"]} 场，胜率 {u["rate"]}%，'
                f'净收益 {u["profit"]}，最佳单期收益 {u["best"]}']
        for h in view["history"][:10]:
            change = f'，净收益 {h["net"]}' if h["status"] == "settled" else ""
            rows.append(f'#{h["qid"]} {h["title"]} · {h["answer"]} / {h["amount"]} · {STATUS[h["status"]]}{change}')
        return "\n".join(rows)
    if action == "列表":
        view = store.view(gid, admin=owner)
        rows = []
        for q in view["rounds"]:
            if q["status"] in {"draft", "open", "closed"}:
                hint = " · " + quiz_cards.deadline(q) if q["status"] == "open" else ""
                rows.append(_title(q) + hint)
        return "\n".join(rows or ["本群暂无进行中的竞猜。"]) + "\n#竞猜 题号 查看详情，#help 竞猜 查看玩法。"
    if action.isdecimal():
        detail = store.view(gid, uid=uid, qid=action, admin=owner)["detail"]
        return _detail(detail) if detail else "本群没有这道竞猜。"
    return "请发送 #help 竞猜 查看用法。"


def _manage(store, gid, uid, body, op_id, base):
    parts = body.split(maxsplit=2)
    action = parts[0]
    if len(parts) == 1:
        return "请补充题目、题号或确认口令，发送 #help 竞猜 查看用法。"
    if action == "确认":
        if len(parts) != 2:
            return "请按预览提示发送完整的确认口令。"
        return store.manage(gid, uid, "confirm", {"token": parts[1]}, op_id)["message"]
    if action == "出题":
        payload = draft(body.split(maxsplit=1)[1])
        verb = "save"
    else:
        verb = {"编辑": "save", "设置": "save", "开盘": "open", "封盘": "close",
                "结算": "settle", "取消": "cancel"}[action]
        if (len(parts) == 3) != (verb in {"save", "settle"}):
            return "请核对参数，结算时须指定答案，例如 #竞猜 结算 12 A。"
        q = store.view(gid, qid=parts[1], admin=True)["detail"]
        if not q:
            return "本群没有这道竞猜。"
        payload = {"id": q["id"], "version": q["version"]}
        if verb == "settle":
            payload["answer"] = parts[2].replace("：", ":")
        elif verb == "save":
            payload = draft(parts[2], q)
    result = store.manage(gid, uid, verb, payload, op_id)
    if verb == "close":
        return result["message"]
    q = result["round"]
    if verb == "save":
        return f'{result["message"]}\n{_detail(q)}\n发送 {base} 开盘 {q["id"]} 查看预览。'
    rows = [f"群 {gid} · {action}预览", result["message"], _detail(q)]
    if verb == "cancel":
        rows.append(f'取消后将退回全部投入，共 {q["pool"]} 竞猜币。')
    if preview := result["preview"]:
        rows.append(f'答案 {preview["answer"]}，获奖 {preview["winners"]} 人，奖池 {preview["pool"]}')
        if preview["nearest"]:
            rows.append(f'最小误差 {preview["nearest"]}')
        if not preview["winners"]:
            rows.append("无人猜中，将退回全部投入。")
        entries = sorted(preview["entries"], key=lambda e: (e["winner"], e["payout"]), reverse=True)
        for e in entries[:10]:
            rows.append(f'{e["name"]} · {e["answer"]} · 返还 {e["payout"]}，净收益 {e["net"]}')
        if len(entries) > 10:
            rows.append("优先列出获奖者，仅显示前 10 人，完整明细请查看管理页。")
    rows.append(f'请在 5 分钟内确认\n{base} 确认 {result["token"]}')
    return "\n".join(rows)


def _execute(ctx, body):
    req, store = ctx.request, ctx.router.quiz
    uid = req.user_id
    owner = uid == ctx.settings.owner_qq
    if body == "自然语言管理已关闭":
        return "自然语言管理已关闭，请使用 #竞猜 出题 或管理网页。"
    if body in {"帮助", "?", "help"}:
        return guide(owner)
    if req.kind == "private":
        match = re.fullmatch(r"群\s*([0-9]{1,19})(?:\s+(.+))?", body, re.S)
        if not owner or not match:
            return "私聊请指定允许群，例如 #竞猜 群 123456 出题 选择 今晚谁赢 | NAVI | Vitality。"
        gid, body = int(match[1]), match[2] or ""
        if gid not in ctx.allowed_groups:
            return "该群不在允许名单内。"
        base = f"#竞猜 群 {gid}"
    else:
        gid, base = req.target_id, "#竞猜"
        if body.startswith("群"):
            return "群内只能操作本群，请省略群号。"
    words = body.split()
    cmd = words[0] if words else ""
    if cmd.isdecimal() and len(words) >= 2 and words[1] in {"追加", "修改", "撤回"}:
        words[0], words[1] = words[1], words[0]
        cmd = words[0]
    action = {"撤回": "withdraw", "修改": "change", "追加": "add", "救济": "relief"}.get(cmd)
    if cmd.isdecimal() and len(words) > 1:
        action = "bet"
    if not action and cmd not in ADMIN:
        return _read(store, gid, uid, words, owner and req.kind == "private")
    if cmd in ADMIN and not owner:
        return "仅主人可以管理竞猜。"
    if action and req.kind != "group":
        return "请本人在目标群中参与竞猜，私聊仅供管理和查询。"
    if not req.message_id:
        return "无法识别 QQ 消息编号，请重新发送。"
    op_id = f"qq:{req.kind}:{req.target_id}:{uid}:{req.message_id}"
    if cmd in ADMIN:
        return _manage(store, gid, uid, body, op_id, base)
    params = words if action == "bet" else words[1:]
    if len(params) not in {"bet": (2, 3), "change": (2, 3), "add": (2,), "withdraw": (1,), "relief": (0,)}[action]:
        return "参数不完整或多余，请发送 #help 竞猜 查看用法。"
    qid = params[0] if params else None
    answer, amount = "", None
    if action in {"bet", "change"}:
        answer = params[1].replace("：", ":")
        if len(params) == 3:
            if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", answer):
                answer += " " + params[2].replace("：", ":")
            else:
                amount = params[2]
    elif action == "add":
        amount = params[1]
    return store.play(gid, uid, req.nickname, action, qid, answer, amount, op_id)


async def handle(ctx, command, argument):
    req = ctx.request
    if (req.forward_ids or req.has_nonchat_segments or req.attachments or req.share_cards
            or req.document_files or req.mentioned_user_ids):
        return "请单独发送竞猜文字，勿附带转发、文件或其他人的 @。"
    if len(argument) > 1500:
        return "竞猜命令过长。"
    try:
        return _execute(ctx, argument)
    except QuizError as exc:
        return str(exc)
    except ValueError:
        return "请检查题型、选项、日期和规则，发送 #help 竞猜 查看示例。"


async def tick(app):
    app.quiz.tick()


PLUGIN = PluginSpec("quiz", "本群竞猜与竞猜币排行", {"竞猜": "查看题目、参与竞猜、查询战绩"}, handle,
                    background_tasks=(BackgroundTaskSpec("deadline", 5, tick, run_when_disabled=True),))
