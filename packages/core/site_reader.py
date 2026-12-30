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
            return [
                dict(
                    account=grant["account"],
                    targets=grant["targets"],
                    last_read=grant.get("last_read", 0),
                    status="revoked" if grant["status"] == "pending" else grant["status"],
                )
                for grant in state(c, NS, private_scope(s), {}).values()
                if grant.get("status") != "pending" or grant.get("created", 0) < time.time() - 120
            ]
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
    """Delivery guard only. Local references can never authorize an online read."""
    with closing(db.connect()) as c:
        if isinstance(source, dict) and source.get("kind") == "hub_archive":
            from . import hub_archive

            return hub_archive.valid(c, s, source)
        return _valid(c, s, source)


def validate(s, db, source):
    if not isinstance(source, dict) or source.get("kind") != "site" or not valid(s, db, source):
        raise SiteExpired("请在「账号与连接」重新扫码，检查对应教务栏目。")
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
        raise SiteExpired("教务登录已失效，请重新扫码。同账号、同范围核验成功后自动恢复巡查。")
    if error:
        raise SiteUnavailable(
            {
                "closed": "登录窗口已关闭或超时，请重新开启。",
                "busy": "已有登录窗口，请先关闭或等十分钟。",
                "page": "未能独立验证该栏目，请检查登录状态或稍后重试。未保存本次授权。",
                "changed": "页面结构变化、响应不完整或读取被拒绝，请在管理页检查。",
                "column_menu": "未能定位唯一的只读入口。请核对学校首页是否有此栏目。",
                "column_timeout": "栏目加载超时或当前没有可读记录，可以单独重试。",
                "column_address": "无法确认只读页面地址，本次未保存。",
                "column_session": "此栏目未取得独立会话，请重新登录。",
                "column_fields": "未找到可确认的数据行，或表格列与预期不一致。",
                "column_replay": "已打开栏目，但未通过独立读取验证，本次未保存。",
                "column_compare": "两次读取的结果不同，等待页面稳定后再试。",
                "exam_login": "移动考试系统需要单独完成统一认证，本次没有保存考试授权。原有栏目不受影响。",
                "no_notice": "此账号的 HUB 首页没有教务通知入口。可单独使用公开教务公告或 Gmail 巡查。",
                "destination": "学校登录跳转到了未授权的地址，已停止访问。请关闭窗口后重新扫码。",
                "return": "手机确认后未能回到 HUB，已尝试恢复登录。请刷新二维码后重试。",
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
    with closing(db.connect()) as c:
        if not allowed() or not _valid(c, s, grant):
            raise SiteExpired("此次访问授权已变更。")
        credential = state(c, NS, private_scope(s), {})[account].get("credential", account)

    def current(c):
        return _valid(c, s, grant) and (
            state(c, NS, private_scope(s), {})[account].get("credential", account) == credential
        )

    try:
        result = await rpc(
            s.chatgpt_search_dir / ".site-reader" / "read.sock",
            dict(grant, account=credential, local=local, token=token, scope=private_scope(s)),
        )
    except SiteExpired:
        with db.transaction() as c:
            if current(c):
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
        if not current(c):
            raise SiteExpired("读取权限已变更。")
        data = state(c, NS, private_scope(s), {})
        now = time.time()
        data[account]["last_read"] = now
        put(c, NS, private_scope(s), data)
        if grant["target"] in ("timetable", "exam") or (local and grant["target"] == "credit"):
            from . import hub_archive

            hub_archive.save(c, s, account, grant["target"], rows, now)
    return rows


def expired_in(c, s, spec):
    grants = state(c, NS, private_scope(s), {})
    return any(
        src.get("kind") == "site" and grants.get(src.get("account"), {}).get("status") == "expired"
        for src in spec.get("sources", [])
    )


def restore(c, s, db, account, now):
    """Only resume jobs halted by a login expiry, never a manual pause."""
    from . import patrol, patrol_schedule

    if not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_jobs'").fetchone():
        return 0
    rows = c.execute(
        """SELECT id,spec,version,project_id,next_at FROM agent_jobs
        WHERE bot=? AND owner=? AND kind='patrol' AND state='paused' AND reason='hub_expired'""",
        (s.bot_qq, s.owner_qq),
    ).fetchall()
    count = 0
    for row in rows:
        spec = json.loads(row["spec"])
        schedule = spec["schedule"]
        if (
            schedule["once"]
            or (schedule["until"] and schedule["until"] <= now)
            or not any(src["kind"] == "site" and src["account"] == account for src in spec["sources"])
            or not patrol.authorized(c, s, db, spec)
        ):
            continue
        if (
            row["project_id"]
            and not c.execute(
                "SELECT 1 FROM private_projects WHERE scope=? AND id=? AND status='active'",
                (private_scope(s), row["project_id"]),
            ).fetchone()
        ):
            continue
        due = (
            row["next_at"]
            if row["next_at"] > now
            else patrol_schedule.next_slot(schedule, now, row["next_at"])
        )
        if not due or (schedule["until"] and due > schedule["until"]):
            continue
        count += c.execute(
            """UPDATE agent_jobs SET state='queued',updated=?,next_at=?,reason=''
            WHERE id=? AND version=? AND state='paused' AND reason='hub_expired'""",
            (now, due, row["id"], row["version"]),
        ).rowcount
    return count
