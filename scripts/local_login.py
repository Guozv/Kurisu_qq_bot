"""WSL login client. Standard library only. Never read a browser profile."""

import base64
import json
import re
from pathlib import Path
import signal
import subprocess
import sys
import time

PORTS = {"chatgpt": 16456, "gmail": 18080}
LINK = re.compile(r"kurisu-auth://connect/(gmail|chatgpt|pixiv)/([0-9a-f]{48})/?")
SERVER = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,62}@[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}")
# No web input can select a host, executable, working directory or arbitrary port.
REMOTE = (
    'cd "$HOME/myllm" && d=$(systemctl --user show -p WorkingDirectory --value kurisu-qq-admin.service) '
    '&& test -f "$d/scripts/account_link.py" && exec .venv/bin/python -IB "$d/scripts/account_link.py"'
)


def service_file(data):
    """Accept one owner-selected Netscape export for Pixiv only, and minimize it before transport."""
    if not data or len(data) > 262144:
        raise ValueError
    lines = data.decode("utf-8-sig").splitlines()
    if not lines or not lines[0].startswith(("# Netscape HTTP Cookie File", "# HTTP Cookie File")):
        raise ValueError
    selected = []
    for line in lines[1:]:
        line = line.removeprefix("#HttpOnly_")
        if not line or line.startswith("#"):
            continue
        domain, sub, path, secure, until, name, value = line.split("\t")
        if domain not in ("pixiv.net", ".pixiv.net", "www.pixiv.net"):
            raise ValueError
        if name != "PHPSESSID":
            continue
        if (
            sub not in ("TRUE", "FALSE")
            or secure not in ("TRUE", "FALSE")
            or path != "/"
            or not re.fullmatch("[0-9]{0,12}", until)
            or until
            and int(until) != 0
            and int(until) <= time.time()
            or not re.fullmatch(r"[!-~]{1,4096}", value)
        ):
            raise ValueError
        selected.append(
            "\t".join(
                [
                    domain,
                    "TRUE" if domain.startswith(".") else "FALSE",
                    "/",
                    "TRUE",
                    until or "0",
                    name,
                    value,
                ]
            )
        )
    if len(selected) != 1:
        raise ValueError
    return ("# Netscape HTTP Cookie File\n" + selected[0] + "\n").encode("ascii")


def command(host, link):
    m = LINK.fullmatch(link)
    if not SERVER.fullmatch(host) or not m:
        raise ValueError
    provider, key = m.groups()
    args = [
        "/usr/bin/ssh",
        "-T",
        "-oBatchMode=yes",
        "-oStrictHostKeyChecking=yes",
        "-oConnectTimeout=8",
        "-oExitOnForwardFailure=yes",
        "-oForwardAgent=no",
        "-oForwardX11=no",
        "-oControlMaster=no",
        "-oControlPath=none",
    ]
    if provider in PORTS:
        port = PORTS[provider]
        args += ["-L", f"127.0.0.1:{port}:127.0.0.1:{port}"]
    return args + [host, f"{REMOTE} {provider} {key}"]


def perform(link):
    target = json.loads(Path(__file__).with_name("server.json").read_text())["server"]
    signal.alarm(700)
    if link == "--doctor":
        args = command(target, "kurisu-auth://connect/pixiv/" + "0" * 48)
        check = 'cd "$HOME/myllm" && d=$(systemctl --user show -p WorkingDirectory --value kurisu-qq-admin.service) && test -f "$d/scripts/account_link.py"'
        subprocess.run(
            [*args[:-1], check], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, timeout=12, check=True
        )
        print("DONE", flush=True)
        return
    with subprocess.Popen(
        command(target, link), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as ssh:
        try:
            mode = ssh.stdout.readline(16).strip()
            if mode == b"PIXIV" and LINK.fullmatch(link)[1] == "pixiv":
                print("PIXIV", flush=True)
                chosen = base64.b64decode(sys.stdin.buffer.readline(350000).strip(), validate=True)
                ssh.stdin.write(base64.b64encode(service_file(chosen)) + b"\n")
                ssh.stdin.flush()
            elif mode == b"OPEN" and LINK.fullmatch(link)[1] in PORTS:
                print("OPEN", flush=True)
            else:
                raise ValueError
            if ssh.stdout.readline(16).strip() != b"DONE" or ssh.wait(5) != 0:
                raise ValueError
            print("DONE", flush=True)
        finally:
            if ssh.poll() is None:
                ssh.kill()


if __name__ == "__main__":
    try:
        if len(sys.argv) != 2:
            raise ValueError
        perform(sys.argv[1])
    except Exception:
        print("FAILED", flush=True)
        raise SystemExit(1) from None
