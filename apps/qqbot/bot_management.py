"""Owner-only QQ administration. A proposal is inert until its own private receipt is known."""

from __future__ import annotations

import asyncio
import json
import logging

from packages.core import bot_management as ledger
from packages.core.bot_management_actions import (
    describe,
    execute_admin_action,
    inverse,
    safe_direct,
    snapshot,
)
from packages.core.bot_management_planner import CONFIRM, UNDO, eligible, plan_admin_changes
from packages.core.message_images import _message_id
from packages.core.profile_memory import ProfileError
from packages.core.reasoning_turn import mark_operation

log = logging.getLogger(__name__)


async def _private(app, req, text, key=""):
    if not ledger.allowed(app, req):
        return None
    try:
        async with asyncio.timeout(20):
            result = await app.chat.media.napcat.send("private", req.user_id, text)
        mid = _message_id(result.get("message_id")) if isinstance(result, dict) else None
        if mid:
            ledger.delivered(app, key, mid)
            return "已发送到主人私聊，请在那里核对。"
    except Exception as exc:
        log.warning("Owner management delivery failed (%s)", type(exc).__name__)
    return "私聊回执不明，没有执行管理操作。请先核对 QQ。"


async def _execute(app, req, steps, key, stamp, *, origin=0, undo=False):
    completed = []
    reverse = []
    try:
        if snapshot(app, steps) != stamp or not ledger.allowed(app, req):
            raise ProfileError("权限、目标或配置已变化，请重新预览。")
        for i, step in enumerate(steps):
            if not ledger.allowed(app, req):
                raise ProfileError("授权已变化，剩余操作已停止。")
            p = step["params"]
            if origin and (
                origin not in app.groups
                or str(p.get("group")) != str(origin)
                or app.blacklist.blocked(origin, req.user_id)
            ):
                raise ProfileError("原群授权已变化，操作已终止。")
            if not undo:
                summary = describe(app, step)
                previous = inverse(app, step)
            msg = await execute_admin_action(app, step, f"{key}-{i}", reverting=undo)
            if undo:
                completed.append(msg)
            else:
                completed.append(summary + " · " + msg)
                if previous:
                    reverse.append(previous)
        if undo or len(reverse) != 1 or len(steps) != 1 or not safe_direct(steps[0]):
            reverse = []
        after = snapshot(app, steps) if reverse else ""
        ledger.finish(
            app,
            key,
            "reverted" if undo else "done",
            steps,
            after,
            {"original": steps, "reverse": reverse} if reverse else None,
        )
        req._admin_committed = True
        if undo:
            return "已撤销最近一次修改。"
        return "\n".join(completed) + ("\n十分钟内可说「撤销刚才的修改」。" if reverse else "")
    except (ProfileError, ValueError) as exc:
        ledger.finish(app, key, "failed", steps)
        return "\n".join(
            completed
            + [
                f"已完成 {len(completed)}/{len(steps)}，后续已停止。"
                + (
                    str(exc)[:140]
                    if isinstance(exc, ProfileError) and req.kind == "private"
                    else "请核对配置或权限。"
                )
            ]
        )
    except BaseException as exc:
        ledger.finish(app, key, "uncertain", steps)
        if not isinstance(exc, Exception):
            raise
        log.warning("Management outcome uncertain (%s)", type(exc).__name__)
        return f"已确认 {len(completed)} 项，其余执行结果待核对，不自动重发。"


