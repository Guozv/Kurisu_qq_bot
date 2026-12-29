"""Capture one historical rollout window without initializing a bot or loading credentials."""

import argparse
import json
from pathlib import Path
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

from packages.core.quality_trends import dashboard


class Reader:
    def __init__(self, path):
        self.uri = Path(path).resolve().as_uri() + "?mode=ro"

    def connect(self):
        c = sqlite3.connect(self.uri, uri=True, timeout=8)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        return c


def snapshot(path, hours=0):
    db = Reader(path)
    with closing(db.connect()) as c:
        def state(ns, key):
            return json.loads(c.execute("SELECT value FROM state WHERE namespace=? AND key=?", (ns, key)).fetchone()[0])

        route = state("personal_delivery", "active")
        rollout = state("quality_rollout", "v47")
    settings = SimpleNamespace(bot_qq=route["bot"], owner_qq=route["owner"], group_ids=[])
    boundary = rollout["started"] + 3600 * hours if hours else time.time()
    if boundary > time.time():
        raise ValueError("Observation window still open")
    data = dashboard(settings, db, now=boundary)
    if not data or data["started"] != rollout["started"]:
        raise ValueError("Observation scope changed")
    return data


def main():
    p = argparse.ArgumentParser()
    p.add_argument("path")
    p.add_argument("output", type=Path)
    p.add_argument("--hours", type=int, choices=(0, 24, 168), default=0)
    args = p.parse_args()
    data = snapshot(args.path, args.hours)
    # The caller owns the destination directory. Never overwrite a completed snapshot.
    with args.output.open("x", encoding="utf-8") as out:
        json.dump(data, out, ensure_ascii=False, allow_nan=False)


if __name__ == "__main__":
    main()
