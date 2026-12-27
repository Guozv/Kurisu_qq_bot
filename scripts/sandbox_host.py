"""Unprivileged Unix-socket broker. Install a private copy outside the bot's data volume."""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import stat
import struct
import subprocess
import tempfile

INPUT_BYTES = 20 * 1024**2
OUTPUT_BYTES = 10 * 1024**2
REQUEST_LIMIT = 29 * 1024**2
RESPONSE_LIMIT = 14 * 1024**2
SOCKET = "run.sock"
ALLOWED_OUTPUT = re.compile(r"[\w -]{1,96}\.(?:png|jpe?g|csv|xlsx|txt|json)", re.I)
ERRORS = {"busy", "invalid", "output", "isolation", "timeout", "computation", "unavailable"}


def decode_files(files, *, output=False):
    limit = OUTPUT_BYTES if output else INPUT_BYTES
    if not isinstance(files, list) or len(files) > 5:
        raise ValueError
    result = {}
    for entry in files:
        if not isinstance(entry, dict) or set(entry) != {"name", "data"}:
            raise ValueError
        name = entry["name"]
        if output:
            valid = ALLOWED_OUTPUT.fullmatch(name)
        else:
            valid = re.fullmatch(r"input[1-5]\.[a-z0-9]{1,10}", name)
        if not valid or name in result or not isinstance(entry["data"], str):
            raise ValueError
        data = base64.b64decode(entry["data"], validate=True)
        if not 0 < len(data) <= limit:
            raise ValueError
        result[name] = data
        limit -= len(data)
    return result


def check_result(data):
    if (
        not isinstance(data, dict)
        or set(data) != {"files", "text"}
        or not isinstance(data["text"], str)
        or len(data["text"]) > 6000
    ):
        if isinstance(data, dict) and data.get("error") in ERRORS:
            return {"error": data["error"]}
        raise ValueError
    decode_files(data["files"], output=True)
    return data


async def receive(reader, limit):
    n = int.from_bytes(await reader.readexactly(4), "big")
    if not 0 < n <= limit:
        raise ValueError
    return json.loads((await reader.readexactly(n)).decode())


async def send(writer, value, limit):
    data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    if len(data) > limit:
        raise ValueError
    writer.write(len(data).to_bytes(4, "big") + data)
    await writer.drain()


async def request(directory, code, files):
    """Only sends inline bytes to a local socket. The API never accepts host file paths."""
    if not isinstance(code, str) or not 0 < len(code.encode()) <= 24576:
        return {"error": "invalid"}
    payload = {
        "code": code,
        "files": [
            {"name": name, "data": base64.b64encode(content).decode()} for name, content in files.items()
        ],
    }
    try:
        async with asyncio.timeout(80):
            reader, writer = await asyncio.open_unix_connection(str(directory / SOCKET))
            try:
                await send(writer, payload, REQUEST_LIMIT)
                return check_result(await receive(reader, RESPONSE_LIMIT))
            finally:
                writer.close()
    except TimeoutError:
        return {"error": "timeout"}
    except (OSError, ValueError, TypeError, asyncio.IncompleteReadError, RecursionError):
        return {"error": "unavailable"}


def docker_args(docker, image, name, inputs):
    if not re.fullmatch("sha256:[0-9a-f]{64}", image) or "," in str(inputs):
        raise ValueError("Invalid image digest or temporary path")
    return [
        docker,
        "run",
        "-i",
        "--rm",
        "--init",
        "--pull=never",
        "--name",
        name,
        "--network=none",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--user=65534:65534",
        "--pids-limit=64",
        "--cpus=2",
        "--memory=2g",
        "--memory-swap=2g",
        "--ulimit",
        "fsize=12582912:12582912",
        "--ulimit",
        "nofile=128:128",
        "--ulimit",
        "core=0:0",
        "--log-driver=none",
        "--tmpfs",
        "/tmp:rw,noexec,nosuid,nodev,size=128m,mode=1777",
        "--mount",
        f"type=bind,source={inputs},target=/input,readonly",
        image,
    ]


