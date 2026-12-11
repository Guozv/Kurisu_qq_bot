"""Local-only preparation, checks and snapshots. Never print credential values."""
import argparse
import asyncio
import json
import math
import os
import re
import secrets
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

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


def _prepare_gmail_secrets(env, values):
    """Narrow the container mount without exposing host-only SMTP credentials."""
    secret_root = ROOT / "secrets"
    destination = secret_root / "gmail"
    if secret_root.is_symlink() or destination.is_symlink():
        raise SystemExit("Gmail 凭据目录不能使用符号链接；请使用 secrets/gmail 普通目录。")
    secret_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    secret_root.chmod(0o700)
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination.chmod(0o700)

    def validate_custom_path(key, value):
        supplied = Path(value)
        host_path = supplied if supplied.is_absolute() else ROOT / supplied
        resolved = host_path.resolve()
        normalized = Path(os.path.normpath(str(supplied)))
        under_host_secret = resolved.is_relative_to(secret_root.resolve())
        under_host_gmail = resolved.is_relative_to(destination.resolve())
        under_container_secret = normalized.is_absolute() and normalized.is_relative_to(Path("/app/secrets"))
        under_container_gmail = normalized.is_absolute() and normalized.is_relative_to(Path("/app/secrets/gmail"))
        if ((under_host_secret and not under_host_gmail)
                or (under_container_secret and not under_container_gmail)):
            raise SystemExit(f"{key} 使用了 secrets/gmail 之外的自定义凭据路径。"
                             "请手动把该文件放到 secrets/gmail 并更新配置；未自动移动或改写。")

    migrations = []
    for key, filename in (("GMAIL_CLIENT_FILE", "gmail-client.json"), ("GMAIL_TOKEN_FILE", "gmail-token.json")):
        value = values.get(key)
        legacy_relative = Path("secrets") / filename
        new_relative = Path("secrets/gmail") / filename
        legacy = value is None or not value.strip() or Path(value) == legacy_relative
        if legacy:
            migrations.append((key, filename, new_relative))
        else:
            # The old mount made custom paths directly beneath secrets visible.
            # Preserve custom values, but fail explicitly if the new mount cannot expose them.
            validate_custom_path(key, value)
        if os.environ.get(key):
            validate_custom_path(key, os.environ[key])
    for key, filename, new_relative in migrations:
        old, new = secret_root / filename, ROOT / new_relative
        if new.is_symlink() or old.is_symlink():
            raise SystemExit(f"{key} 的凭据文件不能使用符号链接；请使用 secrets/gmail 普通文件。")
        if new.exists() and not new.is_file():
            raise SystemExit(f"{key} 的新凭据路径不是普通文件。")
        if not new.exists() and old.exists():
            if not old.is_file():
                raise SystemExit(f"{key} 的旧凭据路径不是普通文件，未自动迁移。")
            descriptor = None
            created = False
            try:
                descriptor = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                created = True
                with os.fdopen(descriptor, "wb") as output:
                    descriptor = None
                    with old.open("rb") as source:
                        shutil.copyfileobj(source, output)
                    output.flush()
                    os.fsync(output.fileno())
            except FileExistsError:
                # A concurrently completed authorization owns the new file.
                pass
            except BaseException:
                if created:
                    new.unlink(missing_ok=True)
                raise
            finally:
                if descriptor is not None:
                    os.close(descriptor)
        if new.is_file():
            new.chmod(0o600)
        set_key(env, key, str(new_relative), quote_mode="never")


def prepare():
    hust = ROOT / 'secrets/hustrun'
    hust.mkdir(parents=True, exist_ok=True, mode=0o700)
    hust.chmod(0o700)
    key = hust / 'service-token'
    if not key.exists():
        fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd,'w') as stream:
            stream.write(secrets.token_urlsafe(48))
    key.chmod(0o600)
    env = ROOT / ".env"
    if not env.exists():
        env.write_text((ROOT / ".env.example").read_text())
    os.chmod(env, 0o600)
    values = dotenv_values(env)
    _prepare_gmail_secrets(env, values)
    for key in ("ONEBOT_ACCESS_TOKEN", "NAPCAT_WEBUI_TOKEN", "CHATGPT_WEB_TOKEN", "SPEECH_ACCESS_TOKEN", "PIXIV_SERVICE_TOKEN"):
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
    for name in ("data", "secrets", "secrets/gmail", "data/napcat/qq", "data/napcat/config", "data/napcat/plugins", "data/chatgpt-web", "data/speech-model"):
        path = ROOT / name
        path.mkdir(parents=True, exist_ok=True)
        path.chmod(0o700)
    pixiv_secrets = ROOT / "secrets/pixiv"
    cookie_file = pixiv_secrets / "cookies.txt"
    if pixiv_secrets.is_symlink() or cookie_file.is_symlink():
        raise SystemExit("Pixiv 凭据路径必须为普通目录和文件。")
    pixiv_secrets.mkdir(exist_ok=True, mode=0o700)
    pixiv_secrets.chmod(0o700)
    if cookie_file.is_file():
        cookie_file.chmod(0o600)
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


