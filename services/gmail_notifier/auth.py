"""Authorize Gmail from an SSH-forwarded desktop loopback redirect."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
from pathlib import Path

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


def credential_revision(path: Path) -> tuple[int, ...]:
    info = path.stat()
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def save_credentials(path: Path, contents: str, *, expected=None) -> tuple[int, ...]:
    """Atomically replace the token, with no window where it is world-readable."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=".gmail-token-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        # The interactive authorizer and worker must not overwrite each other's
        # newer authorization while a remote refresh is in flight.
        with (path.parent / ".gmail-auth.lock").open("a") as lock:
            if os.name == "posix":
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX)
            if expected is not None and credential_revision(path) != expected:
                raise ValueError("Gmail authorization was replaced")
            os.replace(temporary, path)
            path.chmod(0o600)
            return credential_revision(path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main() -> None:
    from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError
    from packages.core.config import Settings

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    settings = Settings()
    parser = argparse.ArgumentParser(description="使用 Google 只读权限连接 Gmail")
    parser.add_argument("--client-file", "--client", type=Path, default=settings.gmail_client_file)
    parser.add_argument("--token-file", "--token", type=Path, default=settings.gmail_token_file)
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--timeout-seconds", type=int, default=1800, help="等待浏览器授权的秒数，默认30分钟")
    parser.add_argument("--no-browser", action="store_true", help="默认不自动打开浏览器")
    args = parser.parse_args()
    if not 60 <= args.timeout_seconds <= 3600:
        parser.error("授权等待时间必须在60–3600秒内。")
    if not args.client_file.is_file():
        parser.error("找不到 Google OAuth 客户端文件，请先下载 Desktop app 类型的 JSON 文件。")
    client = json.loads(args.client_file.read_text(encoding="utf-8"))
    if "installed" not in client:
        parser.error("需要 Desktop app 类型的 OAuth 客户端。")
    # The local callback contains an authorization code; never log HTTP access.
    logging.getLogger("wsgiref").setLevel(logging.CRITICAL)
    logging.getLogger("google_auth_oauthlib.flow").setLevel(logging.CRITICAL)
    logging.getLogger("requests_oauthlib").setLevel(logging.WARNING)
    logging.getLogger("oauthlib").setLevel(logging.WARNING)
    flow = InstalledAppFlow.from_client_config(client, scopes=SCOPES)
    print(
        f"先在本机保持 SSH 转发：ssh -N -L {args.port}:127.0.0.1:{args.port} user@server.example", flush=True
    )
    try:
        credentials = flow.run_local_server(
            host="localhost",
            bind_addr="127.0.0.1",
            port=args.port,
            open_browser=False,
            timeout_seconds=args.timeout_seconds,
            prompt="consent",
            authorization_prompt_message="请在本机浏览器打开以下 Google 授权地址：\n{url}",
            success_message="已收到 Gmail 授权回调。请返回聊天，等待服务器保存和验证授权。",
        )
    except WSGITimeoutError:
        raise SystemExit("等待浏览器授权已超时。请重新运行授权命令并使用新链接；旧回调链接已失效。") from None
    if not credentials.refresh_token:
        raise RuntimeError("Google 未返回长期刷新令牌，请撤销旧授权后重新授权。")
    save_credentials(args.token_file, credentials.to_json())
    print("Gmail 只读授权已保存。请确认 OAuth 应用配置适合长期运行。")


if __name__ == "__main__":
    main()
