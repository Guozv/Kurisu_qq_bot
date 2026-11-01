"""Private headed browser desktop. No browser debugging port is published."""
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from packages.core.config import Settings


def main():
    os.umask(0o077)
    settings = Settings()
    password = settings.chatgpt_web_vnc_password.get_secret_value()
    if len(password) != 8 or not password.isascii():
        raise SystemExit("Set an eight-character CHATGPT_WEB_VNC_PASSWORD via prepare")
    runtime = Path(tempfile.mkdtemp(prefix="kurisu-desktop-"))
    passwd = runtime / "vnc-password"
    children = []
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    try:
        subprocess.run(["x11vnc", "-storepasswd", password, str(passwd)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        desktop_home = runtime / "home"
        desktop_home.mkdir(mode=0o700)
        env = {**os.environ, "DISPLAY": ":99", "HOME": str(desktop_home)}

        def launch(args, *, visible=False):
            child = subprocess.Popen(args, env=env,
                                     stdout=None if visible else subprocess.DEVNULL,
                                     stderr=None if visible else subprocess.DEVNULL)
            children.append(child)
            return child

        xvfb = launch(["Xvfb", ":99", "-screen", "0", "1440x1000x24", "-nolisten", "tcp"])
        for _ in range(100):
            if Path("/tmp/.X11-unix/X99").exists():
                break
            if xvfb.poll() is not None or stop.wait(0.1):
                raise RuntimeError("Display unavailable")
        else:
            raise RuntimeError("Display startup timed out")
        launch(["openbox", "--sm-disable"])
        launch(["x11vnc", "-display", ":99", "-rfbauth", str(passwd), "-rfbport", "5900",
                "-localhost", "-forever", "-shared", "-noxdamage", "-quiet"])
        launch(["websockify", "--web=/usr/share/novnc", "6080", "127.0.0.1:5900"])
        launch([sys.executable, "-m", "services.chatgpt_web"], visible=True)
        while not stop.wait(1):
            if any(child.poll() is not None for child in children):
                raise RuntimeError("A browser desktop component exited")
    except Exception as exc:
        print(f"Browser desktop failed ({type(exc).__name__})", file=sys.stderr)
        raise SystemExit(1) from None
    finally:
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
        for child in reversed(children):
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        shutil.rmtree(runtime, ignore_errors=True)


if __name__ == "__main__":
    main()
