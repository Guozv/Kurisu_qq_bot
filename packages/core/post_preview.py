"""One-use admin preview on the bot's own model route. No QQ delivery capability."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import secrets
import time

from . import post_answer, shared_posts, xhs_reader, xhs_url
from .chat import ConversationScope
from .personal_delivery import put, state
from .private_hybrid import private_scope

PROBE = "xhs_validation_message"
TICKET = "xhs_preview_request"


def _socket(s):
    return Path(s.data_dir) / ".xhs-preview.sock"


def _failed(reason):
    return dict(
        ok=False,
        status=xhs_reader.ERRORS.get(reason, "未能验证原帖，请检查原始分享或重新粘贴链接。"),
        answer="",
        verified=False,
        title="",
        chars=0,
        comments=0,
        images=0,
        truncated=False,
    )


def _hash(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


async def request(s, db, url, revision, backend):
    if backend not in ("gpt", "deepseek") or (url and not xhs_url.candidate(url)):
        raise ValueError("请检查预览参数。")
    grant = xhs_reader.grant(s, db)
    if not grant or grant[0] != revision:
        raise ValueError("账号授权已变化或网页读取已关闭。")
    msg = dict(nonce=secrets.token_hex(16), url=xhs_url.candidate(url), revision=revision, backend=backend)
    key = private_scope(s)
    stamp = _hash(msg)
    with db.transaction() as c:
        if state(c, TICKET, key, {}).get("until", 0) > time.time():
            return _failed("busy")
        put(c, TICKET, key, dict(stamp=stamp, until=time.time() + 135))
    try:
        return await xhs_reader._rpc(_socket(s), msg, timeout=125)
    finally:
        with db.transaction() as c:
            if state(c, TICKET, key, {}).get("stamp") == stamp:
                c.execute("DELETE FROM state WHERE namespace=? AND key=?", (TICKET, key))


async def run(router, msg):
    s, db = router.settings, router.db
    if not isinstance(msg, dict) or set(msg) != {"nonce", "revision", "url", "backend"}:
        return _failed("blocked")
    key = private_scope(s)
    with db.transaction() as c:
        ticket = state(c, TICKET, key, {})
        if ticket.get("stamp") != _hash(msg) or ticket["until"] < time.time() or ticket.get("used"):
            return _failed("blocked")
        put(c, TICKET, key, dict(ticket, used=True))
        anchor = state(c, PROBE, key, {})
    grant = xhs_reader.grant(s, db)
    backend = msg["backend"]
    if not grant or grant[0] != msg["revision"] or backend not in {"gpt", "deepseek"}:
        return _failed("blocked")
    if not post_answer.available(router.chat, backend):
        return _failed("model")

    def allowed():
        current = db.get_state(TICKET, key, {})
        return bool(
            current.get("stamp") == ticket["stamp"]
            and current["until"] > time.time()
            and xhs_reader.grant(s, db) == grant
            and (not anchor or anchor["group"] in router.groups)
        )

    if not allowed():
        return _failed("blocked")
    link = msg["url"]
    if not link:
        if not anchor:
            return _failed("source")
        group = ConversationScope(s.bot_qq, "group", anchor["group"])
        refs = await shared_posts.quote(router, group, anchor["message"], time.time())
        links = [r.url for r in refs if r.xhs]
        if len(links) != 1 or not allowed():
            return _failed("source")
        try:
            original = await xhs_url.resolve(links[0], s)
        except ValueError:
            return _failed("source")
        link = original if xhs_url.note_id(original) == anchor["note"] else None
        if not link:
            return _failed("source")
    try:
        link = await xhs_url.resolve(link, s)
    except ValueError:
        return _failed("source")
    data = await post_answer.read_shared_post(router.chat, link, grant=grant, allowed=allowed, preview=True)
    if data["status"] != "ok":
        return _failed(data["status"])
    if not allowed():
        return _failed("blocked")
    try:
        text = await post_answer.answer(
            router.chat,
            None,
            backend,
            "这个帖子讲了什么？概括原文和评论区。",
            data,
            allowed=allowed,
            preview=True,
        )
    except Exception:
        return _failed("model")
    if not allowed():
        return _failed("blocked")
    verified = bool(anchor and anchor["note"] == xhs_url.note_id(link) and data.get("session_verified"))
    return dict(
        ok=True,
        verified=verified,
        status="原帖已核验" if verified else "仅预览，尚未用当前登录验证指定公开原帖。",
        title=data["title"],
        chars=len(data["text"]),
        comments=len(data["comments"]),
        images=len(data["images"]),
        truncated=data["truncated"],
        answer=text,
    )


async def serve(router):
    path = _socket(router.settings)
    if path.is_socket():
        path.unlink()
    pending = set()

    async def client(stream, writer):
        task = asyncio.current_task()
        pending.add(task)
        try:
            try:
                async with asyncio.timeout(2):
                    msg = json.loads(await stream.readline())
                async with asyncio.timeout(120):
                    result = await run(router, msg)
            except TimeoutError:
                result = _failed("timeout")
            except Exception:
                result = _failed("unavailable")
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()
            pending.discard(task)

    server = await asyncio.start_unix_server(client, path, limit=8192, start_serving=False)
    os.chmod(path, 0o600)
    try:
        async with server:
            await server.serve_forever()
    finally:
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if path.is_socket():
            path.unlink()
