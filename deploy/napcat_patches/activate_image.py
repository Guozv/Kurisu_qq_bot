#!/usr/bin/env python3
"""Validate the staged NapCat update or activate it in an agreed maintenance window."""
import argparse
import asyncio
import fcntl
import json
from pathlib import Path
import subprocess
import sys
import time

import httpx


ROOT = Path.cwd()


def command(args, *, timeout=90):
    return subprocess.run(args, cwd=ROOT, check=True, capture_output=True, text=True, timeout=timeout)


def validate(stage):
    prepared = json.loads((stage / "prepared.json").read_text())
    compose = ["docker", "compose", "-p", "myllm-qqbot", "-f", "compose.yaml"]
    overrides = {kind: compose + ["-f", str(stage / f"{kind}.json")] for kind in ("images", "rollback")}
    running = json.loads(command(["docker", "inspect", "myllm-qqbot-napcat-1"]).stdout)[0]
    if not running["State"]["Running"] or running["Config"]["Image"] != prepared["base_image"]:
        raise ValueError("Running NapCat is not the staged baseline")
    services = [json.loads(command(args + ["config", "--format", "json"]).stdout)["services"]["napcat"]
                for args in (compose, overrides["images"], overrides["rollback"])]
    images = [item.pop("image") for item in services]
    if images[1:] != [prepared["image"], prepared["base_image"]] or not services[0] == services[1] == services[2]:
        raise ValueError("Candidate and rollback must change only the NapCat image")
    actual_mounts = {(item["Source"], item["Destination"], item["RW"]) for item in running["Mounts"]}
    planned_mounts = {(item["source"], item["target"], not item.get("read_only", False)) for item in services[1]["volumes"]}
    if actual_mounts != planned_mounts:
        raise ValueError("Running QQ data mounts differ from the planned mounts")
    for ref in images[1:]:
        command(["docker", "image", "inspect", ref], timeout=10)
    return prepared, overrides


async def wait_for_webui(probe):
    for _ in range(20):
        try:
            state, _ = await asyncio.wait_for(probe._webui(), timeout=5)
            if isinstance(state, dict):
                return state
        except (TimeoutError, OSError, ValueError, httpx.HTTPError):
            pass
        await asyncio.sleep(1)
    raise RuntimeError("NapCat WebUI readiness check failed")


async def activate(stage, prepared, overrides):
    sys.path.insert(0, str(ROOT))
    from packages.core.config import Settings
    from packages.core.db import Database
    from scripts.manage import qq_maintenance
    from services.qq_supervisor.probes import HostProbe

    settings = Settings()
    db = Database(settings.database_path)
    probe = HostProbe(ROOT, db, settings)
    with (ROOT / "data/deploy.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        validate(stage)
        if not qq_maintenance(300, owner=stage.name):
            raise RuntimeError("Another maintenance lease is active")
        def start(kind):
            command(overrides[kind] + ["up", "-d", "--no-deps", "--no-build", "napcat"])
        try:
            start("images")
            state = await wait_for_webui(probe)
            actual = command(["docker", "exec", "myllm-qqbot-napcat-1", "sha256sum",
                              "/app/napcat/napcat.mjs"], timeout=8).stdout.split()[0]
            if actual != prepared["patched_bundle_sha256"]:
                raise RuntimeError("Running NapCat bundle differs from candidate")
            info = {"at": time.time(), "release": stage.name, "image": prepared["image"],
                    "webui_ready": True, "qq_native_login": state.get("isLogin") is True,
                    "awaiting_business_acceptance": True}
            (stage / "activated.json").write_text(json.dumps(info, indent=2) + "\n")
            db.set_state("deployment", "napcat_qr_recovery_patch", info)
            print(json.dumps(info))
        except (Exception, asyncio.CancelledError):
            start("rollback")
            print("Restored the previous image after the candidate failed startup checks")
            raise
        finally:
            qq_maintenance(clear=True, owner=stage.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", type=Path)
    parser.add_argument("--activate", action="store_true", help="Recreate the live NapCat service")
    args = parser.parse_args()
    try:
        stage = args.stage.resolve()
        prepared, overrides = validate(stage)
        if args.activate:
            asyncio.run(activate(stage, prepared, overrides))
        else:
            print("Candidate and rollback validated. Live service unchanged.")
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        parser.exit(1, "NapCat staging, startup, or rollback check did not complete successfully. Check local service state.\n")
