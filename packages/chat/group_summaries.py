"""Batch evicted conversation turns. Only the QQ runtime starts this worker."""

import asyncio
import json
import time
from contextlib import closing

from packages.core.model_center import pins
from packages.core import chat_runtime
from packages.core.group_context import (
    GroupLine,
    SummaryText,
    _bounded_summary,
    _read_summary,
    normalize_group_reply,
    summarize_member,
    suspect_summary,
)
from packages.core.hybrid import _CONTACT, _CREDENTIAL
from packages.core.memory_privacy import redact_private_links
from packages.core.profile_memory import state
from packages.core.search_evidence import history_projection

BATCH = 4
WAIT = 120
LIFETIME = 86400


class _Projection(SummaryText):
    def clean(self, value):
        # Clean before truncation. Never retain raw quote trailers, media, links or credentials.
        text = redact_private_links(self._normalize(value)) if isinstance(value, str) else ""
        if _CREDENTIAL.search(text) or "data:image/" in text.casefold():
            return ""
        return super().clean(_CONTACT.sub(" ", text)).strip()


def _allowed(c, settings, gid, sender, at):
    bot = settings.bot_qq
    scope = f"{bot}:group:{gid}"
    if (
        gid not in state(c, "access", "groups", settings.group_ids)
        or not state(c, "features", "chat", settings.chat_enabled)
        or sender == bot
    ):
        return False
    if at <= max(
        state(c, "group_context_reset", scope, {}).get("at", 0),
        state(c, "group_member_reset", f"{scope}:{sender}", {}).get("at", 0),
    ):
        return False
    if c.execute("SELECT 1 FROM sqlite_master WHERE name='group_reply_blacklist'").fetchone():
        if c.execute(
            "SELECT 1 FROM group_reply_blacklist WHERE bot_id=? AND group_id IN (0,?) AND user_id=?",
            (bot, gid, sender),
        ).fetchone():
            return False
    return True