async def execute(docker, image, job):
    if (
        not isinstance(job, dict)
        or set(job) != {"code", "files"}
        or not isinstance(job["code"], str)
        or not 0 < len(job["code"].encode()) <= 24576
    ):
        raise ValueError
    files = decode_files(job["files"])
    name = "kurisu-calc-" + secrets.token_hex(12)
    # The parent stays 0700. Expose only the read-only child to the non-root container.
    with tempfile.TemporaryDirectory(prefix="kurisu-calc-") as root:
        inputs = Path(root) / "input"
        inputs.mkdir()
        for filename, data in files.items():
            path = inputs / filename
            path.write_bytes(data)
            path.chmod(0o444)
        inputs.chmod(0o555)
        proc = None
        try:
            async with asyncio.timeout(68):
                proc = await asyncio.create_subprocess_exec(
                    *docker_args(docker, image, name, inputs),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                proc.stdin.write(job["code"].encode())
                await proc.stdin.drain()
                proc.stdin.close()
                body = bytearray()
                while part := await proc.stdout.read(65536):
                    body.extend(part)
                    if len(body) > RESPONSE_LIMIT:
                        return {"error": "output"}
                if await proc.wait():
                    return {"error": "isolation"}
                return check_result(json.loads(body.decode()))
        except TimeoutError:
            return {"error": "timeout"}
        finally:
            if proc and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
                await asyncio.to_thread(
                    subprocess.run,
                    [docker, "rm", "-f", name],
                    timeout=6,
                    check=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            inputs.chmod(0o700)


SERVICES = ("qqbot", "worker", "gmail", "bilibili", "hustrun", "pixiv", "flaresolverr")
HEALTH_STATES = {
    "running",
    "healthy",
    "starting",
    "unhealthy",
    "exited",
    "restarting",
    "paused",
    "dead",
    "created",
    "unknown",
}


def inspect_services(docker):
    # Only the fixed application roles. No environment, mounts or arbitrary identifiers.
    names = {f"myllm-qqbot-{r}-1": r for r in SERVICES}
    names["kurisu-neronet"] = "neronet"
    rows = subprocess.run(
        [
            docker,
            "inspect",
            "--type",
            "container",
            "--format",
            "{{.Name}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}",
            *names,
        ],
        timeout=4,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
    ).stdout
    result = {}
    for row in rows.splitlines():
        parts = row.lstrip("/").split()
        if len(parts) < 2 or parts[0] not in names:
            continue
        result[names[parts[0]]] = parts[-1] if parts[-1] in HEALTH_STATES else "unknown"
    return result


async def health(directory):
    try:
        async with asyncio.timeout(6):
            reader, writer = await asyncio.open_unix_connection(str(directory / SOCKET))
            try:
                await send(writer, {"health": True}, 256)
                data = await receive(reader, 2048)
                return {k: v for k, v in data.items() if k in (*SERVICES, "neronet") and v in HEALTH_STATES}
            finally:
                writer.close()
    except (OSError, ValueError, TypeError, AttributeError, RecursionError, asyncio.IncompleteReadError):
        return {}


async def serve(directory, docker, image):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = directory.lstat()
    if not stat.S_ISDIR(root.st_mode) or root.st_uid != os.getuid() or root.st_mode & 0o077:
        raise ValueError("Directory must be private and owned by the service user")
    path = directory / SOCKET
    if path.is_socket():
        path.unlink()
    busy = asyncio.Lock()

    async def handle(reader, writer):
        try:
            uid = struct.unpack(
                "3i", writer.get_extra_info("socket").getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )[1]
            if uid != os.getuid():
                return
            if busy.locked():
                await send(writer, {"error": "busy"}, RESPONSE_LIMIT)
                return
            async with busy:
                try:
                    message = await asyncio.wait_for(receive(reader, REQUEST_LIMIT), 8)
                    result = (
                        await asyncio.to_thread(inspect_services, docker)
                        if message == {"health": True}
                        else await execute(docker, image, message)
                    )
                except Exception:
                    result = {"error": "invalid"}
                await asyncio.wait_for(send(writer, result, RESPONSE_LIMIT), 8)
        except (TimeoutError, OSError, ValueError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_unix_server(handle, path)
    path.chmod(0o600)
    async with server:
        await server.serve_forever()


def pinned(image):
    docker = shutil.which("docker")
    if os.getuid() == 0 or not docker or not re.fullmatch(r"[\w./][\w.:/-]{0,180}", image):
        raise ValueError("Use a rootless Docker service and a local image")

    def read(*args):
        return subprocess.check_output([docker, *args], timeout=10, text=True).strip()

    if "name=rootless" not in read("info", "--format", "{{json .SecurityOptions}}"):
        raise ValueError("Only rootless Docker is allowed")
    digest = read("image", "inspect", "--format", "{{.Id}}", image)
    return docker, digest


async def self_test(docker, image):
    code = """import pandas as pd, matplotlib.pyplot as plt, os
df=pd.read_csv('/input/input1.csv')
assert df['value'].sum()==3
assert not os.path.exists('/var/run/docker.sock')
assert not os.path.exists('/app/data/bot.sqlite3')
assert not os.access('/input/input1.csv',os.W_OK)
df.plot(title='测试')
plt.savefig('plot.png')
df.to_excel('sample.xlsx',index=False)
print('OK')
"""
    result = await execute(
        docker,
        image,
        {
            "code": code,
            "files": [{"name": "input1.csv", "data": base64.b64encode(b"value\n1\n2\n").decode()}],
        },
    )
    if "error" in result or "OK" not in result["text"] or len(result["files"]) != 2:
        raise RuntimeError(result.get("error", "invalid results"))
    print("isolated sandbox, resource limits, read-only inputs, PNG and XLSX verified")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--directory", type=Path)
    ap.add_argument("--image", required=True)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    os.umask(0o077)
    docker, image = pinned(args.image)
    if args.self_test:
        asyncio.run(self_test(docker, image))
    else:
        if not args.directory or not args.directory.is_absolute():
            ap.error("Require the absolute path to the private socket directory")
        asyncio.run(serve(args.directory, docker, image))
