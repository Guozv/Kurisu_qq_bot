"""Nonessential deliveries never replace the main reply or hold its lock."""
import asyncio
import logging
import time

from nonebot.adapters.onebot.v11 import Message, MessageSegment

from packages.core import chat_runtime
from packages.core.message_images import _message_id

logger = logging.getLogger(__name__)


class ReplyTasks:
    def __init__(self, router):
        self.router = router
        self.live = False
        self.jobs = {}
        self.versions = {}

    def advance(self, key):
        self.versions[key] = self.versions.get(key, 0) + 1

    def scheduler(self, scope, req=None):
        self.advance(scope.key)
        if not self.live:
            return None
        generation = self.versions[scope.key]

        def schedule(callback):
            async def run():
                try:
                    def fresh():
                        return not req or not req.turn or (self.router.turns.valid(req) and not self.router.turns.changed(req))
                    start = time.monotonic()
                    report = await callback(lambda: self.versions.get(scope.key) == generation and fresh())
                    if report and scope.kind == "group":
                        chat_runtime.event(self.router.db, scope.bot_id, scope.target_id, "sticker",
                                           report.optional_state if report.optional_state != "none" else "skipped",
                                           ms=(time.monotonic()-start)*1000)
                except Exception as exc:
                    logger.warning("Optional reply: %s", type(exc).__name__)
                finally:
                    self.jobs.pop(asyncio.current_task(), None)
            task = asyncio.create_task(run())
            self.jobs[task] = scope.key
            return task
        return schedule

    async def close(self):
        jobs = list(self.jobs)
        for task in jobs:
            task.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)

    async def progress(self, req, scope, send, started, *, needed=None):
        router = self.router
        gid = scope.target_id if scope.kind == "group" else 0
        mid = _message_id(req.message_id)
        if not mid or not send or (gid and not req.addressed):
            return
        cfg = chat_runtime.controls(router.db, scope.bot_id, gid)
        if not cfg["progress"]:
            return
        delay = cfg["group_delay" if gid else "private_delay"]
        if needed is not None:
            await needed.wait()
        await asyncio.sleep(max(0, started + delay - time.monotonic()))
        if not router._permitted(req) or not chat_runtime.controls(router.db, scope.bot_id, gid)["progress"]:
            return
        if router.chat.deliveries.seen(scope, req):
            return
        key = (scope.bot_id, scope.key, req.user_id, mid)
        with router.db.transaction() as conn:
            if not conn.execute("INSERT OR IGNORE INTO chat_progress(bot,scope,sender,incoming,created) VALUES(?,?,?,?,?)",
                                (*key, time.time())).rowcount:
                return
        try:
            async with asyncio.timeout(4):
                reply = await send(Message(MessageSegment.text(chat_runtime.PROGRESS_TEXT)),
                                   reply_message=bool(gid), at_sender=False)
            receipt = _message_id(reply.get("message_id")) if isinstance(reply, dict) else None
            if receipt:
                with router.db.transaction() as conn:
                    conn.execute("UPDATE chat_progress SET receipt=? WHERE bot=? AND scope=? AND sender=? AND incoming=?",
                                 (receipt,*key))
            chat_runtime.event(router.db, scope.bot_id, gid, "progress", "sent" if receipt else "unknown")
        except Exception:
            chat_runtime.event(router.db, scope.bot_id, gid, "progress", "failed")
