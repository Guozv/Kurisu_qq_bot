"""Read-only, account-fenced mailbox integration. Only the Gmail worker holds mailbox credentials."""

from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import asdict, replace
import json
import time

from packages.core import mail_reader
from packages.core.agent_store import packed, Stale
from packages.core.private_hybrid import clean
from packages.core.workflow_private import doc_evidence


class NeedsInput(Exception):
    pass


def current(c, s, nonce):
    """The worker checks the job again on each upstream request and before importing an attachment."""
    from packages.core.workflow_state import TaskPlan

    _, job, run, _ = nonce.split(":")
    cfg = mail_reader.current(c, s)
    if not cfg:
        return False
    record = c.execute(
        """SELECT w.plan FROM workflow_inputs w JOIN agent_jobs j ON w.job=j.id
         WHERE w.job=? AND j.bot=? AND j.owner=? AND j.run=? AND j.state='running' AND j.until_at>?""",
        (job, cfg[0], cfg[1], run, time.time()),
    ).fetchone()
    if not record:
        return False
    plan = TaskPlan.unpack(record[0])
    return bool(plan.account and plan.valid(c, s.model_copy(update={"bot_qq": cfg[0]})))


async def read(worker, kind, **kwargs):
    job = worker.job
    nonce = f"workflow:{job['id']}:{job['run']}:{kind}"
    if not worker.allowed():
        raise Stale
    token = mail_reader.new(worker.s, worker.store.db, kind, nonce, notify=False, **kwargs)
    async with asyncio.timeout(120):
        while worker.allowed():
            with closing(worker.store.db.connect()) as c:
                row = mail_reader.read(c, worker.s, token)
            if not row or row["account"] != worker.plan.account:
                raise Stale
            if row["status"] == "failed":
                raise NeedsInput("mail_error")
            if row["status"] == "ready":
                return token, json.loads(row["result"])
            await asyncio.sleep(0.7)
    raise Stale


async def collect(worker, request):
    token, search = await read(worker, "search", query=request["query"])
    items = search["items"]
    if not items:
        raise NeedsInput("no_mail")
    if len(items) > 1 and not request["latest"]:
        raise NeedsInput("mail_many")
    selected = max(range(len(items)), key=lambda i: items[i]["stamp"])
    opened, data = await read(worker, "open", parent=token, index=selected)
    if request["attachment"]:
        if len(data["files"]) != 1:
            raise NeedsInput("attachment_many" if data["files"] else "no_attachment")
        _, result = await read(worker, "attachment", parent=opened, index=0)
        lib = worker.app.memory.library
        async with asyncio.timeout(145):
            while worker.allowed():
                with closing(lib.db.connect()) as c:
                    doc = lib._get(c, result["id"], 1)
                if doc["status"] == "failed":
                    raise NeedsInput("mail_error")
                if doc["status"] == "ready":
                    break
                await asyncio.sleep(0.6)
            else:
                raise Stale
        ref = {"id": doc["id"], "version": doc["version"]}
        if worker.plan.docs and worker.plan.docs != [ref]:
            raise Stale
        worker.plan = replace(worker.plan, docs=[ref])
        with lib.db.transaction() as c:
            worker.store.require(worker.job, c)
            if not worker.plan.valid(c, worker.s):
                raise Stale
            c.execute(
                "UPDATE workflow_inputs SET plan=? WHERE job=?",
                (packed(asdict(worker.plan)), worker.job["id"]),
            )
        hits = await doc_evidence(worker, ref)
        for h in hits:
            if h:
                h["url"] = data["url"]
        return hits
    text = clean(data["text"], worker.s, limit=4500)
    if not text:
        raise NeedsInput("mail_error")
    return [worker.evidence("Gmail 原邮件", text, data["url"])]
