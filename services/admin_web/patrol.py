"""Authenticated console RPC. Only qqbot holds the network client and browser read key."""

import asyncio
import json
import re
import secrets
import time
from contextlib import closing

from fastapi import HTTPException

from packages.core import patrol, patrol_schedule as timing
from packages.core.agent_store import packed

DELIVERY = {
    "pending": "待发送",
    "sending": "发送中",
    "sent": "已送达",
    "uncertain": "待核对",
    "failed": "发送失败",
    "cancelled": "已撤销",
    "expired": "已过期",
}


def install(app, settings, db, store, auth, base):
    root = base + "/patrol"

    @app.get(root, dependencies=auth)
    def listing():
        with closing(db.connect()) as c:
            jobs = []
            for row in c.execute(
                "SELECT * FROM agent_jobs WHERE bot=? AND owner=? AND kind='patrol' ORDER BY updated DESC",
                store.scope,
            ):
                spec = json.loads(row["spec"])
                job = {k: row[k] for k in ("id", "title", "version", "state", "next_at")}
                times = (
                    timing.upcoming(
                        spec["schedule"], time.time(), row["next_at"] if row["state"] == "queued" else None
                    )
                    if row["state"] in ("queued", "awaiting", "running")
                    else []
                )
                history = []
                for h in c.execute(
                    """SELECT h.*,o.status as sending,p.brief,p.expires FROM patrol_history h
                 LEFT JOIN personal_packages p ON p.token=h.token AND p.kind='patrol' AND p.bot=? AND p.owner=?
                 LEFT JOIN outbox o ON h.token!='' AND o.dedupe_key='personal:'||h.token||':brief'
                 WHERE h.job=? ORDER BY at DESC LIMIT 30""",
                    (*store.scope, row["id"]),
                ):
                    history.append(
                        dict(
                            at=h["at"],
                            status=h["status"],
                            summary=h["brief"]
                            if h["brief"]
                            and h["expires"] > time.time()
                            and h["version"] == row["version"]
                            and row["state"] not in ("cancelled", "paused")
                            and patrol.authorized(c, settings, db, spec)
                            else "",
                            detail=h["detail"],
                            delivery=DELIVERY.get(h["sending"], "已归档" if h["token"] else ""),
                        )
                    )
                jobs.append(
                    dict(
                        job,
                        spec=patrol.visible(spec),
                        description=patrol.describe(spec),
                        times=times,
                        history=history,
                    )
                )
        return dict(jobs=jobs, accounts=patrol.accounts(settings, db))

    @app.post(root + "/save", dependencies=auth)
    def save(body: dict):
        if body.get("id") is not None and (
            not isinstance(body["id"], str) or not re.fullmatch("[0-9a-f]{10}", body["id"])
        ):
            raise HTTPException(422, "请检查任务编号。")
        nonce = body.get("request_id")
        if not isinstance(nonce, str) or not re.fullmatch(r"[\w-]{8,80}", nonce):
            raise HTTPException(422, "请刷新页面。")
        try:
            receipt = patrol.save(
                store,
                body.get("spec"),
                "patrol-web:" + nonce,
                identifier=body.get("id"),
                version=body.get("version"),
            )
            return dict(receipt=receipt, id=receipt.split("#")[1][:10])
        except (TypeError, ValueError) as e:
            raise HTTPException(
                422, str(e)[:130] if type(e) is ValueError else "无法验证任务来源。"
            ) from None

    @app.post(root + "/{op}", dependencies=auth)
    async def invoke(op: str, body: dict):
        rid = secrets.token_hex(16)
        try:
            if op in ("preview", "trial") and set(body) == {"spec"}:
                spec = patrol.validate(settings, db, body["spec"])
                if op == "preview":
                    return patrol.preview(spec, time.time())
                body = {"spec": spec}
            elif op == "query" and set(body) == {"question", "urls"}:
                if not isinstance(body["urls"], list) or not all(isinstance(u, str) for u in body["urls"]):
                    raise ValueError("请核对网址。")
            elif op != "preview" or set(body) != {"text"}:
                raise ValueError("无效操作。")
            from packages.core.private_hybrid import clean

            if op == "query" and (
                not isinstance(body["question"], str)
                or not clean(body["question"], settings, limit=1000)
                or any(not clean(target, settings, limit=2048, for_model=True) for target in body["urls"])
            ):
                raise ValueError("请只填写公开问题和不含凭据的网址。")
            if op == "preview" and not clean(body.get("text"), settings, limit=800):
                raise ValueError("请清除敏感信息或重新描述任务。")
            with db.transaction() as c:
                patrol.require(c, settings)
                if (
                    c.execute(
                        "SELECT count(*) FROM patrol_requests WHERE expires>? AND status!='done'",
                        (time.time(),),
                    ).fetchone()[0]
                    >= 4
                ):
                    raise ValueError("查询队列已满。")
                c.execute(
                    "INSERT INTO patrol_requests VALUES(?,?,?,?,?,?,'pending','')",
                    (rid, *store.scope, time.time() + 285, op, packed(body)),
                )
        except (ValueError, TypeError) as e:
            raise HTTPException(
                422, str(e)[:150] if type(e) is ValueError else "请检查来源和时间。"
            ) from None
        try:
            async with asyncio.timeout(285):
                while True:
                    await asyncio.sleep(0.4)
                    with closing(db.connect()) as c:
                        row = c.execute(
                            "SELECT result FROM patrol_requests WHERE id=? AND status='done'", (rid,)
                        ).fetchone()
                        if not row:
                            continue
                        result = json.loads(row[0])
                        if result.get("error"):
                            raise HTTPException(422, result["error"])
                        if op == "trial" and not patrol.authorized(c, settings, db, spec):
                            raise HTTPException(403, "授权已变更。")
                        return result
        except TimeoutError:
            raise HTTPException(504, "查询超时，请检查机器人连接。") from None
        finally:
            with db.transaction() as c:
                c.execute("DELETE FROM patrol_requests WHERE id=?", (rid,))
