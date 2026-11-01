"""Authorize Gmail from an SSH-forwarded desktop loopback redirect."""
from __future__ import annotations

import argparse
import json
import logging
import os
import tempfile
from pathlib import Path

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


def save_credentials(path: Path, contents: str) -> None:
    """Atomically replace the token, with no window where it is world-readable."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=".gmail-token-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        path.chmod(0o600)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main() -> None:
    from google_auth_oauthlib.flow import InstalledAppFlow
    from packages.core.config import Settings

    settings = Settings()
    parser = argparse.ArgumentParser(description="使用 Google 只读权限连接 Gmail")
    parser.add_argument("--client-file", "--client", type=Path, default=settings.gmail_client_file)
    parser.add_argument("--token-file", "--token", type=Path, default=settings.gmail_token_file)
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--no-browser", action="store_true", help="默认不自动打开浏览器")
    args = parser.parse_args()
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
    print(f"先在本机保持 SSH 转发：ssh -N -L {args.port}:127.0.0.1:{args.port} stickv@10.126.126.3", flush=True)
    credentials = flow.run_local_server(
        host="localhost", bind_addr="127.0.0.1", port=args.port,
        open_browser=False, timeout_seconds=600, prompt="consent",
        authorization_prompt_message="请在本机浏览器打开以下 Google 授权地址：\n{url}",
        success_message="Gmail 授权完成，可以关闭此页面。",
    )
    if not credentials.refresh_token:
        raise RuntimeError("Google 未返回长期刷新令牌，请撤销旧授权后重新授权。")
    save_credentials(args.token_file, credentials.to_json())
    print("Gmail 只读授权已保存。请确认 OAuth 应用配置适合长期运行。")


if __name__ == "__main__":
    main()
