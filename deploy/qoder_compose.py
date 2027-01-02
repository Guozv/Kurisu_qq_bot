"""Build an optional release input, adding only a read-only Qoder client key.

The base Compose file stays usable where no such provider is configured.
The resulting release records a bind path and never the key contents.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
import stat

TARGET = "/run/secrets/kurisu-qoder"
ROLES = {"qqbot": "kurisu-search", "gmail": "gmail"}


def render(base: str, key: Path, roles=("qqbot",)) -> str:
    if not roles or set(roles) - ROLES.keys():
        raise ValueError("Unsupported Qoder role")
    if not key.is_absolute() or key.is_symlink() or "$" in str(key) or not str(key).isprintable():
        raise ValueError("Use the absolute path of the client key")
    path = key.resolve(strict=True)
    meta = path.stat()
    if not stat.S_ISREG(meta.st_mode) or meta.st_mode & 0o077 or not 1 <= meta.st_size <= 4096:
        raise ValueError("Expected a nonempty private client key file")
    if TARGET in base:
        raise ValueError("Already bound: use the original compose.yaml as input")
    for role in sorted(set(roles)):
        name = ROLES[role]
        anchor = f"      - ./secrets/{name}:/app/secrets/{name}\n"
        sections = re.split(r"(?m)^  ([a-z0-9_-]+):[ \t]*$", base)
        if base.count(anchor) != 1 or not any(
            r == role and anchor in part for r, part in zip(sections[1::2], sections[2::2], strict=True)
        ):
            raise ValueError("Unexpected Compose layout")
        binding = dict(
            type="bind", source=str(path), target=TARGET, read_only=True, bind={"create_host_path": False}
        )
        base = base.replace(anchor, anchor + "      - " + json.dumps(binding, ensure_ascii=False) + "\n")
    return base


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("base", type=Path)
    p.add_argument("key", type=Path)
    p.add_argument(
        "--gmail", action="store_true", help="Also make the provider available to the Gmail summary worker"
    )
    args = p.parse_args()
    print(render(args.base.read_text(), args.key, tuple(ROLES) if args.gmail else ("qqbot",)), end="")


if __name__ == "__main__":
    main()
