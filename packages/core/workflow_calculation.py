"""Run owner-bound data analysis offline, validate output and publish only after review."""

from __future__ import annotations

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import re
import secrets
import signal
import sys
import time

from packages.core.agent_store import Stale, packed
from packages.core.profile_memory import ProfileError
from packages.core.document_text import parse, ExtractionError
from packages.core.private_hybrid import clean, private_scope
from packages.core.personal_delivery import state
from scripts import sandbox_host

CHECK_IMAGE = """
import sys,resource,io
resource.setrlimit(resource.RLIMIT_CPU,(10,12))
resource.setrlimit(resource.RLIMIT_AS,(512*1024**2,512*1024**2))
from PIL import Image
with Image.open(io.BytesIO(sys.stdin.buffer.read(10*1024**2))) as image:
    if image.format!=sys.argv[1] or image.width*image.height>24000000:
        raise ValueError
    image.load()
    if image.convert("L").getextrema()[0] == image.convert("L").getextrema()[1]:
        raise ValueError
"""


async def prepare_artifact(worker):
    """Reopen the granted result after dequeue or resume. Never reopen its parents."""
    from packages.core.artifact_view import open_artifact

    ref = worker.plan.artifact
    if not worker.allowed():
        raise Stale
    try:
        view, doc = await open_artifact(worker.app.memory.library, ref["id"], ref["project"])
        if view.artifact_context != ref or not worker.allowed():
            raise Stale
        parts = view.parts(doc)
        from packages.core.academic_review import sensitive

        if sensitive(parts, doc["name"]):
            raise Stale
    except (ProfileError, ExtractionError) as exc:
        raise Stale from exc
    hint = clean(parts[0][1].partition("\n")[0], worker.s, limit=200) if parts else ""
    worker.copy_input = view, doc, hint


def inputs(worker):
    if worker.plan.artifact is not None:
        _, _, hint = worker.copy_input
        return [dict(path="/input/input1." + worker.plan.artifact["format"], hint=hint)]
    lib = worker.app.memory.library
    files = []
    with closing(lib.db.connect()) as c:
        for i, ref in enumerate(worker.plan.docs, 1):
            row = lib._get(c, ref["id"], ref["version"])
            from packages.core.academic_review import protected_input

            if protected_input(c, row):
                raise Stale
            ext = Path(row["name"]).suffix.lower()
            sample = c.execute(
                "SELECT body FROM private_passages WHERE doc=? ORDER BY id LIMIT 1", (row["id"],)
            ).fetchone()
            files.append(
                dict(
                    path=f"/input/input{i}{ext}",
                    id=row["id"],
                    hint=clean(sample[0].splitlines()[0], worker.s, limit=200) if sample else "",
                )
            )
    return files


async def check_file(filename, blob):
    ext = Path(filename).suffix.lower()[1:]
    if ext in ("png", "jpg", "jpeg"):
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-B",
            "-c",
            CHECK_IMAGE,
            "PNG" if ext == "png" else "JPEG",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env={k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH") if k in os.environ},
            cwd="/",
            start_new_session=True,
        )
        try:
            await asyncio.wait_for(proc.communicate(blob), 12)
            return proc.returncode == 0
        finally:
            if proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await proc.wait()
    try:
        if ext == "json":
            await asyncio.to_thread(json.loads, blob)
        else:
            await parse(ext, blob)
    except (ValueError, TypeError, ExtractionError, RecursionError):
        return False
    return True


def requested_formats(text):
    formats = []
    if re.search("绘图|画图|图表|绘制|画(?:个|一张)?(?:柱|饼|折线|散点|趋势)|可视化", text):
        formats.append({".png", ".jpg", ".jpeg"})
    for pattern, suffix in [("csv", ".csv"), ("xlsx|excel", ".xlsx"), ("json", ".json")]:
        if re.search(f"(?:生成|输出|导出|另存|保存为|制作).{{0,8}}(?:{pattern})", text, re.I):
            formats.append({suffix})
    return formats


