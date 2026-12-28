"""Rootless user service. Its DB input is limited to a fixed set of actions.

Run from the immutable source directory, outside every application container.
All host paths and the image digest are fixed by the operator, never by the DB.
"""

import argparse
import sqlite3
import subprocess
import time
from pathlib import Path

from packages.core.ai_egress import NS
from packages.core.db import Database
from packages.core.personal_delivery import put, state

CORE = "kurisu-ai-egress"
BRIDGE = "kurisu-ai-bridge"
LABEL = "cc.kurisu.egress"
HOME = Path.home() / ".config" / CORE
PROBE = """
import socket, ssl
with socket.create_connection(('127.0.0.1',19745),timeout=6) as s:
    s.sendall(b'CONNECT api.openai.com:443 HTTP/1.1\\r\\nHost: api.openai.com:443\\r\\n\\r\\n')
    head = b''
    while not head.endswith(b'\\r\\n\\r\\n'):
        part = s.recv(4096)
        if not part or len(head)>4096:
            raise OSError
        head += part
    if b' 200 ' not in head.splitlines()[0]:
        raise OSError
    with ssl.create_default_context().wrap_socket(s,server_hostname='api.openai.com') as tls:
        tls.sendall(b'GET /v1/models HTTP/1.1\\r\\nHost: api.openai.com\\r\\nConnection: close\\r\\n\\r\\n')
        if tls.makefile('rb').readline(256).split()[1] != b'401':
            raise OSError
"""


def docker(*args, check=True):
    result = subprocess.run(
        ["docker", *args], capture_output=True, timeout=20, check=check, text=True
    )
    return result.stdout.strip() if result.returncode == 0 else ""


def inspect(name):
    raw = docker(
        "inspect", "--type", "container", "--format",
        '{{.Id}} {{.State.StartedAt}} {{.State.Running}} {{.Image}} {{index .Config.Labels "' + LABEL + '"}}',
        name, check=False,
    )
    return raw.split() if raw else []


def remove(name):
    fields = inspect(name)
    if fields:
        if fields[-1] != "owned":
            raise RuntimeError("Reserved sidecar name in use")
        docker("rm", "-f", name)


def stop():
    for name in (CORE, BRIDGE):
        remove(name)


def launch(target, image):
    stop()
    shared = [
        "run", "-d", "--network", f"container:{target}", "--read-only", "--pull=never",
        "--cap-drop", "ALL", "--pids-limit=128", "--security-opt", "no-new-privileges",
        "--log-driver", "none", "--label", LABEL + "=owned",
    ]
    docker(
        *shared, "--name", BRIDGE, "--memory=64m", "-v", f"{HOME}/run:/run/bridge:ro",
        "-v", f"{HOME}/ai_tunnel.py:/opt/tunnel.py:ro", image, "python", "-I", "-B", "/opt/tunnel.py",
    )
    docker(
        *shared, "--name", CORE, "--memory=128m",
        "-v", f"{HOME}/sidecar.yaml:/etc/mihomo/config.yaml:ro",
        "--tmpfs", "/root/.config/mihomo:rw,noexec,nosuid,size=8m",
        (HOME / "image").read_text().strip(), "-f", "/etc/mihomo/config.yaml",
    )


def record(db, pending, ok, restarted):
    with db.transaction() as c:
        policy = state(c, NS, "policy", {})
        if policy.get("verified") is not True:
            return
        if restarted:
            policy["generation"] += 1
            put(c, NS, "policy", policy)
        if pending == state(c, NS, "request", {}):
            put(c, NS, "request", {})
        put(c, NS, "health", {"at": time.time(), "ok": ok})


def watch(db, bot):
    previous = None
    next_check = 0
    while True:
        policy = db.get_state(NS, "policy", {})
        if policy.get("verified") is not True:
            return
        pending = db.get_state(NS, "request", {})
        action = pending.get("action", "") if pending.get("at", 0) > time.time() - 60 else ""
        current = inspect(bot)
        if not current or current[2] != "true":
            if previous:
                stop()
            previous = None
            time.sleep(2)
            continue
        restart = (
            previous != current[:2] or action == "restart"
            or any(inspect(name)[2:3] != ["true"] for name in (CORE, BRIDGE))
        )
        if restart:
            launch(current[0], current[3])
            previous = current[:2]
            time.sleep(0.5)
        if not policy.get("paused") and (
            restart or action in ("test", "resume") or time.monotonic() >= next_check
        ):
            try:
                docker("exec", BRIDGE, "python", "-I", "-B", "-c", PROBE)
                ok = True
            except (subprocess.SubprocessError, OSError):
                ok = False
            record(db, pending, ok, restart)
            next_check = time.monotonic() + (300 if ok else 30)
        time.sleep(3)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("database", type=Path)
    parser.add_argument("bot")
    parser.add_argument("--stop", action="store_true")
    args = parser.parse_args()
    if args.stop:
        stop()
        return
    if not args.database.is_file():
        raise SystemExit("Database unavailable")
    db = Database(args.database)
    try:
        watch(db, args.bot)
    except (OSError, RuntimeError, subprocess.SubprocessError, sqlite3.Error, ValueError, KeyError):
        raise SystemExit("Dedicated connection supervisor failed") from None
    finally:
        stop()


if __name__ == "__main__":
    main()