def qq_maintenance(seconds=300, *, clear=False, owner=None, renew=False):
    if not 1 <= seconds <= 86400:
        raise ValueError("maintenance seconds must be between 1 and 86400")
    if renew and not owner:
        raise ValueError("renew requires a maintenance owner")
    settings = Settings()
    db = Database(settings.database_path)
    now = time.time()
    with db.transaction() as conn:
        row = conn.execute("SELECT value FROM state WHERE namespace=? AND key=?",
                           ("qq_supervisor", "maintenance")).fetchone()
        current = json.loads(row[0]) if row else {}
        active = isinstance(current, dict) and current.get("until", 0) > now
        current_owner = current.get("owner") if isinstance(current, dict) else None
        if owner and ((clear and current_owner != owner)
                      or (renew and (not active or current_owner != owner))
                      or (not clear and not renew and active and current_owner != owner)):
            return False
        value = {"until": 0 if clear else now + seconds, "reason": "deployment"}
        if owner and not clear:
            value["owner"] = owner
        conn.execute("INSERT INTO state VALUES(?,?,?) ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value",
                     ("qq_supervisor", "maintenance", json.dumps(value)))
    return True


async def qq_status():
    from packages.core.qq_probe import probe, supervisor_status
    settings = Settings()
    db = Database(settings.database_path)
    result = None
    compose = ROOT / "compose.yaml"
    if compose.is_file() and (settings.qq_protocol_backend == "neronet"
                             or urlsplit(settings.napcat_http_url).hostname == "napcat"):
        result = {"ready": False, "status": "onebot_unreachable", "reason": "container_probe_unavailable",
                  "heartbeat_age_seconds": None}
        try:
            process = await asyncio.create_subprocess_exec(
                "docker", "compose", "-p", "myllm-qqbot", "-f", str(compose), "exec", "-T", "qqbot",
                "python", "-m", "packages.core.qq_probe", stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                stdout, _ = await asyncio.wait_for(process.communicate(), timeout=10)
            except TimeoutError:
                process.kill()
                await process.communicate()
                raise
            data = json.loads(stdout) if process.returncode == 0 else None
            statuses = {"online", "wrong_account", "onebot_unreachable", "transport_stale", "not_configured",
                        "network_unresponsive", "network_unverified"}
            if (isinstance(data, dict) and isinstance(data.get("ready"), bool) and data.get("status") in statuses
                    and isinstance(data.get("reason"), str)
                    and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", data["reason"])):
                age = data.get("heartbeat_age_seconds")
                result = {"ready": data["ready"], "status": data["status"], "reason": data["reason"],
                          "heartbeat_age_seconds": age if isinstance(age, (int, float))
                          and not isinstance(age, bool) and math.isfinite(age) and age >= 0 else None}
        except (OSError, TimeoutError, ValueError, TypeError):
            pass
    else:
        result = await probe(settings, db)
    print(json.dumps({"probe": result, "supervisor": supervisor_status(db)},
                     ensure_ascii=False, allow_nan=False))


def main():
    os.chdir(ROOT)
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["prepare", "check", "doctor", "pin-images", "backup",
                                            "qq-status", "qq-maintenance"])
    parser.add_argument("--seconds", type=int, default=300)
    parser.add_argument("--clear", action="store_true")
    parser.add_argument("--owner", help="Optional owner token for deployment lease coordination")
    parser.add_argument("--renew", action="store_true", help="Renew an existing owned maintenance lease")
    args = parser.parse_args()
    action = args.command
    if action == "prepare":
        prepare()
    elif action == "check":
        check()
    elif action == "doctor":
        asyncio.run(doctor())
    elif action == "pin-images":
        pin_images()
    elif action == "qq-status":
        asyncio.run(qq_status())
    elif action == "qq-maintenance":
        try:
            changed = qq_maintenance(args.seconds, clear=args.clear, owner=args.owner, renew=args.renew)
        except ValueError as exc:
            parser.error(str(exc))
        print("QQ maintenance updated." if changed else "QQ maintenance lease not owned or no longer active.")
        if not changed and not args.clear:
            raise SystemExit(1)
    else:
        from packages.core.maintenance import backup
        s = Settings()
        print(backup(Database(s.database_path), s.data_dir / "backups", datetime.now().date().isoformat()))


if __name__ == "__main__":
    main()
