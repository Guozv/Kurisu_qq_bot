"""Per-group smart auto-reply configuration, throttling, and LLM chime-in judge."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from packages.core.group_context import GroupLine, normalize_group_reply
from packages.core.group_view import GroupView
from packages.core.llm import LLMUnavailable

DEFAULT_COOLDOWN = 120
MIN_COOLDOWN = 10
MAX_COOLDOWN = 3600
DEFAULT_CHECK_INTERVAL = 25
MIN_CHECK_INTERVAL = 5
MAX_CHECK_INTERVAL = 600

AUTO_REPLY_HINT = (
    "提示：本轮群友没有直接 @ 你，你是看到群聊内容主动自然插话的。"
    "请像群里正常聊天一样简短自然接一句，不要问“你叫我干嘛”或生硬寒暄。"
)

_NAMESPACE = "autoreply"
_JUDGE_SYSTEM_PROMPT = (
    "你是 QQ 群里的牧濑红莉栖。当前没有人直接 @ 你或回复你，你需要判断这条最新群消息是否适合你自然插一句话。\n"
    "适合插话（REPLY）：\n"
    "- 群友在聊明显与你、AI、科学、游戏、CS、编程、日常吐槽或需要解答的问题相关，且你插一句会很自然有趣。\n"
    "- 话题是开放式的群内闲聊，没有排他性地只针对某一位在场群友。\n"
    "不适合插话（SKIP）：\n"
    "- 两个人明显在一对一连续对话、私事沟通，或用“你/他”明确指代另一位具体群友。\n"
    "- 单纯水群敷衍词或无意义短消息（如：哈哈、6、好的、+1、嗯、草、牛逼、睡觉了、表情包等）。\n"
    "- 自己或机器人刚说完话还没冷下来、发命令/刷屏、或拿不准是否该接话。\n"
    "拿不准时一律选择 SKIP。\n"
    "严格只输出一个英文单词：REPLY 或 SKIP，不要输出任何其他解释。"
)
logger = logging.getLogger(__name__)


def _clamp(value, default: int, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(low, min(high, value))


class AutoReplyStore:
    """Persist per-group auto-reply settings in SQLite and track runtime throttling."""

    def __init__(self, settings, db, *, clock=time.monotonic):
        self.settings = settings
        self.db = db
        self.clock = clock
        self._last_reply: dict[int, float] = {}
        self._last_check: dict[int, float] = {}

    def _key(self, group_id: int) -> str:
        return f"group:{int(group_id)}"

    def config(self, group_id: int) -> dict:
        raw = self.db.get_state(_NAMESPACE, self._key(group_id))
        if not isinstance(raw, dict):
            return {
                "enabled": False,
                "cooldown": DEFAULT_COOLDOWN,
                "check_interval": DEFAULT_CHECK_INTERVAL,
            }
        return {
            "enabled": bool(raw.get("enabled", False)),
            "cooldown": _clamp(raw.get("cooldown"), DEFAULT_COOLDOWN, MIN_COOLDOWN, MAX_COOLDOWN),
            "check_interval": _clamp(
                raw.get("check_interval"), DEFAULT_CHECK_INTERVAL, MIN_CHECK_INTERVAL, MAX_CHECK_INTERVAL
            ),
        }

    def enabled(self, group_id: int) -> bool:
        return bool(self.config(group_id)["enabled"])

    def set_enabled(self, group_id: int, enabled: bool) -> dict:
        cfg = self.config(group_id)
        cfg["enabled"] = bool(enabled)
        self.db.set_state(_NAMESPACE, self._key(group_id), cfg)
        return cfg

    def set_cooldown(self, group_id: int, seconds: int) -> dict:
        if isinstance(seconds, bool) or not isinstance(seconds, int) or not MIN_COOLDOWN <= seconds <= MAX_COOLDOWN:
            raise ValueError(f"冷却时间请设置在 {MIN_COOLDOWN}-{MAX_COOLDOWN} 秒之间。")
        cfg = self.config(group_id)
        cfg["cooldown"] = seconds
        self.db.set_state(_NAMESPACE, self._key(group_id), cfg)
        return cfg

    def set_check_interval(self, group_id: int, seconds: int) -> dict:
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, int)
            or not MIN_CHECK_INTERVAL <= seconds <= MAX_CHECK_INTERVAL
        ):
            raise ValueError(f"检测间隔请设置在 {MIN_CHECK_INTERVAL}-{MAX_CHECK_INTERVAL} 秒之间。")
        cfg = self.config(group_id)
        cfg["check_interval"] = seconds
        self.db.set_state(_NAMESPACE, self._key(group_id), cfg)
        return cfg

    def clear_group(self, group_id: int) -> None:
        gid = int(group_id)
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM state WHERE namespace=? AND key=?", (_NAMESPACE, self._key(gid)))
        self._last_reply.pop(gid, None)
        self._last_check.pop(gid, None)

    def enabled_groups(self, allowed_groups) -> list[int]:
        return [int(gid) for gid in allowed_groups if self.enabled(int(gid))]

    def can_check(self, group_id: int) -> bool:
        gid = int(group_id)
        cfg = self.config(gid)
        if not cfg["enabled"]:
            return False
        now = self.clock()
        last_rep = self._last_reply.get(gid)
        if last_rep is not None and (now - last_rep) < cfg["cooldown"]:
            return False
        last_chk = self._last_check.get(gid)
        if last_chk is not None and (now - last_chk) < cfg["check_interval"]:
            return False
        return True

    def mark_checked(self, group_id: int) -> None:
        self._last_check[int(group_id)] = self.clock()

    def mark_replied(self, group_id: int) -> None:
        gid = int(group_id)
        now = self.clock()
        self._last_reply[gid] = now
        self._last_check[gid] = now


def parse_judge_decision(text: str) -> bool:
    if not isinstance(text, str):
        return False
    stripped = text.strip()
    if not stripped:
        return False
    first = stripped.split()[0].strip("`\"'.,!?;:。，！？：；、()[]（）")
    return first.casefold() == "reply"


def _format_stamp(stamp, zone) -> str:
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0:
        ts = stamp / 1000 if stamp >= 1_000_000_000_000 else stamp
        return f"[{datetime.fromtimestamp(ts, tz=zone).strftime('%H:%M')}] "
    return ""


def format_judge_context(scope, req, group_context, timezone: str, *, profiles=None) -> str:
    zone = ZoneInfo(timezone)
    group_view = GroupView(scope.bot_id, req.user_id)
    raw_messages = tuple(group_context.messages) if group_context and group_context.messages else ()
    current_mid = str(req.message_id) if req.message_id is not None else ""
    lines: list[str] = []
    for item in raw_messages[-14:]:
        mid = str(item.get("message_id") or "")
        if current_mid and mid == current_mid:
            continue
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        uid = item.get("speaker_id")
        is_bot = item.get("role") == "assistant" or uid == scope.bot_id
        target = item.get("reply_to_speaker_id")
        if is_bot:
            clean = normalize_group_reply(text, scope.bot_id, target).strip()
            if not clean:
                continue
            row = GroupLine(scope.bot_id, "", clean, target, mid, True)
        else:
            mentions = tuple(item.get("mentioned_speaker_ids") or ())
            row = GroupLine(uid, str(item.get("speaker_name") or ""), text.strip(), target, mid, False, mentions)
            group_view.remember(row)
        lines.append(_format_stamp(item.get("time"), zone) + group_view.line(row, 260))

    lines = lines[-12:]
    total_chars = sum(len(line) + 1 for line in lines)
    while lines and total_chars > 2500:
        removed = lines.pop(0)
        total_chars -= len(removed) + 1

    latest = GroupLine(req.user_id, str(req.nickname or req.user_id)[:100], req.text.strip()[:500])
    latest_line = group_view.line(latest, 500)
    profile_context = ""
    if profiles is not None and scope.kind == "group":
        profile_context = profiles.render_context(
            scope.target_id,
            group_view,
            "\n".join([*lines, str(req.quoted_text or ""), latest_line]),
            active_uids=(req.user_id, *group_view.members.keys()),
            compact=True,
        )
    sections = []
    if lines:
        sections.append("近期群聊片段：\n" + "\n".join(lines))
    if profile_context:
        sections.append(profile_context)
    if req.quoted_text:
        sections.append("该消息引用的内容：\n" + str(req.quoted_text).strip()[:300])
    sections.append("最新待判断的群消息（未直接 @ 你）：\n" + latest_line)
    return "\n\n".join(sections)


async def should_auto_reply(chat, scope, req, *, group_context=None) -> bool:
    """Decide whether Kurisu should chime in on an unaddressed group message."""
    active_backend = chat.backends.resolve(scope)
    context_text = format_judge_context(
        scope,
        req,
        group_context,
        chat.settings.timezone,
        profiles=getattr(chat, "profiles", None),
    )
    messages = [
        {"role": "system", "content": _JUDGE_SYSTEM_PROMPT},
        {"role": "user", "content": context_text},
    ]
    try:
        if active_backend == "gpt":
            if not chat.db.get_state("features", "gpt", chat.settings.chatgpt_chat_enabled):
                return False
            if chat.gpt_llm is None or not chat.gpt_llm.configured:
                return False
            raw = await asyncio.wait_for(chat.gpt_llm.complete(messages), timeout=30.0)
        else:
            raw = await asyncio.wait_for(
                chat.llm.complete(messages, max_tokens=16, temperature=0.1, thinking="disabled"),
                timeout=15.0,
            )
    except (LLMUnavailable, TimeoutError, Exception) as exc:
        logger.warning("Auto-reply judge failed: %s", type(exc).__name__)
        return False
    return parse_judge_decision(raw)
