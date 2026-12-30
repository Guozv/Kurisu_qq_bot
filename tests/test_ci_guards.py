"""Exercise CI pass/fail bookkeeping and all local pressure fixtures without a network."""

import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.bench_chat_pressure import SCENARIOS
from scripts.ci_guard import BROWSER, RequiredTests


@pytest.mark.parametrize("condition", ["ok", "missing", "skipped", "xfail", "teardown_skip"])
def test_all_five_widths_must_pass(condition):
    guard = RequiredTests(BROWSER)
    assert len(BROWSER) == 5
    for nodeid in BROWSER:
        focus = nodeid.endswith("[768]")
        if focus and condition == "missing":
            continue
        for phase in ("setup", "call", "teardown"):
            skipped = focus and (condition, phase) in {("skipped", "setup"), ("teardown_skip", "teardown")}
            report = SimpleNamespace(nodeid=nodeid, when=phase, passed=not skipped, skipped=skipped)
            if condition == "xfail" and focus and phase == "call":
                report.wasxfail = "unexpected pass"
            guard.pytest_runtest_logreport(report)
            if skipped:
                break
    session = SimpleNamespace(config=Mock(), exitstatus=pytest.ExitCode.OK)
    guard.pytest_sessionfinish(session, session.exitstatus)
    assert session.exitstatus == (pytest.ExitCode.OK if condition == "ok" else pytest.ExitCode.TESTS_FAILED)


def test_offline_pressure_fixture(tmp_path):
    root = Path(__file__).resolve().parents[1]
    raw = subprocess.check_output(
        [sys.executable, "-B", "scripts/bench_chat_pressure.py", "--worker", "1", "4"],
        cwd=root,
        env=dict(PATH=os.environ["PATH"], HOME=str(tmp_path), TMPDIR=str(tmp_path), OMP_THREAD_LIMIT="1"),
        text=True,
        timeout=120,
    )
    result = json.loads(raw)
    assert set(result) == set(SCENARIOS)
    for name, row in result.items():
        assert row["p95_ms"] > 0
        assert row["turns"] == (10 if name == "followups" else 5)
        assert row["compaction_calls"] == (9 if name == "compaction" else 0)
        assert row["summaries"] == ((row["turns"] + 3) // 4 if row["batched"] else row["turns"])
