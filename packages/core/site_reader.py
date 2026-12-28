"""Only opaque, owner-bound read grants cross the browser boundary."""

from __future__ import annotations

import asyncio
from contextlib import closing
import json
from pathlib import Path
import re
import time

from packages.core.personal_delivery import put, route, state
from packages.core.private_hybrid import configured, private_scope

NS = "site_reader_accounts"
TARGETS = {
    "notice": "教务通知",
    "timetable": "个人课表",
    "exam": "考试安排",
    "grade": "成绩",
    "credit": "学分",
}
KEY = re.compile("[0-9a-f]{32}")


class SiteUnavailable(ValueError):
    pass


class SiteExpired(SiteUnavailable):
    pass


def accounts(s, db):
    with closing(db.connect()) as c:
        if configured(s) and route(c, s):
            return list(state(c, NS, private_scope(s), {}).values())
    return []


def _valid(c, s, source):
    return bool(
        isinstance(source, dict)
        and source.get("kind") == "site"
        and isinstance(source.get("account"), str)
        and KEY.fullmatch(source["account"])
        and isinstance(source.get("target"), str)
        and source["target"] in TARGETS
        and configured(s)
        and route(c, s)
        and state(c, "features", "personal_agent", True)
        and (a := state(c, NS, private_scope(s), {}).get(source["account"]))
        and a["status"] == "active"
        and source["target"] in a["targets"]
    )


def valid(s, db, source):
    with closing(db.connect()) as c:
        return _valid(c, s, source)


def validate(s, db, source):
    if not valid(s, db, source):
        raise SiteExpired("请在「网站与账号」登录并授权对应的教务栏目。")
    return {key: source[key] for key in ("kind", "account", "target")}


async def rpc(sock: Path, payload: dict):
    try:
        async with asyncio.timeout(45):
            reader, writer = await asyncio.open_unix_connection(str(sock), limit=3 * 1024**2)
            try:
                writer.write(json.dumps(payload).encode() + b"\n")
                await writer.drain()
                response = json.loads(await reader.readline())
            finally:
                writer.close()
                await writer.wait_closed()
    except (ValueError, OSError, TimeoutError):
        raise SiteUnavailable("网站读取服务暂时不可用。") from None
    if not isinstance(response, dict):
        raise SiteUnavailable("网站读取服务返回异常。")
    error = response.get("error")
    if error == "expired":
        raise SiteExpired("教务登录已失效，请重新登录并关联新授权。")
    if error:
        raise SiteUnavailable(
            {
                "closed": "登录窗口已关闭或超时，请重新开启。",
                "busy": "已有登录窗口，请先关闭或等十分钟。",
                "page": "请确认登录成功并打开所选栏目的表格。未能验证只读访问，未保存授权。",
                "changed": "页面结构变化、响应不完整或读取被拒绝，请在管理页检查。",
                "blocked": "此页面或操作不在允许范围内。",
            }.get(error, "网站连接暂时失败，请稍后再试。")
        )
    return response


async def collect(s, db, source, *, allowed):
    return await _read(s, db, source, allowed=allowed, local=False)


async def local_scores(s, db, source, *, allowed):
    if source.get("target") not in ("grade", "credit"):
        raise SiteUnavailable("请明确选择成绩或学分。")
    return await _read(s, db, source, allowed=allowed, local=True)


async def _read(s, db, source, *, allowed, local):
    grant = validate(s, db, source)
    account = grant["account"]
    try:
        token = (s.chatgpt_search_dir / ".site-reader-client").read_text().strip()
    except OSError:
        raise SiteUnavailable("请先安装网站读取服务。") from None
    if not allowed() or not valid(s, db, source):
        raise SiteExpired("此次访问授权已变更。")
    try:
        result = await rpc(
            s.chatgpt_search_dir / ".site-reader" / "read.sock",
            dict(**grant, local=local, token=token, scope=private_scope(s)),
        )
    except SiteExpired:
        with db.transaction() as c:
            if _valid(c, s, grant):
                data = state(c, NS, private_scope(s), {})
                data[account]["status"] = "expired"
                put(c, NS, private_scope(s), data)
        raise
    if not allowed():
        raise SiteExpired("读取权限已变更。")
    rows = result.get("rows")
    if not isinstance(rows, list) or not rows:
        raise SiteUnavailable("教务数据暂不可用。")
    with db.transaction() as c:
        if not _valid(c, s, grant):
            raise SiteExpired("读取权限已变更。")
        data = state(c, NS, private_scope(s), {})
        data[account]["last_read"] = time.time()
        put(c, NS, private_scope(s), data)
    return rows
