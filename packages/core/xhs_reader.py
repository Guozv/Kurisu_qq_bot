"""Owner-scoped Xiaohongshu policy and bounded local reader RPCs.

Only opaque credential handles live in SQLite. No URLs, cookies or note bodies.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from contextlib import closing
from pathlib import Path

from .personal_delivery import put, route, state
from .private_hybrid import private_scope

NS = "xhs_read_policy"
STATS = "xhs_read_counts"
ADMIN = Path.home() / ".config/kurisu-xhs-reader/control/admin.sock"
HANDLE = re.compile("[a-f0-9]{32}")
ERRORS = {
    "expired": "小红书登录已过期，请重新扫码。",
    "blocked": "该地址不在授权范围内。",
    "unavailable": "小红书读取服务暂不可用。",
    "challenge": "小红书要求额外验证，请在官方客户端处理。",
    "unverified": "无法核实笔记公开可见，已停止读取。",
    "restricted": "这条笔记限制了访问，已停止读取。",
    "login": "小红书要求登录，未取得正文。",
    "changed": "页面结构发生变化，未能核实内容。",
    "closed": "登录窗口已关闭或超时。",
    "busy": "读取器正忙，请稍后重试。",
    "timeout": "读取小红书超时。",
    "model": "回答模型暂不可用。",
}


class Expired(ValueError):
    pass


def _groups(c, s):
    return {str(g) for g in state(c, "access", "groups", s.group_ids)}


def _cfg(c, s):
    return state(c, NS, private_scope(s), {"revision": 0})


def status(settings, db):
    with closing(db.connect()) as c:
        c.execute("BEGIN")
        cfg = _cfg(c, settings)
        groups = _groups(c, settings)
        metrics = {gid: m for gid in groups if (m := state(c, STATS, f"{settings.bot_qq}:group:{gid}"))}
        return dict(
            connected=bool(cfg.get("credential") and not cfg.get("expired")),
            expired=bool(cfg.get("expired")),
            accepted=bool(cfg.get("accepted")),
            revision=cfg["revision"],
            groups=sorted(groups.intersection(cfg.get("groups", []))),
            updated=cfg.get("updated", 0),
            metrics=metrics,
        )


def credential(settings, db):
    with closing(db.connect()) as c:
        return _cfg(c, settings).get("credential", "")


def _change(s, db, revision, op, *, value=None, expected_groups=None):
    with db.transaction() as c:
        cfg = _cfg(c, s)
        if not route(c, s) or type(revision) is not int or cfg["revision"] != revision:
            raise ValueError("账号或授权状态已变化，请刷新。")
        if op == "bind":
            if not isinstance(value, str) or not HANDLE.fullmatch(value):
                raise ValueError("登录验证失败，请重新扫码。")
            cfg = dict(credential=value)
        elif op == "revoke":
            cfg = {}
        elif op == "expire":
            cfg.update(expired=True, accepted=False, groups=[])
        else:
            if not cfg.get("credential") or cfg.get("expired"):
                raise Expired(ERRORS["expired"])
            current = _groups(c, s)
            if value is None:
                if expected_groups is None or current != set(map(str, expected_groups)):
                    raise ValueError("已授权群发生变化，请重新核对。")
                selected = current
            else:
                if (
                    not cfg.get("accepted")
                    or not isinstance(value, list)
                    or not all(type(x) is str for x in value)
                ):
                    raise ValueError("请先完成读帖预览和验收。")
                selected = set(value)
                if not selected <= current:
                    raise ValueError("包含未授权的群。")
            cfg.update(accepted=True, groups=sorted(selected))
        put(c, NS, private_scope(s), dict(cfg, revision=revision + 1, updated=time.time()))
    return status(s, db)


def bind(settings, db, credential, revision):
    return _change(settings, db, revision, "bind", value=credential)


def expire(settings, db, revision):
    return _change(settings, db, revision, "expire")


def revoke(settings, db, revision):
    return _change(settings, db, revision, "revoke")


def accept(settings, db, revision, groups=None, *, expected_groups=None):
    return _change(settings, db, revision, "accept", value=groups, expected_groups=expected_groups)


def forget_group(c, s, group):
    cfg = _cfg(c, s)
    sample = state(c, "xhs_validation_message", private_scope(s), {})
    if sample.get("group") == group:
        c.execute(
            "DELETE FROM state WHERE namespace=? AND key=?", ("xhs_validation_message", private_scope(s))
        )
    if str(group) in cfg.get("groups", []):
        cfg["groups"].remove(str(group))
        put(c, NS, private_scope(s), dict(cfg, revision=cfg["revision"] + 1, updated=time.time()))
    c.execute("DELETE FROM state WHERE namespace=? AND key=?", (STATS, f"{s.bot_qq}:group:{group}"))


def grant(s, db, gid=None):
    with closing(db.connect()) as c:
        c.execute("BEGIN")
        cfg = _cfg(c, s)
        if not route(c, s) or not cfg.get("credential") or cfg.get("expired"):
            return None
        if not state(c, "features", "linkreader", s.linkreader_enabled):
            return None
        if gid is not None and (
            not cfg.get("accepted") or str(gid) not in cfg.get("groups", []) or str(gid) not in _groups(c, s)
        ):
            return None
        return cfg["revision"], cfg["credential"]


def record(s, db, gid, reason, elapsed, comments=0, images=0):
    with db.transaction() as c:
        if str(gid) not in _groups(c, s):
            return
        key = f"{s.bot_qq}:group:{gid}"
        data = state(
            c, STATS, key, dict(attempts=0, successes=0, comments=0, images=0, elapsed_ms=0, failures={})
        )
        data["attempts"] += 1
        data["elapsed_ms"] += int(elapsed * 1000)
        data["comments"] += comments
        data["images"] += images
        if reason == "ok":
            data["successes"] += 1
        else:
            if reason not in ERRORS:
                reason = "unavailable"
            failures = data["failures"]
            failures[reason] = failures.get(reason, 0) + 1
        put(c, STATS, key, data)


async def _rpc(sock, payload, *, timeout=50):
    try:
        async with asyncio.timeout(timeout):
            stream, writer = await asyncio.open_unix_connection(str(sock), limit=6 * 1024**2)
            try:
                writer.write(json.dumps(payload).encode() + b"\n")
                await writer.drain()
                result = json.loads(await stream.readline())
            finally:
                writer.close()
                await writer.wait_closed()
    except TimeoutError:
        raise ValueError(ERRORS["timeout"]) from None
    except (OSError, ValueError, RecursionError):
        raise ValueError(ERRORS["unavailable"]) from None
    if not isinstance(result, dict):
        raise ValueError(ERRORS["unavailable"])
    if err := result.get("error"):
        if err == "expired":
            raise Expired(ERRORS["expired"])
        raise ValueError(ERRORS.get(str(err), ERRORS["unavailable"]))
    return result


async def rpc_admin(payload):
    return await _rpc(ADMIN, payload)


async def preview(settings, db, url, revision, backend="gpt"):
    from .post_preview import request

    return await request(settings, db, url, revision, backend)


async def read(s, db, ref, url, *, images, allowed):
    root = Path(s.chatgpt_search_dir)
    try:
        token = (root / ".xhs-reader-client").read_text().strip()
        if not token or not allowed():
            return {"status": "blocked"}
        result = await _rpc(
            root / ".xhs-reader/read.sock",
            dict(op="read", credential=ref[1], token=token, url=url, images=images),
        )
        if result.get("status") in ("expired", "login"):
            raise Expired
        return result if allowed() else {"status": "blocked"}
    except Expired:
        try:
            expire(s, db, ref[0])
        except ValueError:
            pass
        return {"status": "expired"}
    except (ValueError, OSError) as exc:
        return {"status": next((k for k, v in ERRORS.items() if str(exc) == v), "unavailable")}
