"""Shared reminder context for chat. Execution grants are rechecked by DdlTool."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass

from packages.core import ddl_tool as ddl
from packages.core.memory_privacy import redact_private_links
from packages.core.outbound_media import strip_reply_controls


def proposed_titles(calls):
    """Include rejected proposals before allowing any outbound calls in a batch."""
    for call in calls:
        fn = call.get("function") if isinstance(call, dict) else None
        if not isinstance(fn, dict) or fn.get("name") != "manage_ddl":
            continue
        raw = fn.get("arguments")
        try:
            args = json.loads(raw) if isinstance(raw, str) and len(raw) <= 4096 else raw
        except (ValueError, RecursionError):
            continue
        if isinstance(args, dict) and isinstance(args.get("title"), str):
            yield args["title"].strip()


def _pending_suffix(history):
    if not history or not history[-1].get("ddl_pending_clarification"):
        return 0
    chain_id = history[-1].get("ddl_chain_id")
    legacy = not (isinstance(chain_id, str) and chain_id)
    count = 0
    for msg in reversed(history):
        if not msg.get("ddl_pending_clarification"):
            break
        if not legacy and msg.get("ddl_chain_id") != chain_id:
            break
        count += 1
        if legacy and msg.get("role") == "user":
            break
    return count


def _evicted_messages(chat, scope, history):
    state = chat.db.get_state("ddl_pending_chain", scope.key, None)
    if not isinstance(state, dict) or not history or not isinstance(state.get("messages"), list):
        return []
    cid = state.get("chain_id")
    if not isinstance(cid, str) or not cid or cid != history[-1].get("ddl_chain_id"):
        return []
    count = _pending_suffix(history)
    return [m for m in state["messages"] if isinstance(m, dict)][:-count] if count else []


@dataclass(repr=False)
class ReminderContext:
    owner: bool
    text: str
    untrusted: str
    rows: tuple
    history: list | tuple
    followup: bool
    titles: tuple
    evicted: tuple = ()

    @classmethod
    def build(
        cls, chat, scope, sender, text, history, untrusted, *, auto_reply=False, followup=None, titles=None
    ):
        owner = scope.kind == "private" and not auto_reply and sender == getattr(chat.settings, "owner_qq", 0)
        rows = ()
        if owner and getattr(chat, "reminders", None) is not None:
            try:
                rows = tuple(chat.reminders.list(sender, scope="private"))
            except Exception:
                rows = ()
        evicted = ()
        if followup is None:
            if owner:
                evicted = tuple(_evicted_messages(chat, scope, history))
                if evicted:
                    history = [*evicted, *history]
            followup = owner and ddl.is_ddl_clarification_turn(text, history, active_rows=rows)
        if titles is None:
            titles = ddl.collect_private_ddl_titles(chat, scope, sender, history, owner_text=text)
        return cls(owner, text, untrusted, rows, history, followup, titles, evicted)

    @property
    def pure(self):
        return self.owner and ddl.is_pure_ddl_turn(self.text, active_rows=self.rows)

    @property
    def intent(self):
        return ddl.is_private_ddl_intent(self.text, active_rows=self.rows)

    def tool(self, chat, scope, sender, message_id, authorize, *, auto_reply, read_only=False):
        if scope.kind == "private" and not auto_reply and not read_only:
            return ddl.DdlTool(
                chat,
                scope,
                user_id=sender,
                owner_text=self.text,
                history=self.history,
                untrusted_context=self.untrusted,
                authorize=authorize,
                auto_reply=auto_reply,
                message_id=message_id,
            )

    def render(self, original, rendered):
        if any(msg.get("ddl_private") for msg in original):
            keep = _pending_suffix(original) if self.followup else 0
            rendered = [
                {
                    **msg,
                    "content": "[先前私人提醒请求已隐藏]"
                    if source.get("role") == "user"
                    else "[先前私人提醒记录已隐藏]",
                }
                if source.get("ddl_private") and index < len(original) - keep
                else msg
                for index, (source, msg) in enumerate(zip(original, rendered, strict=False))
            ]
        if self.followup and self.evicted:
            prefix = [
                {
                    "role": m["role"],
                    "content": redact_private_links(m["content"])
                    if isinstance(m.get("content"), str)
                    else str(m.get("content") or ""),
                }
                for m in self.evicted
                if m.get("role") in {"user", "assistant"}
            ]
            return [*prefix, *rendered]
        return rendered

    def annotate(self, tool, user, assistant):
        if self.owner:
            user["ddl_source_text"] = strip_reply_controls(self.text)
            assistant["ddl_pending_clarification"] = False
        pending = self.owner and (self.intent or (tool is not None and tool.enabled) or self.followup)
        if not (pending or (tool is not None and (tool.calls or tool.tainted))):
            return
        user["ddl_private"] = assistant["ddl_private"] = True
        if self.untrusted:
            user["ddl_untrusted_context"] = self.untrusted[:4000]
        cid, titles = ddl.latest_pending_ddl_meta(self.history) if self.followup else ("", [])
        titles = list(titles)
        exposed = tool.exposed_titles if tool is not None else ()
        for title in (*exposed, *ddl.extract_ddl_candidate_titles(self.text, active_rows=self.rows)):
            if title not in titles:
                titles.append(title)
        if titles:
            assistant["ddl_titles"] = titles
        if not pending or (tool is not None and tool.committed_writes):
            return
        if self.followup:
            candidates = ddl.latest_pending_ddl_candidates(self.history)
            ambiguous = sorted(ddl.latest_pending_ddl_ambiguity(self.history))
        elif ddl.has_non_list_ddl_intent(self.text, active_rows=self.rows):
            candidates = ddl.extract_ddl_root_candidates(self.text, active_rows=self.rows)
            ambiguous = ddl.extract_ddl_root_ambiguity(self.text, active_rows=self.rows)
        else:
            return
        cid = cid or uuid.uuid4().hex
        for message in (user, assistant):
            message.update(ddl_pending_clarification=True, ddl_chain_id=cid)
            if candidates:
                message["ddl_candidate_ids"] = candidates
            if ambiguous:
                message["ddl_ambiguous_actions"] = ambiguous
