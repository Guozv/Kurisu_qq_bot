"""Replay just the reviewed synthetic turns against the configured GPT's first decision.

    python -m scripts.replay_reasoning --run ./private/checkpoint.json
    python -m scripts.replay_reasoning --publish ./private/checkpoint.json

The first command reads the live review snapshot and resumes a private checkpoint.
The second command publishes aggregates only if the owner and revision still match.
No provider sees previous live turns, owner choices or provisional labels.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from types import SimpleNamespace

from apps.qqbot.personal import PersonalAgent
from apps.qqbot.router import Request
from packages.core.chat import ChatService, ConversationScope
from packages.core.chatgpt_llm import ChatGPTLLMClient
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_history import GroupContext
from packages.core.profile_memory import packed
from packages.core import reasoning_turn
from packages.core.reasoning_policy import enable_tiering
from scripts.eval_reasoning import report
from services.admin_web.reasoning import _blind_set, _review, _REPORT_NS
from services.ddl_reminder import ReminderService


class SandboxSettings(Settings):
    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, **kwargs):
        # A replay must never inherit credentials, live IDs or plugin URLs.
        return (init_settings,)


REASONS = {
    "explicit": "明确分析、技术排查等关键词触发直接升档。",
    "image": "命中看图分析规则，直接升档。",
    "followup": "命中同一人延续上次解答的追问规则。",
    "ordinary": "Medium 直接回答，未请求深度推理或调用操作工具。",
    "operation": "命中私人操作、提醒管理规则或调用了操作工具。",
    "tool": "Medium 主动请求了深度推理。",
    "failed": "未取得有效的 Medium 分级结果。",
    "skipped": "题目缺少回放所需的附件。",
}


def _decision(route, ms=None):
    category = {
        "explicit": "question",
        "image": "question",
        "followup": "question",
        "tool": "question",
        "ordinary": "casual",
    }.get(route, route)
    return dict(predicted=category, route=route, ms=ms, reason=REASONS[route])


class FirstDecision:
    """Run the normal tool parser. Suppress subsequent generations and all delivery."""

    configured = True

    def __init__(self, client):
        self.client, self.ms = client, None
        self.proposed = self.abstained = False

    async def complete_message(self, messages, **kwargs):
        if self.ms is not None:
            # The second (post-upgrade or post-DDL) answer cannot change the decision.
            return {"role": "assistant", "content": "模拟回执。"}
        names = {t["function"]["name"] for t in kwargs.get("tools") or []}
        if (
            kwargs.get("web_search")
            or kwargs.get("reasoning_effort") != "medium"
            or not names <= {reasoning_turn.DEEP_NAME, "manage_ddl", "skip_group_reply"}
        ):
            raise ValueError("Unexpected replay capability")
        start = time.monotonic()
        try:
            async with asyncio.timeout(60):
                result = await self.client.complete_message(messages, **kwargs)
            calls = result.get("tool_calls") or []
            self.proposed = bool(calls)
            self.abstained = bool(len(calls) == 1 and "skip_group_reply" in names
                                  and calls[0].get("function", {}).get("name") == "skip_group_reply")
            if not (self.proposed or (result.get("content") or "").strip()):
                raise ValueError("Empty model decision")
            return result
        finally:
            self.ms = round((time.monotonic() - start) * 1000)


async def replay_one(row, client):
    context = row["context"]
    automatic = row["scope"] == "auto"
    direct = row["scope"] == "private" and reasoning_turn.shortcut(
        row["text"],
        images=context == "image",
        previous=context == "follow",
        automatic=automatic,
        replying_to_bot=context == "quote",
    )
    if direct and context == "image":
        return _decision(direct)
    if context == "image":
        return _decision("skipped")
    probe = FirstDecision(client)
    with tempfile.TemporaryDirectory() as tmp:
        cfg = SandboxSettings(
            data_dir=Path(tmp),
            bot_qq=800,
            owner_qq=900,
            allowed_groups="101",
            websearch_enabled=False,
            websearch_auto=False,
            linkreader_enabled=False,
            chat_backend="gpt",
            group_profiles_enabled=False,
            ddl_enabled=True,
        )
        db = Database(cfg.database_path)
        enable_tiering(cfg, db)
        aux = SimpleNamespace(configured=False)
        # Any simulated DDL proposal can affect only this disposable, empty SQLite
        # database; no dispatcher, scheduler, network tools or QQ client is started.
        chat = ChatService(cfg, db, aux, gpt_llm=probe, reminders=ReminderService(cfg, db, aux))
        private = row["scope"] == "private"
        uid = 900 if private else 201
        scope = ConversationScope(800, "private" if private else "group", uid if private else 101)
        if private:
            app = PersonalAgent(
                SimpleNamespace(
                    settings=cfg, db=db, llm=aux, hybrid=None, turns=SimpleNamespace(semantic=None)
                )
            )
            request = Request(800, uid, "private", uid, row["text"], message_id=89)
            if await app.execute(request) is not None:
                return _decision("operation")
            if direct:
                return _decision(direct)
        if context in ("follow", "quote"):
            previous = dict(
                role="assistant", content="以上是我刚才的解答。", message_id=88, reply_to_speaker_id=uid
            )
            if context == "follow":
                previous["deep_at"] = time.time()
            with db.transaction() as conn:
                conn.execute(
                    "INSERT INTO conversations(scope,messages,updated_at) VALUES (?,?,?)",
                    (scope.key, packed([previous]), time.time()),
                )
        try:
            with reasoning_turn.track(cfg, db, scope, automatic=automatic) as turn:
                await chat.reply(
                    scope,
                    uid,
                    "测试成员",
                    row["text"],
                    message_id=89,
                    group_context=None if private else GroupContext(scope.key),
                    reply_message_id=88 if context == "quote" else None,
                    auto_reply=automatic,
                    backend="gpt",
                    defer_commit=True,
                )
            if probe.proposed and not turn.upgraded and turn.intent != "operation" and not (
                automatic and probe.abstained and turn.completed
            ):
                raise ValueError("First call did not produce a valid routing decision")
            if probe.ms is None or not turn.completed:
                raise ValueError("No completed decision")
            if turn.attempts and not any(
                a["outcome"] == "ok" and a["sent"] == "medium" for a in turn.attempts
            ):
                raise ValueError("Medium unavailable")
            return _decision("operation" if turn.intent == "operation" else turn.route, probe.ms)
        except Exception as exc:
            logging.warning("Replay failed (%s)", type(exc).__name__)
            return _decision("failed", probe.ms)


def publish(settings, db, version, revision, decisions, *, model, at):
    current, key, items = _blind_set(settings)
    with db.transaction() as conn:
        saved = _review(conn, key)
        if version != current or revision != saved["revision"]:
            raise ValueError("Review changed. Refusing to publish stale results.")
        # The UI receives only synthetic error cases plus counts, no answer text or IDs.
        result = report(dict(items), saved["choices"], decisions, model=model, at=at)
        conn.execute(
            "INSERT OR REPLACE INTO state VALUES(?,?,?)",
            (_REPORT_NS, key, packed({"revision": revision, "report": result})),
        )
    return result


def _checkpoint(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf8", delete=False) as tmp:
        tmp.write(packed(data))
    os.replace(tmp.name, path)


async def run(settings, path, *, publish_only=False):
    version, key, items = _blind_set(settings)
    with closing(sqlite3.connect(settings.database_path.resolve().as_uri() + "?mode=ro", uri=True)) as c:
        saved = _review(c, key)
    choices = saved["choices"]
    if not choices:
        raise ValueError("No reviewed samples")
    metadata = dict(
        version=version,
        revision=saved["revision"],
        snapshot=hashlib.sha256(packed([key, saved]).encode()).hexdigest(),
    )
    data = json.loads(path.read_text(encoding="utf8")) if path.exists() else {}
    if data and any(data.get(k) != v for k, v in metadata.items()):
        raise ValueError("Checkpoint does not belong to this owner and label revision")
    rows = dict(items)
    if publish_only:
        if not data or set(data["decisions"]) != set(choices):
            raise ValueError("A complete checkpoint is required")
        # A checkpoint never supplies free-form text for display as a reason.
        decisions = {i: _decision(d["route"], d["ms"]) for i, d in data["decisions"].items()}
        return publish(
            settings,
            Database(settings.database_path),
            version,
            saved["revision"],
            decisions,
            model=data["model"],
            at=data["at"],
        )
    client = ChatGPTLLMClient(settings.chatgpt_search_dir, model=settings.chatgpt_chat_model)
    try:
        if not client.configured:
            raise ValueError("GPT login required")
        model = client.model or client.login.status()["model"]
        if data and data["model"] != model:
            raise ValueError("Model changed; start a separate replay")
        if not data:
            data = dict(**metadata, model=model, at=time.time(), decisions={})
            _checkpoint(path, data)
        decisions = data["decisions"]
        for i, row in items:
            if i not in choices or i in decisions:
                continue
            decisions[i] = await replay_one(row, client)
            data["at"] = time.time()
            _checkpoint(path, data)
            print(f"Completed {len(decisions)}/{len(choices)}", flush=True)
        return report(rows, choices, decisions, model=model, at=data["at"])
    finally:
        await client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--run", type=Path)
    group.add_argument("--publish", type=Path)
    args = parser.parse_args()
    result = asyncio.run(run(Settings(), args.run or args.publish, publish_only=args.publish is not None))
    print(packed({k: v for k, v in result.items() if k != "errors"}))


if __name__ == "__main__":
    main()
