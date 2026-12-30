"""Render reminder results exclusively from verified snapshots."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Sequence

_WEEKDAYS = ("星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日")
_LEAD_ASK_RE = re.compile(
    r"提前(?:多久|多长时间|多少时间)|多久前|提前提醒|提前量|提前时间|提前(?:几|多少)(?:分钟|小时|天)|提醒时间|什么时候提醒"
)
_ADJECTIVAL_DDL_STATE_RE = re.compile(
    r"(?:(?:已(?:经)?|之前|原先|原本|先前|以前|现有|目前|当前)?(?:为你|帮你|替你|给你)?"
    r"(?:新增|新建|创建|添加|设置|设定|设|保存|记录|录入|写入|修改|更改|更新|完成|删除|取消|移除|加入清单)"
    r"(?:好|完|掉|了)?(?:过)?的)"
)
_OBJ_BRIDGE = r"(?:(?:把|将)[^，,。！？!?\n]{1,80})?"
_WRITE_CLAIM_RE = re.compile(
    r"(?:(?<!未)(?<!没)(?<!没有)(?<!尚未)已(?:经)?(?:为你|帮你|替你|给你)?(?:成功|顺利)?"
    + _OBJ_BRIDGE
    + r"(?:新增|新建|创建|添加|设置好?|设定|设好|设|保存好?|记好|记录好|录入|写入|加入(?:提醒|待办|ddl)?(?:清单|列表)|列入(?:提醒|待办|ddl)?(?:清单|列表)|修改|更改|更新|完成|删除|删掉|删了|删去|取消|移除)"
    r"|(?<!没)(?<!未)(?:提醒|待办|任务|ddl)[ \t]*已(?:经)?(?:为你|帮你|替你|给你)?(?:成功|顺利)?"
    + _OBJ_BRIDGE
    + r"(?:新增|新建|创建|添加|设置好?|设定|设好|设|保存好?|记好|记录好|录入|写入|加入(?:提醒|待办|ddl)?(?:清单|列表)|列入(?:提醒|待办|ddl)?(?:清单|列表)|修改|更改|更新|完成|删除|删掉|删了|删去|取消|移除)"
    r"|(?<!没)(?<!未)(?:设好|设置好|建好|改好|删好|保存好|记好|搞定)了?"
    r"|(?<!未)(?<!没)(?<!没有)(?:设置|设定|新增|创建|添加|保存|修改|更新|删除|完成)成功)",
    re.I,
)


def _strip_adjectival_ddl_state(text: str) -> str:
    """Remove adjectival phrases like '已设置的' / '已设置好的' / '之前设置好的' before checking write claims or contradictions."""
    return _ADJECTIVAL_DDL_STATE_RE.sub(" ", text or "")


def _format_local(timestamp: float, tz) -> str:
    dt = datetime.fromtimestamp(timestamp, tz)
    return f"{dt.strftime('%Y-%m-%d %H:%M %Z')}（{_WEEKDAYS[dt.weekday()]}）"


def _parse_offsets_json(raw: Any) -> list[int]:
    if isinstance(raw, list):
        return [int(v) for v in raw if isinstance(v, int) and not isinstance(v, bool)]
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return []
        if isinstance(data, list):
            return [int(v) for v in data if isinstance(v, int) and not isinstance(v, bool)]
    return []


def _format_row(row: dict[str, Any], tz, now: float) -> dict[str, Any]:
    due_at = float(row["due_at"])
    offsets = _parse_offsets_json(row.get("remind_minutes"))
    dt = datetime.fromtimestamp(due_at, tz)
    return {
        "id": int(row["id"]),
        "title": str(row["title"]),
        "due_at_local": _format_local(due_at, tz),
        "weekday": _WEEKDAYS[dt.weekday()],
        "remind_minutes": offsets,
        "overdue": due_at <= now,
    }


def _format_scheduled(due_at: float, offsets: list[int], tz, now: float) -> list[str]:
    result = []
    for offset in sorted(set(offsets), reverse=True):
        scheduled_at = due_at - offset * 60
        if scheduled_at >= now:
            result.append(_format_local(scheduled_at, tz))
    return result


def _collapse_write_entries(history: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only the latest successful write result per reminder id in final write order."""
    ordered: list[tuple[Any, dict[str, Any]]] = []
    pos_by_id: dict[Any, int] = {}
    for entry in history:
        if not isinstance(entry, dict) or not entry.get("ok"):
            continue
        action = entry.get("action")
        if action not in ("create", "edit", "complete", "delete"):
            continue
        rid = entry.get("id")
        if rid is not None and rid in pos_by_id:
            # Remove earlier state so the final write order reflects true current state.
            old_idx = pos_by_id.pop(rid)
            ordered[old_idx] = (None, {})
        pos_by_id[rid] = len(ordered)
        ordered.append((rid, entry))
    return [entry for rid, entry in ordered if rid is not None or entry]


