"""Unprivileged per-request runner. Neither a shell nor package installation is exposed by the host."""

import base64
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

OUTPUT_TYPES = {".csv", ".xlsx", ".png", ".jpg", ".jpeg", ".json", ".txt"}
OUTPUT_MAX = 10 * 1024**2
SETUP = """
import matplotlib
from matplotlib import font_manager
font_manager.fontManager.addfont('/usr/local/share/fonts/NotoSansCJKsc-Regular.otf')
matplotlib.rcParams['font.sans-serif']=['Noto Sans CJK SC','DejaVu Sans']
matplotlib.rcParams['axes.unicode_minus']=False
"""


def isolated():
    # Refuse jobs when Docker silently ignored resource limits.
    cgroup = Path("/sys/fs/cgroup")
    amount, period = (cgroup / "cpu.max").read_text().split()
    return (
        os.getuid() == 65534
        and set(os.listdir("/sys/class/net")) <= {"lo"}
        and int((cgroup / "memory.max").read_text()) <= 2 * 1024**3
        and int((cgroup / "pids.max").read_text()) <= 64
        and int(amount) <= 2 * int(period)
        and all(os.statvfs(p).f_flag & os.ST_RDONLY for p in ["/", "/input"])
        and "NoNewPrivs:\t1" in Path("/proc/self/status").read_text()
        and "Seccomp:\t2" in Path("/proc/self/status").read_text()
    )


def run():
    if not isolated():
        return {"error": "isolation"}
    work = Path("/tmp/result")
    work.mkdir()
    code = sys.stdin.buffer.read(24577)
    if not code or len(code) > 24576:
        return {"error": "invalid"}
    with open("/tmp/log", "w+b") as log:
        proc = subprocess.run(
            [sys.executable, "-IB", "-"],
            cwd=work,
            input=SETUP.encode() + code,
            stdout=log,
            stderr=log,
            timeout=60,
            check=False,
        )
        if proc.returncode:
            return {"error": "computation"}
        log.seek(0)
        text = log.read(12000).decode("utf-8", "replace")[:6000]
    exports = []
    remaining = OUTPUT_MAX
    for item in work.iterdir():
        if item.suffix.lower() not in OUTPUT_TYPES:
            continue
        if len(exports) >= 5 or not stat.S_ISREG(item.lstat().st_mode):
            return {"error": "output"}
        with item.open("rb") as fp:
            raw = fp.read(remaining + 1)
        if not 0 < len(raw) <= remaining:
            return {"error": "output"}
        remaining -= len(raw)
        exports.append({"name": item.name, "data": base64.b64encode(raw).decode()})
    return {"text": text, "files": exports}


if __name__ == "__main__":
    try:
        print(json.dumps(run(), ensure_ascii=False))
    except subprocess.TimeoutExpired:
        print('{"error":"timeout"}')
    except Exception:
        print('{"error":"isolation"}')
