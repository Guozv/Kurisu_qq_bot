"""Change the console rollout locally. No API key, login or service restart is needed."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from scripts.admin_web import private_write
from services.admin_web.console import ConsoleGate, ConsolePolicy, MODULES

STAGES = {
    "preview": [],
    "groups": ["groups", "stickers", "relay"],
    "agent": ["groups", "stickers", "relay", "agent"],
    "all": sorted(MODULES),
    "live": sorted(MODULES),
}


def set_stage(root: Path, stage: str):
    if stage not in STAGES:
        raise ValueError("Unknown console stage")
    gate = ConsoleGate(root)
    if not (root / "secrets" / "qq-admin.env").is_file():
        raise ValueError("Use the configured admin root")
    if stage != "preview" and not gate.ready:
        raise ValueError("Build and verify the complete console bundle first")
    if gate.path.parent.parent.is_symlink() or gate.path.parent.is_symlink():
        raise ValueError("Unsafe console policy directory")
    gate.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = {"writable": STAGES[stage], "default": stage == "live"}
    private_write(gate.path, json.dumps(payload) + "\n")
    if gate.snapshot() != ConsolePolicy(frozenset(payload["writable"]), payload["default"]):
        raise RuntimeError("Console rollout did not verify")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(os.environ.get("KURISU_ADMIN_ROOT", ".")))
    parser.add_argument("stage", choices=[*STAGES, "status"])
    args = parser.parse_args()
    root = args.root.resolve()
    if args.stage != "status":
        set_stage(root, args.stage)
    gate = ConsoleGate(root)
    current = gate.snapshot()
    print(
        json.dumps(
            {"assets_ready": gate.ready, "default": current.active, "writable": sorted(current.writable)}
        )
    )


if __name__ == "__main__":
    main()
