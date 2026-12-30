"""Paired offline benchmark of QQ text turns at the PersonalAgent.route boundary."""

import argparse
import asyncio
import json
import math
import os
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace


async def measure(root, warmup, samples):
    from apps.qqbot.personal import PersonalAgent
    from apps.qqbot.router import Request, Router
    from packages.core.config import Settings
    from packages.core.db import Database

    settings = Settings(
        _env_file=None,
        data_dir=root,
        bot_qq=800,
        owner_qq=900,
        allowed_groups="101",
        chat_backend="gpt",
        chat_keep_turns=100,
        websearch_auto=False,
        sticker_enabled=False,
    )
    router = Router(settings, Database(settings.database_path), llm=SimpleNamespace(configured=False))
    router.personal = router.chat.personal = PersonalAgent(router)
    calls = sends = 0

    async def complete_message(*args, **kwargs):
        nonlocal calls
        calls += 1
        return {"content": "可以先画个简单的示意图。"}

    async def send(message, **kwargs):
        nonlocal sends
        sends += 1
        return {"message_id": 100000 + sends}

    router.chat.gpt_llm = SimpleNamespace(configured=True, complete_message=complete_message)
    values = {kind: {"wall": [], "cpu": []} for kind in ("private", "group")}
    for i in range(warmup + samples):
        for kind in values:
            private = kind == "private"
            req = Request(
                800,
                900 if private else 201,
                kind,
                900 if private else 101,
                f"如何讲解第{i + 1}页的插图？",
                message_id=2 * i + 1 + int(private),
                explicit_at=not private,
            )
            before = calls, sends
            cpu = time.process_time_ns()
            start = time.perf_counter_ns()
            result = await router.personal.route(req, send)
            ms = (time.perf_counter_ns() - start) / 1e6
            cpu_ms = (time.process_time_ns() - cpu) / 1e6
            if (
                (calls, sends) != (before[0] + 1, before[1] + 1)
                or getattr(result, "state", None) != "sent"
                or result.text != "可以先画个简单的示意图。"
                or result.receipts != [str(100000 + sends)]
            ):
                raise RuntimeError(f"unexpected {kind} delivery at turn {i + 1}")
            if i >= warmup:
                values[kind]["wall"].append(ms)
                values[kind]["cpu"].append(cpu_ms)
    return values


def worker(warmup, samples):
    def offline(event, args):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
            raise RuntimeError("network disabled in local benchmark")

    sys.addaudithook(offline)
    sys.path[0] = str(Path.cwd())
    with tempfile.TemporaryDirectory() as directory:
        print(json.dumps(asyncio.run(measure(Path(directory), warmup, samples))))


def compare(args, root):
    repo = Path(__file__).resolve().parents[1]
    refs = {}
    for name, revision in [("base", args.base), ("candidate", args.candidate)]:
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
            raw = subprocess.check_output(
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
            run = {
                f"{kind}_{clock}": sorted(samples)[math.ceil(0.95 * len(samples)) - 1]
                for kind, clocks in json.loads(raw).items()
                for clock, samples in clocks.items()
            }
            runs[name].append(run)
            print(json.dumps(dict(round=i + 1, name=name, p95_ms=run)), flush=True)

    passed = True
    for key in runs["base"][0]:
        base, candidate = (statistics.median(run[key] for run in records) for records in runs.values())
        change = 100 * (candidate / base - 1)
        if key.endswith("_wall") and candidate > 1.1 * base:
            passed = False
        print(json.dumps(dict(metric=key, base_ms=base, candidate_ms=candidate, change_pct=round(change, 3))))
    print(json.dumps(dict(passed=passed, wall_limit_pct=10)))
    return 0 if passed else 1


def main():
    if sys.argv[1:2] == ["--worker"]:
        return worker(int(sys.argv[2]), int(sys.argv[3]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="357d061")
    parser.add_argument("--candidate", default="HEAD")
    parser.add_argument("--rounds", type=int, default=5)
    parser.add_argument("--warmup", type=int, default=2)
    parser.add_argument("--samples", type=int, default=20)
    args = parser.parse_args()
    if args.rounds < 3 or args.warmup < 1 or args.samples < 20 or args.warmup + args.samples > 100:
        parser.error("need >=3 rounds, >=1 warmup, >=20 samples and <=100 turns per scope")
    with tempfile.TemporaryDirectory() as directory:
        return compare(args, Path(directory))


if __name__ == "__main__":
    sys.exit(main())
