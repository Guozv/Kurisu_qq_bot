"""Bound browser work across clients sharing a host; reap only our opt-in session."""
import asyncio
import fcntl
import json
import os
import sys
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

WARM_SESSION = "kurisu-managed-short-reuse"
_inflight = {}


class Busy(Exception):
    """Another browser job owns the shared capacity."""


@contextmanager
def locked(directory, *, reader=False):
    path = Path(directory) / "lease"
    if reader:
        stream = path.open("r", encoding="ascii")
    else:
        path.parent.mkdir(exist_ok=True, parents=True)
        stream = path.open("a+", encoding="ascii")
        os.fchmod(stream.fileno(), 0o644)
    with stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Busy from exc
        state = path.with_name("state.json")
        yield state, json.loads(state.read_text()) if state.exists() else {}


def record(path, fence, idle):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps({"fence": fence, "idle": idle}), encoding="ascii")
    temp.chmod(0o644)
    temp.replace(path)


async def limited(directory, key, timeout, idle, action):
    """Share identical local jobs. The file lease also rejects cross-process overlap."""
    ident = (asyncio.get_running_loop(), str(directory), key)
    if ident in _inflight:
        return await asyncio.shield(_inflight[ident])
    if len(_inflight) >= 8:
        raise Busy

    async def run():
        with locked(directory) as (stream, state):
            now = time.time()
            if state.get("fence", 0) > now:
                raise Busy
            # A disconnected client cannot cancel a browser already running in the server.
            fence = now + timeout + 10
            record(stream, fence, fence + idle if idle else state.get("idle", 0))
            result = await action()
            record(stream, 0, time.time() + idle if idle else state.get("idle", 0))
            return result

    task = asyncio.create_task(run())
    _inflight[ident] = task

    def done(finished):
        _inflight.pop(ident, None)
        if not finished.cancelled():
            finished.exception()

    task.add_done_callback(done)
    return await asyncio.shield(task)


def reap(directory, sessions, destroy):
    try:
        with locked(directory, reader=True) as (_, state):
            now = time.time()
            if 0 < state.get("idle", 0) <= now and state.get("fence", 0) <= now:
                if WARM_SESSION in sessions():
                    destroy(WARM_SESSION)
    except (FileNotFoundError, Busy):
        pass


def health(directory):
    base = "http://127.0.0.1:8191"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(base + "/health", timeout=3) as response:
        if response.status != 200:
            raise RuntimeError("solver is unavailable")

    def command(cmd, **options):
        request = urllib.request.Request(base + "/v1", data=json.dumps({"cmd": cmd, **options}).encode(),
                                         headers={"Content-Type": "application/json"})
        with opener.open(request, timeout=8) as response:
            result = json.load(response)
        if result.get("status") != "ok":
            raise RuntimeError("solver housekeeping failed")
        return result

    reap(directory, lambda: command("sessions.list")["sessions"],
         lambda name: command("sessions.destroy", session=name))


if __name__ == "__main__":
    health(sys.argv[1])
