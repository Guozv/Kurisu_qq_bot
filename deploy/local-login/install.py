"""Install a per-user Windows handler using the current WSL distribution and SSH identity."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

BASE = Path(__file__).resolve().parent
WIN = Path("/mnt/c/Windows")
USER = Path.home() / ".local/share/kurisu-auth"
CSP = WIN / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
PS = WIN / "System32/WindowsPowerShell/v1.0/powershell.exe"


def run(*args):
    return subprocess.check_output(list(map(str, args)), timeout=45).decode("utf-8").strip()


def destination():
    path = run(
        PS,
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8; [Environment]::GetFolderPath('LocalApplicationData')",
    )
    if not re.fullmatch(r"[A-Za-z]:\\[^\"\n\r]+", path):
        raise ValueError("无法识别 Windows 用户目录")
    return Path(run("wslpath", "-u", path)) / "KurisuLogin"


def install(server):
    target = destination()
    target.mkdir(exist_ok=True)
    exe = target / "KurisuLogin.exe"
    if server == "remove":
        if exe.is_file():
            run(exe, "--unregister")
        for p in (exe, target / "destination.txt", USER / "server.json", USER / "client.py"):
            p.unlink(missing_ok=True)
        print("已卸载。专用浏览器配置可由本人在 Windows 删除。")
        return
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,62}@[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", server):
        raise ValueError("必须提供 SSH 用户与服务器")
    distro, user = os.environ["WSL_DISTRO_NAME"], run("id", "-un")
    client = USER / "client.py"
    if not all(
        re.fullmatch(r"[a-zA-Z0-9_./-]+", v) and not v.startswith("-") for v in (distro, user, str(client))
    ):
        raise ValueError("WSL 名称或路径不兼容")
    USER.mkdir(parents=True, mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=target) as tmp:
        code = (BASE / "Launcher.cs").read_text()
        for key, val in {"DISTRO": distro, "USER": user, "CLIENT": str(client)}.items():
            code = code.replace("@@" + key + "@@", val)
        src = Path(tmp) / "Login.cs"
        src.write_text(code, encoding="utf-8-sig")
        staged = Path(tmp) / exe.name
        subprocess.run(
            [
                CSP,
                "/nologo",
                "/target:winexe",
                "/r:System.Windows.Forms.dll",
                "/out:" + run("wslpath", "-w", staged),
                run("wslpath", "-w", src),
            ],
            check=True,
        )
        os.replace(staged, exe)
    shutil.copyfile(BASE.parents[1] / "scripts/local_login.py", client)
    (USER / "server.json").write_text(json.dumps({"server": server}))
    (target / "destination.txt").write_text(server)
    run(exe, "--register")
    run(exe, "--registered")
    print("已注册 Kurisu 本机助手。可从账号中心启动，或运行 KurisuLogin.exe --doctor 自检。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("server", help="user@host 或 remove")
    install(parser.parse_args().server)