async def calculate(worker, code):
    if not clean(code, worker.s, limit=3500, for_model=True):
        return []
    descriptors = inputs(worker)
    if any(f["path"] not in code for f in descriptors):
        return []
    files = {}
    if worker.plan.artifact is not None:
        view, doc, _ = worker.copy_input
        try:
            _, body = await asyncio.to_thread(view.raw, doc["id"], doc["version"])
        except ProfileError as exc:
            raise Stale from exc
        files[Path(descriptors[0]["path"]).name] = body
    else:
        lib = worker.app.memory.library
        for ref, hint in zip(worker.plan.docs, descriptors, strict=True):
            _, body = await asyncio.to_thread(lib.raw, ref["id"], ref["version"])
            files[Path(hint["path"]).name] = body
    if not worker.allowed() or sum(map(len, files.values())) > sandbox_host.INPUT_BYTES:
        raise Stale
    async with asyncio.timeout(85):
        result = await sandbox_host.request(worker.s.data_dir / "agent-sandbox", code, files)
    if not worker.allowed():
        raise Stale
    if "error" in result:
        return []
    generated = sandbox_host.decode_files(result["files"], output=True)
    suffixes = {Path(f).suffix.lower() for f in generated}
    if any(not choice.intersection(suffixes) for choice in requested_formats(worker.plan.objective)):
        return []
    if worker.plan.table_delivery and (
        len(generated) != 1 or suffixes - {".csv", ".xlsx"} or len(files) != 1
    ):
        return []
    for filename, data in generated.items():
        if not clean(filename, worker.s, limit=120, for_model=True) or not await check_file(filename, data):
            return []
    summary = clean(result.get("text"), worker.s, limit=1700)
    if not summary:
        return []
    if worker.plan.table_delivery:
        from .workflow_tables import validate

        verified = await validate(files, generated, worker.plan.objective)
        if not worker.allowed():
            raise Stale
        summary = f"输入{verified['source_rows']}行，输出{verified['rows']}行。列名{packed(verified['columns'])}，各数值列合计{packed(verified['sums'])}。"
    evidence = worker.evidence("断网沙箱计算结果", "已核实计算输出为 " + summary)
    if generated and evidence:
        job = worker.job
        with worker.store.db.transaction() as c:
            worker.store.require(job, c)
            if not worker.plan.valid(c, worker.s):
                raise Stale
            c.execute("DELETE FROM workflow_outputs WHERE job=?", (job["id"],))
            for filename, data in generated.items():
                c.execute("INSERT INTO workflow_outputs VALUES(?,?,?)", (job["id"], filename, data))
        evidence["files"] = list(generated)
    return [evidence]


def publish(c, s, job, plan, result, cache):
    outputs = c.execute("SELECT name,body FROM workflow_outputs WHERE job=? ORDER BY name", (job,)).fetchall()
    names = sorted(
        file
        for k, items in cache.items()
        if k.startswith("python_")
        for row in items
        for file in row.get("files", [])
    )
    if [row["name"] for row in outputs] != names:
        raise Stale
    result["artifacts"] = []
    if not outputs:
        return
    now = time.time()
    scope = private_scope(s)
    for filename, data in outputs:
        aid = secrets.token_hex(12)
        c.execute(
            "INSERT INTO owner_artifacts VALUES(?,?,?,?,?,?,?)",
            (aid, scope, filename, now, plan.deadline, packed(plan.docs), data),
        )
        result["artifacts"].append(aid)
    c.execute("DELETE FROM workflow_outputs WHERE job=?", (job,))
    destination = "管理页 → 个人助手 → 工具与权限"
    origin = state(c, "owner_tools_admin", scope, "")
    if re.fullmatch(r"https://[a-zA-Z\d.-]+(?::\d{1,5})?", origin):
        destination = origin + "/#global/agent/tools"
    note = "\n\n已校验并生成 " + "、".join(names) + "\n下载入口 " + destination
    result["detail"] += note
    result["body"] = result["body"][: 3450 - len(note)] + note
