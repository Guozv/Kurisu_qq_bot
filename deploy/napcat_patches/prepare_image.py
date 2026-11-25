#!/usr/bin/env python3
"""Build a local NapCat QR recovery image without starting or changing the live client."""
import argparse
import copy
import hashlib
import json
from pathlib import Path
import re
import subprocess
import zipfile

from patch_4_18_42 import patch

BASE_IMAGE = "mlikiowa/napcat-docker@sha256:696e9574a0f6fb2f86cbecba8a32048f2a5823117dc9b13c6c02637ad890fa8b"
ARCHIVE = "/app/NapCat.Shell.zip"
MEMBER = "napcat.mjs"


def run(args, **kwargs):
    return subprocess.run(args, check=True, timeout=180, **kwargs)


def prepare(stage, tag):
    context = stage / "build"
    context.mkdir(parents=True, mode=0o700, exist_ok=False)
    before = stage / "NapCat.Shell.before.zip"
    with before.open("xb") as stream:
        run(["docker", "run", "--rm", "--network", "none", "--pull", "never", "--entrypoint", "cat",
             BASE_IMAGE, ARCHIVE], stdout=stream)
    result = context / "NapCat.Shell.zip"
    with zipfile.ZipFile(before) as src:
        members = src.infolist()
        if sum(info.filename == MEMBER for info in members) != 1:
            raise ValueError("Unexpected NapCat archive structure")
        patched = patch(src.read(MEMBER))
        with zipfile.ZipFile(result, "x") as dest:
            dest.comment = src.comment
            for info in members:
                dest.writestr(copy.copy(info), patched if info.filename == MEMBER else src.read(info))
    with zipfile.ZipFile(result) as dest:
        expected = {member.filename: member.CRC for member in members if member.filename != MEMBER}
        actual = {member.filename: member.CRC for member in dest.infolist() if member.filename != MEMBER}
        if expected != actual or dest.testzip() is not None:
            raise ValueError("Patched archive verification failed")
    (context / "Dockerfile").write_text(f"FROM {BASE_IMAGE}\nCOPY NapCat.Shell.zip {ARCHIVE}\n", encoding="utf-8")
    image = f"kurisu-napcat:{tag}"
    run(["docker", "build", "--network", "none", "--pull=false", "-q", "-t", image, str(context)])
    for kind, image_ref in [("images", image), ("rollback", BASE_IMAGE)]:
        (stage / f"{kind}.json").write_text(json.dumps({"services": {"napcat": {"image": image_ref}}}, indent=2) + "\n")
    result = {"base_image": BASE_IMAGE, "image": image, "patched_bundle_sha256": hashlib.sha256(patched).hexdigest(),
              "activation": "not_started"}
    (stage / "prepared.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", type=Path)
    parser.add_argument("tag")
    args = parser.parse_args()
    if not re.fullmatch(r"qr-recovery-[0-9]{8}T[0-9]{6}Z", args.tag):
        parser.error("Use a dated qr-recovery-YYYYMMDDTHHMMSSZ tag")
    prepare(args.stage.resolve(), args.tag)
