"""Repeatable, synthetic owner-agent replays. No QQ, live provider, prompts or production DB."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]


def replay():
    manifest = json.loads((ROOT / "scripts/personal_scenarios.json").read_text())
    nodes = {test: f"tests/test_{module}.py::{test}" for module, names in manifest.items() for test in names}
    if len(nodes) != 50:
        raise ValueError("Expected exactly 50 distinct scenarios.")
    with tempfile.TemporaryDirectory() as folder:
        xml = Path(folder) / "results.xml"
        env = {
            key: os.environ[key]
            for key in (
                "PATH",
                "LD_LIBRARY_PATH",
                "LANG",
                "PLAYWRIGHT_BROWSERS_PATH",
                "TESSDATA_PREFIX",
                "VIRTUAL_ENV",
                "SYSTEMROOT",
            )
            if key in os.environ
        }
        env.update(
            HOME=folder,
            TMPDIR=folder,
            XDG_CACHE_HOME=folder,
            PYTHONDONTWRITEBYTECODE="1",
            OPENBLAS_NUM_THREADS="1",
            OMP_THREAD_LIMIT="1",
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-p",
                "no:cacheprovider",
                "--tb=short",
                f"--junitxml={xml}",
                *nodes.values(),
            ],
            cwd=ROOT,
            env=env,
            check=False,
        )
        if result.returncode not in (0, 1):
            raise SystemExit(result.returncode)
        groups = {name: [] for name in nodes}
        for case in ElementTree.parse(xml).iter("testcase"):
            name = case.attrib["name"].split("[", 1)[0]
            groups[name].append(
                "failed"
                if case.find("failure") is not None or case.find("error") is not None
                else "skipped"
                if case.find("skipped") is not None
                else "passed"
            )
        status = {
            key: "failed"
            if "failed" in results or not results
            else "skipped"
            if "skipped" in results
            else "passed"
            for key, results in groups.items()
        }
        return dict(
            mode="synthetic",
            cases=status,
            passed=sum(v == "passed" for v in status.values()),
            examples=sum(map(len, groups.values())),
            pytest_exit=result.returncode,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    data = replay()
    if args.compare:
        old = json.loads(args.compare.read_text())["cases"]
        if old.keys() != data["cases"].keys():
            parser.error("Scenario sets differ")
        data["changes"] = {k: [old[k], v] for k, v in data["cases"].items() if old[k] != v}
        print(json.dumps(data["changes"], ensure_ascii=False))
    if args.output:
        args.output.write_text(json.dumps(data, indent=2) + "\n")
    print(f"Synthetic scenarios: {data['passed']}/50, {data['examples']} test examples")
    return int(data["passed"] != 50 or data["pytest_exit"] != 0)


if __name__ == "__main__":
    raise SystemExit(main())