async def _route(app, req, confirm, undo):
    if ledger.seen(app, req):
        return "这条管理请求已经受理，未重复执行。"
    if confirm:
        row = ledger.get_pending(app, req, (confirm[2] or "").lower())
        cancel = confirm[1].startswith("取消")
        ledger.claim(app, req, row, cancel)
        if cancel:
            return "已取消操作预览。"
        steps = json.loads(row["actions"])
        return await _execute(app, req, steps, row["id"], row["snapshot"], origin=row["origin"])
    if undo:
        record = ledger.latest_undo(app, req)
        data = json.loads(record["actions"])
        if snapshot(app, data["original"]) != record["snapshot"]:
            return "设置已变化，未覆盖后续修改。"
        inverse_actions = data["reverse"]
        if len(inverse_actions) > 1 or any(not safe_direct(s) for s in data["original"]):
            return "这项操作需要重新确认，请在原管理范围明确指定要恢复的设置。"
        stamp = snapshot(app, inverse_actions)
        key = ledger.new(app, req, inverse_actions, stamp)
        return await _execute(app, req, inverse_actions, key, stamp, origin=ledger.scope(req), undo=True)
    plan = await plan_admin_changes(app, req)
    return await apply_plan(app, req, plan)


async def apply_plan(app, req, plan):
    """Call only while holding bot_admin_lock, after validating the current owner turn."""
    if plan is None or not ledger.allowed(app, req):
        return None
    if plan.remember:
        ledger.remember(app, req, plan.remember)
    if plan.answer:
        if req.kind == "group" and plan.private:
            key = ledger.new(app, req, [{"action": "bot.query"}], "")
            answer = await _private(app, req, plan.answer)
            ledger.finish(
                app,
                key,
                "done" if answer and answer.startswith("已发送") else "uncertain",
                [{"action": "bot.query"}],
            )
            return answer
        return plan.answer
    steps = plan.actions
    if req.mentioned_user_ids and any(s["action"] != "ui.member.setting" for s in steps):
        return "消息还提到了其他成员，请单独发送要修改的群设置。"
    origin = ledger.scope(req)
    if origin and any(str(s["params"].get("group")) != str(origin) for s in steps):
        return "群内仅支持管理本群。"
    stamp = snapshot(app, steps)
    if not plan.confirm and len(steps) == 1 and safe_direct(steps[0]):
        key = ledger.new(app, req, steps, stamp)
        return await _execute(app, req, steps, key, stamp, origin=origin)
    ttl = 90 if any(s["action"] == "ui.group.reset" for s in steps) else ledger.WINDOW
    lines = [describe(app, s) for s in steps]
    text = "请核对以下操作，尚未执行。\n" + "\n".join(lines)
    if len(text) > 2750:
        return "预览太长，请拆分为多次操作。"
    key = ledger.new(app, req, steps, stamp, preview=True, window=ttl)
    text += f"\n{ttl} 秒内回复「确认管理 {key}」或「取消管理 {key}」，也可引用本条回复「确认」。"
    if req.kind == "group":
        return await _private(app, req, text, key)
    req.management_receipt = key
    return text


async def handle(app, req):
    text = req.text.strip()
    confirm = CONFIRM.fullmatch(text)
    if confirm and not ("管理" in confirm[1] or confirm[2] or req.reply_message_id):
        return
    undo = UNDO.fullmatch(text)
    if not confirm and not undo and (req.kind == "group" or not eligible(text)):
        return
    if not ledger.allowed(app, req):
        return
    if (
        not _message_id(req.message_id)
        or req.attachments
        or req.share_cards
        or req.document_files
        or req.forward_ids
    ):
        return
    if not confirm and (req.reply_message_id or req.quoted_text or req.has_nonchat_segments):
        return
    if not getattr(app, "bot_admin_lock", None):
        app.bot_admin_lock = asyncio.Lock()
        ledger.install(app)
    try:
        async with app.bot_admin_lock:
            if not ledger.allowed(app, req):
                return
            if confirm and "管理" not in confirm[1] and not confirm[2]:
                try:
                    ledger.get_pending(app, req, "")
                except ProfileError:
                    return
            result = await _route(app, req, confirm, undo)
            if result:
                mark_operation()
            return result
    except ProfileError as exc:
        return str(exc)[:150]
    except (ValueError, TypeError):
        return "参数无法核对，请在管理页检查操作。"
    except Exception as exc:
        log.warning("Management failed (%s)", type(exc).__name__)
        return "管理请求未完成，请在操作记录中核对。"