def format_ddl_receipt(history: Sequence[dict[str, Any]]) -> str:
    """Deterministic plain-text receipt fallback when the model fails or returns empty after DDL calls."""
    lines: list[str] = []
    collapsed_writes = _collapse_write_entries(history)
    if collapsed_writes:
        for entry in collapsed_writes:
            action = entry.get("action")
            rid = entry.get("id")
            title = str(entry.get("title") or "").strip()
            due_local = str(entry.get("due_at_local") or "").strip()
            offsets = entry.get("remind_minutes")
            offsets_text = "、".join(str(v) for v in offsets) if isinstance(offsets, list) and offsets else ""
            if action in ("create", "edit"):
                verb = "已新增" if action == "create" else "已修改"
                parts = [f"{verb} DDL #{rid}" + (f"：{title}" if title else "")]
                if due_local:
                    parts.append(f"截止 {due_local}")
                if offsets_text:
                    parts.append(f"提前提醒 {offsets_text} 分钟")
                lines.append("，".join(parts) + "。")
            elif action in ("complete", "delete"):
                verb = "已完成" if action == "complete" else "已删除"
                parts = [f"{verb} DDL #{rid}" + (f"：{title}" if title else "")]
                if due_local:
                    parts.append(f"原截止 {due_local}")
                if offsets_text:
                    parts.append(f"原提前提醒 {offsets_text} 分钟")
                lines.append("，".join(parts) + "。")
        return "\n".join(lines)
    for entry in history:
        if not isinstance(entry, dict) or not entry.get("ok"):
            continue
        if entry.get("action") == "list":
            items = entry.get("items") or []
            if not items:
                lines.append("当前没有未完成的 DDL。")
            else:
                listed = [
                    f"#{item.get('id')} {item.get('title', '')}（截止 {item.get('due_at_local', '')}"
                    + (
                        "，提前提醒 " + "、".join(map(str, item["remind_minutes"])) + " 分钟"
                        if item.get("remind_minutes")
                        else ""
                    )
                    + "）"
                    for item in items[:10]
                    if isinstance(item, dict)
                ]
                suffix = (
                    f" 等共 {entry.get('total', len(items))} 项。"
                    if entry.get("total", len(items)) > 10
                    else "。"
                )
                lines.append("当前未完成的 DDL：" + "；".join(listed) + suffix)
    if lines:
        return "\n".join(lines)
    for entry in reversed(history):
        if isinstance(entry, dict) and not entry.get("ok") and entry.get("error"):
            return f"提醒操作未完成：{entry['error']}"
    return "提醒操作未完成，请稍后重试或使用 #ddl 命令。"


def ensure_ddl_receipt(answer: str, history: Sequence[dict[str, Any]]) -> str:
    """Render writes from committed rows, never a model-supplied id/title/date/action."""
    writes = _collapse_write_entries(history)
    text = (answer or "").strip()
    if writes:
        # Allow the existing compact single-reminder acknowledgement only
        # when it matches independently rendered values in every character.
        if len(writes) == 1 and writes[0].get("action") == "create":
            row = writes[0]
            due = str(row.get("due_at_local") or "")[:16]
            minutes = row.get("remind_minutes") or []
            if due and len(minutes) == 1:
                compact = f"已设 #{row.get('id')}，截止 {due}，提前{minutes[0]}分钟。"
                if re.sub(r"\s+", "", text) == re.sub(r"\s+", "", compact):
                    return answer
        return format_ddl_receipt(history)

    # The tool returns a complete list snapshot including total/truncation.
    # Render that snapshot directly instead of letting the model invent rows.
    listing = next(
        (e for e in reversed(history) if e.get("ok") and e.get("action") == "list" and "total" in e), None
    )
    if listing is not None:
        rendered = format_ddl_receipt([listing])
        text = text.removeprefix(rendered).strip()
        if history and not history[-1].get("ok"):
            return format_ddl_receipt([history[-1]]) + "\n" + rendered
        if re.search(r"哪个|哪一|几号|编号|几点|哪天|请确认", text) and re.search(r"[？?]", text):
            if _LEAD_ASK_RE.search(text):
                return rendered + "\n请确认要提前多久提醒？"
            if re.search(r"哪条|哪个|哪一|编号|几号", text):
                return rendered + "\n请确认要操作哪条提醒，编号是多少？"
            return rendered + "\n请确认这条提醒的截止日期是哪天、几点？"
        return rendered

    claim = _strip_adjectival_ddl_state(text)
    has_list = any(isinstance(e, dict) and e.get("ok") and e.get("action") == "list" for e in history)
    unverified_id = (
        not has_list
        and re.search(r"(?:#\s*\d+|第\s*\d+\s*号)", claim)
        and not re.search(r"[？?]|请确认|未执行|没有找到", claim)
    )
    if (
        unverified_id
        or _WRITE_CLAIM_RE.search(claim)
        or re.search(
            r"(?:我|到时(?:候)?|届时|准时|一定|到点|到期|按时)(?:会|将|一定|记得|准时|按时|再|去|帮你)*(?:提醒你|通知你|叫你|发提醒)|"
            r"(?:加到|放进|放入|加进)(?:提醒|待办)?(?:清单|列表)|(?:已|已经)(?:帮你)?记住|会在[^。！？\n]{0,40}(?:发送通知|提醒你)|"
            r"(?:我(?:刚|已经)?(?:把|将)|提醒\s*#\d+|#\s*\d+)[^。！？!?\n]{0,80}"
            r"(?:加入(?:提醒|待办)?(?:清单|列表)|删了|删掉|删除成功|完成了|改好了|修改成功|添加好了|安排好了)"
            r"|(?:已|已经|刚刚|成功)(?:为你|帮你|替你)?(?:加上|安排|建好|记下|搞定|存下|设定|设好|加好)"
            r"|(?:加入清单|更新|移除|删掉|标记完成|加入列表)(?:成功|好了)",
            claim,
        )
    ):
        if any(isinstance(e, dict) and not e.get("ok") for e in history):
            return format_ddl_receipt(history)
        return "本次未执行提醒写入操作。请确认任务、日期和具体几点，修改已有提醒时请同时说明编号和操作。"
    return answer
