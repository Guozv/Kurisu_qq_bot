"""Paired offline group benchmark. See docs/chat-performance.md for the measured boundaries."""

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

SCENARIOS = ("full_window", "followups", "compaction", "writer")
ANSWER = "可以先画个简单的示意图。"
KEEP = 20


@contextmanager
def competing_writer(db):
    """Release 10 ms after the foreground actually attempts BEGIN IMMEDIATE."""
    ready, attempted = threading.Event(), threading.Event()
    connect = db.connect

    def hold():
        with db.transaction() as c:
            c.execute("INSERT OR REPLACE INTO state VALUES('benchmark','writer','1')")
            ready.set()
            if not attempted.wait(5):
                raise RuntimeError("No foreground write observed")
            time.sleep(0.010)

    def traced():
        c = connect()
        c.set_trace_callback(lambda sql: attempted.set() if sql == "BEGIN IMMEDIATE" else None)
        return c

    with ThreadPoolExecutor(max_workers=1) as pool:
        writer = pool.submit(hold)
        if not ready.wait(5):
            raise RuntimeError("Competing writer did not start")
        try:
            with patch.object(db, "connect", traced):
                yield
        finally:
            writer.result()


async def scenario(root, name, warmup, samples):
    from apps.qqbot.personal import PersonalAgent
    from apps.qqbot.router import Request, Router
    from packages.core.chat import ConversationScope, PreparedTurn
    from packages.core.config import Settings
    from packages.core.db import Database
    from packages.core.group_context import GroupLine

    settings = Settings(
        _env_file=None,
        data_dir=root,
        bot_qq=800,
        owner_qq=900,
        allowed_groups="101,102",
        chat_backend="gpt",
        chat_keep_turns=KEEP,
        websearch_auto=False,
        sticker_enabled=False,
    )
    db = Database(settings.database_path)
    scope = ConversationScope(800, "group", 101)
    calls = summaries = compact = evicted = 0
    entered, generating = asyncio.Event(), asyncio.Event()

    async def complete_message(*args, **kwargs):
        nonlocal calls
        calls += 1
        generating.set()
        await asyncio.sleep(0)
        return {"content": ANSWER}

    async def complete(messages, **kwargs):
        nonlocal summaries, compact, evicted
        data = json.loads(messages[-1]["content"])
        if "recent_segments" in data:
            compact += 1
            entered.set()
            await generating.wait()
            return json.dumps(
                dict(segment_summary="分享图片", rolling_summary="分享图片", long_term_memories=[])
            )
        summaries += 1
        evicted += sum(x["role"] == "user" for x in data["messages"])
        return "讨论示意图的讲解。"

    router = Router(settings, db, llm=SimpleNamespace(configured=False))
    router.personal = router.chat.personal = PersonalAgent(router)
    router.chat.gpt_llm = SimpleNamespace(
        configured=True, complete_message=complete_message, complete=complete
    )
    archive = router.group_context_archive
    archive.llm = router.chat.gpt_llm
    now = time.time()
    archive.clock = lambda: now
    runner = None
    if hasattr(router.chat, "group_summaries"):
        from packages.chat.group_summaries import GroupSummaryRunner

        runner = router.chat.group_summaries = GroupSummaryRunner(router.chat, clock=lambda: time.time() + 1)

    # Use the same receipt fixture shape as the group summary regression tests.
    async with router.chat.lock(scope):
        for i in range(KEEP):
            line = GroupLine(201, "同学", f"前文第{i + 1}页插图")
            user = {"role": "user", "content": line.envelope(), "time": now, "message_id": str(i + 1)}
            reply = {"role": "assistant", "content": ANSWER, "reply_to_speaker_id": 201}
            draft = PreparedTurn(scope, 201, ANSWER, user, reply, (), (), (), {})
            if await router.chat._save(draft):
                raise RuntimeError("Failed to seed history")

    async def turn(mid, follow):
        text = "上一张图里箭头是什么意思？" if follow else f"如何讲解第{mid}页的插图？"
        req = Request(800, 201, "group", 101, text, message_id=mid, explicit_at=True)
        sends = 0

        async def send(message, **kwargs):
            nonlocal sends
            sends += 1
            return {"message_id": 100000 + mid}

        result = await router.personal.route(req, send)
        if (
            sends != 1
            or getattr(result, "state", None) != "sent"
            or result.text != ANSWER
            or result.receipts != [str(100000 + mid)]
        ):
            raise RuntimeError(f"Unexpected delivery in {name} at turn {mid}")

    width = 2 if name == "followups" else 1
    elapsed = []
    for wave in range(warmup + samples):
        worker = None
        if name == "compaction":
            now += 121
            entered.clear()
            generating.clear()
            for i in range(10 if wave else 50):
                archive.offer(
                    Request(
                        800,
                        202,
                        "group",
                        102,
                        "讨论本周插图",
                        addressed=False,
                        message_id=50000 + 100 * wave + i,
                        message_time=now - 600,
                    )
                )
            worker = asyncio.create_task(archive.tick())
            await asyncio.wait_for(entered.wait(), 5)
        mids = [100 + wave * width + i for i in range(width)]
        with competing_writer(db) if name == "writer" else nullcontext():
            start = time.perf_counter_ns()
            await asyncio.gather(*(turn(mid, i > 0) for i, mid in enumerate(mids)))
            wall = (time.perf_counter_ns() - start) / 1e6
        if wave >= warmup:
            elapsed.append(wall)
        if worker:
            await asyncio.wait_for(worker, 5)
            if archive.status(102)["buffered_count"] != 40 or not archive.get_summary(102):
                raise RuntimeError("Compaction failed to advance")
        if runner:
            await runner.tick()
        with closing(db.connect()) as c:
            history = json.loads(
                c.execute("SELECT messages FROM conversations WHERE scope=?", (scope.key,)).fetchone()[0]
            )
        ids = [int(row["message_id"]) for row in history[-width * 2 :: 2]]
        if len(history) != KEEP * 2 or ids != mids or calls != (wave + 1) * width:
            raise RuntimeError(f"Window, order or model count changed in {name} at wave {wave}")

    if runner:
        runner.clock = lambda: time.time() + 121
        await runner.tick()
        with closing(db.connect()) as c:
            if c.execute("SELECT count(*) FROM group_summary_pending").fetchone()[0]:
                raise RuntimeError("Summary backlog did not drain")
    if evicted != calls or summaries != (math.ceil(calls / 4) if runner else calls):
        raise RuntimeError(f"Incomplete summaries in {name}: {calls=} {evicted=} {summaries=}")
    router.turns.semantic.close()
    return dict(
        p95_ms=sorted(elapsed)[math.ceil(0.95 * samples) - 1],
        turns=calls,
        summaries=summaries,
        compaction_calls=compact,
        batched=bool(runner),
    )


