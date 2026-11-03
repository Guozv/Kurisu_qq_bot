"""Prepare independent management credentials without printing passwords."""
import argparse
import fcntl
import json
import os
import secrets
from pathlib import Path

from services.admin_web.auth import password_hash
from services.admin_web.server import AdminConfig, load_config

ROOT = Path(__file__).resolve().parents[1]


def private_write(path, contents):
    if path.is_symlink():
        raise ValueError("Credential files must be ordinary files")
    temporary = path.with_name(path.name + ".new")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def prepare(root, public_url, *, reset_password=False):
    directory = Path(root) / "secrets"
    if any(part.is_symlink() for part in (directory, *directory.parents)):
        raise ValueError("Credential directory must be an ordinary directory")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    lock_path = directory / "qq-admin.lock"
    descriptor = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = directory / "qq-admin.env"
        access_path = directory / "qq-admin-access.json"
        previous = load_config(path) if path.exists() else None
        password = secrets.token_urlsafe(24) if reset_password or previous is None else None
        encoded = password_hash(password) if password else previous.password_hash
        config = AdminConfig(public_url.rstrip("/"), encoded, previous.port if previous else 16100)
        if password:
            private_write(access_path, json.dumps({"url": config.public_url, "password": password}, indent=2) + "\n")
        elif access_path.is_file() and not access_path.is_symlink():
            access = json.loads(access_path.read_text())
            access["url"] = config.public_url
            private_write(access_path, json.dumps(access, indent=2) + "\n")
        private_write(path, f"ADMIN_PUBLIC_URL={config.public_url}\nADMIN_PORT={config.port}\n"
                            f"ADMIN_PASSWORD_HASH='{config.password_hash}'\n")
    return access_path


def main():
    parser = argparse.ArgumentParser(description="Prepare the QQ management website")
    parser.add_argument("--public-url", required=True)
    parser.add_argument("--reset-password", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    access_path = prepare(ROOT, args.public_url, reset_password=args.reset_password)
    print(f"Admin configuration ready. Login details are saved in {access_path} (mode 600).")


if __name__ == "__main__":
    main()