class GroupSummaryRunner:
    def __init__(self, chat, *, clock=time.time):
        self.chat = chat
        self.settings = chat.settings
        self.db = chat.db
        self.clock = clock
        self.wake = asyncio.Event()

    def enqueue(self, c, scope, row, history, keep, names, now):
        """Called inside the receipt transaction. Ownership comes only from the stored user turn."""
        if scope.bot_id != self.settings.bot_qq or scope.kind != "group":
            return False
        members, _ = _read_summary(row["summary"])
        privacy = _Projection(
            members, history, scope.bot_id, names=names, ids=(scope.target_id, self.settings.owner_qq)
        )
        older = history_projection(history[:-keep])
        queued = False
        for index, user in enumerate(older):
            if user.get("role") != "user" or any(
                user.get(k) for k in ("no_summary", "ddl_private", "agent_private")
            ):
                continue
            line = GroupLine.stored_user(user)
            sender = line.speaker
            at = user.get("time", row["updated_at"])
            if (
                not sender
                or sender >= 2**63
                or type(at) not in (int, float)
                or not 0 < at <= now + 300
                or not _allowed(c, self.settings, scope.target_id, sender, at)
            ):
                continue
            question = privacy.clean(line.text.split("[本轮附有", 1)[0])[:2000]
            if not question:
                continue
            reply = older[index + 1] if index + 1 < len(older) else {}
            answer = ""
            # A mismatched, quoted or image-derived answer cannot safely be attributed to this member.
            if (
                reply.get("role") == "assistant"
                and reply.get("reply_to_speaker_id", sender) == sender
                and not any(reply.get(k) for k in ("identity", "ddl_private", "agent_private"))
                and not (line.references or user.get("image_sources") or user.get("image_ids"))
            ):
                answer = privacy.clean(normalize_group_reply(reply.get("content", ""), scope.bot_id, sender))[
                    :1000
                ]
            inserted = c.execute(
                """INSERT INTO group_summary_pending
                         (scope,bot,gid,sender,source_at,queued_at,question,answer) VALUES(?,?,?,?,?,?,?,?)""",
                (scope.key, scope.bot_id, scope.target_id, sender, at, now, question, answer),
            )
            pins.remember(c, scope.bot_id, "member_summary", str(inserted.lastrowid))
            queued = True
        return queued

    def _provider(self, c):
        if getattr(self.chat.llm, "configured", True):
            return self.chat.llm
        if state(c, "features", "gpt", self.settings.chatgpt_chat_enabled) and getattr(
            self.chat.gpt_llm, "configured", False
        ):
            return self.chat.gpt_llm
        return None

    def _next(self):
        # No write reservation while idle, including an empty startup scan.
        with closing(self.db.connect()) as c:
            return c.execute(
                """SELECT gid,sender,min(queued_at) AS queued,
                                max(max(retry_at), min(queued_at)+CASE WHEN count(*)>=? THEN 0 ELSE ? END) AS due
                                FROM group_summary_pending WHERE bot=? GROUP BY gid,sender
                                ORDER BY min(due,queued+?),queued LIMIT 1""",
                (BATCH, WAIT, self.settings.bot_qq, LIFETIME),
            ).fetchone()

    def _batch(self, c, gid, sender):
        return c.execute(
            """SELECT * FROM group_summary_pending WHERE bot=? AND gid=? AND sender=?
                            ORDER BY id LIMIT ?""",
            (self.settings.bot_qq, gid, sender, BATCH),
        ).fetchall()

    @staticmethod
    def _remove(c, rows):
        c.executemany("DELETE FROM group_summary_pending WHERE id=?", [(r["id"],) for r in rows])

    async def tick(self):
        """Process at most one member. Return the delay until the next eligible batch."""
        candidate = self._next()
        if not candidate:
            return WAIT
        now = self.clock()
        delay = min(candidate["due"], candidate["queued"] + LIFETIME) - now
        if delay > 0:
            return min(WAIT, delay)
        gid, sender = candidate["gid"], candidate["sender"]
        bot = self.settings.bot_qq
        key = f"{bot}:group:{gid}"
        with self.db.transaction() as c:
            c.execute("DELETE FROM group_summary_pending WHERE bot=? AND queued_at<=?", (bot, now - LIFETIME))
            rows = self._batch(c, gid, sender)
            if (
                not rows
                or rows[0]["retry_at"] > now
                or (len(rows) < BATCH and rows[0]["queued_at"] + WAIT > now)
            ):
                return 0
            invalid = [r for r in rows if not _allowed(c, self.settings, gid, sender, r["source_at"])]
            if invalid:
                self._remove(c, invalid)
                return 0
            conversation = c.execute(
                "SELECT summary,messages FROM conversations WHERE scope=?", (key,)
            ).fetchone()
            if not conversation:
                self._remove(c, rows)
                return 0
            summary = conversation["summary"]
            members, unknown = _read_summary(summary)
            member = members.get(sender, {"speaker_id": sender, "speaker_name": "", "summary": ""})
            if suspect_summary(member["summary"]):
                self._remove(c, rows)
                return 0
            # Lease the head of the FIFO. A crash releases it automatically.
            c.execute("UPDATE group_summary_pending SET retry_at=? WHERE id=?", (now + 60, rows[0]["id"]))
            batch = self._batch(c, gid, sender)
            # Lease after the ordinary FIFO readiness check. A change splits a full
            # batch into smaller runs without delaying the head or mixing model routes.
            revision = pins.recall(c, bot, "member_summary", str(batch[0]["id"]))
            for index, item in enumerate(batch[1:], 1):
                if pins.recall(c, bot, "member_summary", str(item["id"])) != revision:
                    batch = batch[:index]
                    break
            llm = self._provider(c)
            if llm is None:
                c.execute(
                    "UPDATE group_summary_pending SET retry_at=? WHERE id=?", (now + WAIT, rows[0]["id"])
                )
                return 0

        privacy = _Projection(
            members, json.loads(conversation["messages"]), bot, ids=(gid, sender, self.settings.owner_qq)
        )
        rendered = []
        for item in batch:
            question = privacy.clean(item["question"])
            if question:
                rendered.append(
                    {
                        "role": "user",
                        "content": json.dumps({"speaker": "本人", "message": question}, ensure_ascii=False),
                    }
                )
                if answer := privacy.clean(item["answer"]):
                    rendered.append({"role": "assistant", "content": answer})
        started = time.monotonic()
        text = ""
        outcome = "discarded"
        if rendered:
            try:
                with pins.pinned(revision):
                    async with asyncio.timeout(45):
                        text = await summarize_member(
                            llm, self.settings.llm_summary_model or None, member["summary"], rendered,
                            privacy, gid=gid,
                        )
                outcome = "success"
            except Exception:
                # Retain all turns during an outage, up to the hard lifetime. No prompt or response in logs.
                outcome = "error"

        with self.db.transaction() as c:
            now = self.clock()
            # The immutable IDs, lease, source text and ownership must all still match. New arrivals
            # can append while the model runs, even when this was a partial batch.
            if self._batch(c, gid, sender)[: len(batch)] != batch:
                return 0
            invalid = [
                r
                for r in batch
                if r["queued_at"] <= now - LIFETIME
                or not _allowed(c, self.settings, gid, sender, r["source_at"])
            ]
            if invalid:
                self._remove(c, invalid)
                return 0
            if llm is not self._provider(c):
                outcome = "stale"
            elif text:
                members.pop(sender, None)
                members[sender] = {**member, "summary": text[:650]}
                # Summary is the version for this independent field. Never replace newer raw turns.
                if not c.execute(
                    "UPDATE conversations SET summary=? WHERE scope=? AND summary=?",
                    (_bounded_summary(members, unknown), key, summary),
                ).rowcount:
                    outcome = "stale"
            if outcome in ("error", "stale"):
                retry = now + WAIT if outcome == "error" else 0
                c.execute("UPDATE group_summary_pending SET retry_at=? WHERE id=?", (retry, batch[0]["id"]))
            else:
                self._remove(c, batch)
        chat_runtime.event(
            self.db, bot, gid, "group_summary", outcome, ms=(time.monotonic() - started) * 1000
        )
        return 0

    async def run(self):
        while True:
            self.wake.clear()
            delay = await self.tick()
            if delay <= 0:
                await asyncio.sleep(0)
                continue
            try:
                await asyncio.wait_for(self.wake.wait(), delay)
            except TimeoutError:
                pass
