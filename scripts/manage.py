"""Local-only preparation, checks and snapshots. Never print credential values."""
import argparse
import asyncio
import json
import os
import secrets
import subprocess
from datetime import datetime
from pathlib import Path

from dotenv import dotenv_values, set_key

from packages.core.config import Settings
from packages.core.db import Database

ROOT = Path(__file__).resolve().parents[1]


def runtime_ids():
    """Rootless container UID 0 maps to the unprivileged host account."""
    try:
        result = subprocess.run(
            ["docker", "info", "--format", "{{json .SecurityOptions}}"],
            capture_output=True, text=True, timeout=10, check=True,
        )
        options = json.loads(result.stdout)
        if "name=rootless" in options:
            return 0, 0
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        pass
    return os.getuid(), os.getgid()


def prepare():
    env = ROOT / ".env"
    if not env.exists():
        env.write_text((ROOT / ".env.example").read_text())
    os.chmod(env, 0o600)
    values = dotenv_values(env)
    for key in ("ONEBOT_ACCESS_TOKEN", "NAPCAT_WEBUI_TOKEN", "CHATGPT_WEB_TOKEN"):
        if not values.get(key):
            set_key(env, key, secrets.token_urlsafe(36), quote_mode="always")
    if not values.get("CHATGPT_WEB_VNC_PASSWORD"):
        set_key(env, "CHATGPT_WEB_VNC_PASSWORD", secrets.token_urlsafe(6), quote_mode="always")
    for key, default in {"CHATGPT_WEB_ENABLED": "false", "CHATGPT_WEB_URL": "http://chatgpt-web:8090",
                         "CHATGPT_WEB_TIMEOUT_SECONDS": "180"}.items():
        if key not in values:
            set_key(env, key, default, quote_mode="never")
    uid, gid = runtime_ids()
    set_key(env, "HOST_UID", str(uid), quote_mode="never")
    set_key(env, "HOST_GID", str(gid), quote_mode="never")
    settings = Settings()
    if not settings.bot_qq or not settings.owner_qq:
        raise SystemExit("Fill BOT_QQ and OWNER_QQ first")
    for name in ("data", "secrets", "data/napcat/qq", "data/napcat/config", "data/napcat/plugins", "data/chatgpt-web"):
        path = ROOT / name
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o700)
    config = ROOT / "data/napcat/config" / f"onebot11_{settings.bot_qq}.json"
    if not config.exists():
        token = settings.onebot_access_token.get_secret_value()
        config.write_text(json.dumps({"network": {
            "httpServers": [{"name": "private-http", "enable": True, "host": "0.0.0.0", "port": 5700,
                             "enableCors": False, "enableWebsocket": False, "messagePostFormat": "array", "token": token}],
            "httpSseServers": [], "httpClients": [], "websocketServers": [],
            "websocketClients": [{"name": "nonebot", "enable": True, "url": "ws://qqbot:8080/onebot/v11/ws",
                                  "messagePostFormat": "array", "reportSelfMessage": False, "reconnectInterval": 5000,
                                  "heartInterval": 30000, "token": token}]},
            "musicSignUrl": "", "enableLocalFile2Url": False, "parseMultMsg": False}, indent=2))
        config.chmod(0o600)
    # The Docker entrypoint initializes the global file when absent. Seed it
    # too so it never creates an unauthenticated fallback connection.
    generic = config.with_name("onebot11.json")
    if not generic.exists():
        generic.write_text(config.read_text())
        generic.chmod(0o600)
    Database(settings.database_path)
    print("Prepared independent config/data directories. Credential values were not printed.")


def check():
    s = Settings()
    print(json.dumps({"bot_qq": s.bot_qq, "owner_qq": s.owner_qq,
                      "llm_configured": bool(s.llm_base_url and s.llm_model),
                      "llm_key_present": bool(s.llm_api_key.get_secret_value()),
                      "gmail_client_present": s.gmail_client_file.exists(), "gmail_token_present": s.gmail_token_file.exists(),
                      "itad_key_present": bool(s.itad_api_key.get_secret_value()),
                      "onebot_token_present": bool(s.onebot_access_token.get_secret_value()),
                      "chatgpt_web_default_enabled": s.chatgpt_web_enabled,
                      "chatgpt_web_token_present": bool(s.chatgpt_web_token.get_secret_value()),
                      "groups": s.group_ids}, ensure_ascii=False, indent=2))


async def doctor():
    from packages.core.llm import LLMClient
    from packages.core.napcat import NapCatClient
    from packages.core.webchat import WebChatClient
    from services.gmail_notifier.service import GmailNotifier
    from services.steam_notifier import SteamService
    settings = Settings()
    db = Database(settings.database_path)
    print("QQ login:", "ready" if await NapCatClient(settings).ready() else "waiting")
    if settings.chatgpt_web_token.get_secret_value():
        print("ChatGPT browser:", (await WebChatClient(settings, db).status())["status"])
    llm = LLMClient(settings)
    if llm.configured:
        try:
            await llm.complete([{"role": "user", "content": "请回复OK。"}], max_tokens=16)
            print("LLM: ready")
        except Exception as exc:
            print("LLM:", type(exc).__name__)
    else:
        print("LLM: awaiting_configuration")
    for name, service in (("Gmail", GmailNotifier(settings, db, llm)), ("Steam", SteamService(settings, db))):
        try:
            print(name + ":", await service.tick())
        except Exception as exc:
            print(name + ":", type(exc).__name__)


def pin_images():
    env = ROOT / ".env"
    values = dotenv_values(env)
    for key in ("NAPCAT_IMAGE", "PYTHON_IMAGE"):
        image = values[key]
        subprocess.run(["docker", "pull", image], check=True)
        result = subprocess.run(["docker", "image", "inspect", "--format", "{{index .RepoDigests 0}}", image],
                                check=True, capture_output=True, text=True)
        digest = result.stdout.strip()
        if "@sha256:" not in digest:
            raise SystemExit("Unable to resolve image digest")
        set_key(env, key, digest, quote_mode="never")
    print("Image digests pinned in .env")


def main():
    os.chdir(ROOT)
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["prepare", "check", "doctor", "pin-images", "backup"])
    action = parser.parse_args().command
    if action == "prepare":
        prepare()
    elif action == "check":
        check()
    elif action == "doctor":
        asyncio.run(doctor())
    elif action == "pin-images":
        pin_images()
    else:
        from packages.core.maintenance import backup
        s = Settings()
        print(backup(Database(s.database_path), s.data_dir / "backups", datetime.now().date().isoformat()))


if __name__ == "__main__":
    main()
