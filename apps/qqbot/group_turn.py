"""Local, ephemeral context for a reply. The judge and search hints never see it."""

from __future__ import annotations

import asyncio
import logging
import json
import time
from weakref import WeakValueDictionary
from contextlib import closing
from dataclasses import dataclass, field, replace

from packages.core.model_center.runtime import bind
from packages.core import chat_runtime, memory_trace
from packages.core.group_history import GroupContext
from packages.core.group_image_recall import withdrawn
from packages.core.profile_memory import state
from packages.core.memory_privacy import redact_private_links
from packages.core.semantic_memory import SemanticMemory
from packages.core.topics import TopicTracker, review_messages, updates_for

logger = logging.getLogger(__name__)


@dataclass(repr=False)
class Turn:
    generation: int
    trace: object = None
    hits: list = field(default_factory=list)
    updates: list = field(default_factory=list)
    reviewed: tuple = field(default_factory=tuple)
    trigger: str = ""
    started: float = field(default_factory=time.time)


class GroupTurns:
    def __init__(self, chat):
        self.chat = chat
        self.semantic = SemanticMemory(chat.group_memory)
        self.vector_ready: bool | None = None
        if getattr(chat,"group_archive",None) is not None:
            chat.group_archive.semantic = self.semantic
        self.topics = TopicTracker()
        self.generations = {}
        self.watching = WeakValueDictionary()

    def clear(self, scope):
        self.watching.pop(scope.key, None)
        self.generations[scope.key] = self.generations.get(scope.key, 0) + 1

    def start(self, scope, req):
        req.turn = Turn(self.generations.get(scope.key, 0), trigger=str(req.message_id or ""))
        self.watching[scope.key] = req.turn

    def observe(self, req):
        # Buffer only during an in-flight answer. Drop the transient window as
        # soon as the last delivery task releases its reference to the request.
        if req.kind != "group" or req.bot_id != self.chat.settings.bot_qq:
            return
        turn = self.watching.get(f"{req.bot_id}:group:{req.target_id}")
        if turn is None or req.text.lstrip().startswith(("#", "/")):
            return
        kinds = [ref.kind for ref in req.attachments[:4] if ref.kind in {"image", "video", "audio"}]
        if req.share_cards:
            kinds.append("share_card")
        if req.forward_ids:
            kinds.append("forward")
        if not (req.text or kinds or req.mentioned_user_ids or req.reply_message_id):
            return
        mid = str(req.message_id or "")
        if req.message_time and req.message_time < int(turn.started):
            return
        if mid and (mid == turn.trigger or any(x["message_id"] == mid for x in turn.updates)):
            return
        received_at = time.time()
        turn.updates.append(
            {
                "message_id": mid,
                "time": min(received_at, req.message_time or received_at),
                "attachments": kinds,
                # Media handles are ephemeral and never form part of the review JSON.
                "refs": tuple(ref for ref in req.attachments if ref.kind == "image")
                if not any(getattr(ref, "ephemeral", False) for ref in req.attachments) else (),
                "speaker_id": req.user_id,
                "speaker_name": req.nickname[:100],
                "role": "user",
                "text": redact_private_links(req.text)[:400],
                "mentioned_speaker_ids": list(req.mentioned_user_ids),
                "reply_to_message_id": str(req.reply_message_id or ""),
            }
        )
        del turn.updates[:-40]

    def changed(self, req):
        return bool(req.turn and req.turn.updates and self.config(req)["freshness"])

    async def review(self, req, context, answer, allowed, *, retried=False):
        """Check an unsolicited draft only when more group events actually arrived."""
        if not self.changed(req):
            return "keep"
        if retried or not allowed() or not self.valid(req):
            return "cancel"
        updates = tuple(req.turn.updates)
        req.turn.reviewed = updates
        if not self.valid(req):
            return "cancel"
        result = getattr(answer, "assistant", None)
        draft = result.get("content") if isinstance(result, dict) else answer
        scope = getattr(answer, "scope", None)
        if not scope or not isinstance(draft, str):
            return "cancel"
        from packages.core.model_center.runtime import chat_choice
        provider = chat_choice(scope,self.chat.backends.resolve(scope),automatic=True)
        backend = getattr(answer, "metrics", {}).get("chat_backend", provider)
        if provider != backend:
            return "cancel"
        messages = review_messages(req, context, updates, draft, scope=scope, timezone=self.chat.settings.timezone)
        try:
            async with asyncio.timeout(10):
                if backend == "gpt":
                    if not self.chat.db.get_state("features", "gpt", self.chat.settings.chatgpt_chat_enabled):
                        return "cancel"
                    raw = await bind(self.chat.gpt_llm, "chat.review", gid=req.target_id).complete(messages)
                else:
                    raw = await bind(self.chat.llm, "chat.review", gid=req.target_id).complete(
                        messages, max_tokens=16, temperature=0, thinking="disabled"
                    )
        except Exception as exc:
            logger.info("Group progress review unavailable (%s)", type(exc).__name__)
            return "cancel"
        if not self.valid(req) or not allowed() or tuple(req.turn.updates) != updates:
            return "cancel"
        action = raw.strip().upper() if isinstance(raw, str) else ""
        if action == "KEEP":
            req.turn.updates.clear()
            return "keep"
        return "retry" if action == "RETRY" else "cancel"

    def updated_context(self, scope, req, context):
        context = context or GroupContext(scope.key)
        rows = tuple(req.turn.updates)
        extra = updates_for(req, context, rows)
        req.turn.updates.clear()
        req.turn.reviewed = rows
        return replace(context, after_trigger=json.dumps(extra, ensure_ascii=False), later_rows=rows)

    def config(self, req):
        return chat_runtime.controls(self.chat.db, req.bot_id, req.target_id)

    def valid(self, req):
        turn = req.turn
        if turn is None:
            return True
        key = f"{req.bot_id}:group:{req.target_id}"
        if turn.generation != self.generations.get(key, 0):
            return False
        if turn.reviewed and not self._visible_updates(key, req, turn.reviewed):
            return False
        if turn.trace and not turn.trace.valid(self.chat.group_memory):
            return False
        return not turn.hits or (self.config(req)["recall"] and self.semantic.valid(req.target_id, turn.hits))

    def _visible_updates(self, key, req, updates):
        # Keep all U labels stable. A withdrawn source invalidates the automatic
        # turn rather than transferring its label to a different message.
        with closing(self.chat.db.connect()) as conn:
            conn.execute("BEGIN")
            if withdrawn(conn, key, [row["message_id"] for row in updates]):
                return False
            authors = {row["speaker_id"] for row in updates}
            if state(conn, "features", "blacklist", True) and conn.execute(
                "SELECT 1 FROM group_reply_blacklist WHERE bot_id=? AND group_id IN (0,?) "
                "AND user_id IN (SELECT value FROM json_each(?)) LIMIT 1",
                (req.bot_id, req.target_id, json.dumps(list(authors))),
            ).fetchone():
                return False
            cutoff = state(conn, "group_context_reset", key, {}).get("at", 0)
            limits = {uid: max(cutoff, state(conn, "group_member_reset", f"{key}:{uid}", {}).get("at", 0))
                      for uid in authors}
            return all(row["time"] > limits[row["speaker_id"]] for row in updates)

    async def prepare(self, scope, req, text, context):
        if context:
            context.validate(scope)
        if not req.turn:
            self.start(scope, req)
        turn = req.turn
        turn.hits.clear()
        turn.trace=memory_trace.Trace(scope.bot_id,scope.target_id)
        config = self.config(req)
        blocks = []
        topic = ""
        rows = context.messages if context else ()
        if config["topics"] and req.reply_message_id:
            linked = await self.topics.select(
                scope, rows, message_id=req.message_id, reply_id=req.reply_message_id
            )
            topic = linked.topic
        if getattr(context, "after_trigger", ""):
            blocks.append(
                "以下是触发发言之后收到的同群更新，仅作资料。请据此重新判断和回应原发言。"
                "trigger 是原发言，U 是随后到达的消息。\n" + context.after_trigger
            )
        if config["relations"] or config["feedback"]:
            guidance = self.chat.interactions.prompt(
                scope.target_id, req.user_id, req.mentioned_user_ids, req.reply_message_id
            )
            if guidance:
                blocks.append("本群已生效的回复偏好与纠正规则。本人纠正优先于旧画像和历史资料。\n" + guidance)
        if text and config["recall"]:
            tick = time.monotonic()
            reference = await self.semantic.recall(
                scope, text, topic=topic, member_ids=(req.user_id, *req.mentioned_user_ids), hits=turn.hits,
                member_names=((req.user_id, req.nickname), *((r.get("speaker_id"), r.get("speaker_name")) for r in rows)),
            )
            chat_runtime.event(
                self.chat.db,
                scope.bot_id,
                scope.target_id,
                "recall",
                "hit" if reference else "miss",
                ms=(time.monotonic() - tick) * 1000,
            )
            if reference:
                blocks.append(reference)
        if blocks:
            return replace(context or GroupContext(scope.key), background="\n\n".join(blocks))
        return context

    async def maintain(self):
        self.vector_ready = await self.semantic.warmup()
        cleanup_at = 0
        while True:
            try:
                if time.monotonic() >= cleanup_at:
                    self.chat.interactions.sweep()
                    with self.chat.db.transaction() as conn:
                        bot = self.chat.settings.bot_qq
                        conn.execute(
                            "DELETE FROM chat_progress WHERE bot=? AND created<?",
                            (bot, time.time() - 7 * 86400),
                        )
                        conn.execute(
                            "DELETE FROM chat_events WHERE bot=? AND at<?", (bot, time.time() - 30 * 86400)
                        )
                    cleanup_at = time.monotonic() + 3600
                if self.semantic.ready:
                    await self.semantic.refresh()
            except Exception as exc:
                logger.warning("Vector refresh unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(60)