def worker(warmup, samples):
    def offline(event, args):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
            raise RuntimeError("Network disabled in local benchmark")

    sys.addaudithook(offline)
    sys.path[0] = str(Path.cwd())
    with TemporaryDirectory() as temp:
        print(
            json.dumps(
                {name: asyncio.run(scenario(Path(temp) / name, name, warmup, samples)) for name in SCENARIOS}
            )
        )


def compare(args, root):
    repo = Path(__file__).resolve().parents[1]
    refs = {}
    for name, revision in (("base", args.base), ("candidate", args.candidate)):
        refs[name] = subprocess.check_output(
            ["git", "rev-parse", "--verify", "--end-of-options", revision + "^{commit}"], cwd=repo, text=True
        ).strip()
        archive = root / "source.tar"
        subprocess.run(["git", "archive", "-o", archive, refs[name]], cwd=repo, check=True)
        with tarfile.open(archive) as source:
            source.extractall(root / name, filter="data")
        archive.unlink()
    print(json.dumps(dict(refs=refs, python=sys.version, **vars(args))), flush=True)
    runs = {name: [] for name in refs}
    for i in range(args.rounds):
        for name in refs if i % 2 == 0 else reversed(refs):
            env = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH") if k in os.environ}
            env.update(HOME=str(root / name), TMPDIR=str(root), PYTHONHASHSEED="0", OMP_THREAD_LIMIT="1")
            run = json.loads(
                subprocess.check_output(
                    [
                        sys.executable,
                        "-B",
                        Path(__file__).resolve(),
                        "--worker",
                        str(args.warmup),
                        str(args.samples),
                    ],
                    cwd=root / name,
                    env=env,
                    text=True,
                )
            )
            runs[name].append(run)
            print(json.dumps(dict(round=i + 1, name=name, results=run)), flush=True)
    passed = True
    for case in SCENARIOS:
        base, candidate = (statistics.median(run[case]["p95_ms"] for run in group) for group in runs.values())
        change = 100 * (candidate / base - 1)
        passed &= candidate <= 1.10 * base
        print(
            json.dumps(dict(metric=case, base_ms=base, candidate_ms=candidate, change_pct=round(change, 3)))
        )
    print(json.dumps(dict(passed=passed, wall_limit_pct=10)))
    return 0 if passed else 1


def main():
    if sys.argv[1:2] == ["--worker"]:
        return worker(int(sys.argv[2]), int(sys.argv[3]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="b36b1eb")
    parser.add_argument("--candidate", default="HEAD")
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--warmup", type=int, default=2)
    parser.add_argument("--samples", type=int, default=20)
    args = parser.parse_args()
    if args.rounds < 3 or args.warmup < 1 or args.samples < 20:
        parser.error("need >=3 rounds, >=1 warmup and >=20 samples")
    with TemporaryDirectory() as directory:
        return compare(args, Path(directory))


if __name__ == "__main__":
    sys.exit(main())
