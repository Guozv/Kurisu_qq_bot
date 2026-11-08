import base64
import hashlib
import hmac
import json
import sys
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

UPSTREAM = Path(__file__).resolve().parents[2] / "third_party/hustrun"
sys.path.insert(0, str(UPSTREAM))


def home(settings, qq, revision):
    root = Path("secrets/hustrun").absolute() / str(settings.bot_qq) / str(qq) / str(revision)
    if any(p.is_symlink() for p in (root, *root.parents)):
        raise ValueError("Unsafe credential directory")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    for p in (root, root.parent, root.parent.parent):
        p.chmod(0o700)
    config = root / "config.yaml"
    if not config.exists():
        import yaml

        data = {
            "paths": {
                k: str(root / v)
                for k, v in [
                    ("header_xml", "HEADER.xml"),
                    ("userinfo_xml", "USERINFO.xml"),
                    ("school_xml", "SCHOOL.xml"),
                ]
            },
            "auth": {"server_url": "https://petzjk.hust.edu.cn/cgapp-server"},
            "device": {
                "imei": str(uuid.uuid4()),
                "user_agent": "hzkjapp/1.0.9(Linux;Android 15;OnePlus/TP1A.220905.001)",
                "phone_version": "PJE110,35,15|1.0.9",
            },
            "upload": {"aes_encoding": "base64", "token_header": "cgAuthorization", "skip_sensor": False},
        }
        config.write_text(yaml.safe_dump(data))
        config.chmod(0o600)
    return root


def save_login(settings, store, qq, revision, result, username):
    from hustrun.cas_login import update_header_xml

    root = home(settings, qq, revision)
    header = root / "HEADER.xml"
    header.write_text("<map/>")
    header.chmod(0o600)
    update_header_xml(str(header), result, backup=False)
    user = ET.Element("map")
    ET.SubElement(user, "string", name="USERXH").text = result.xh or username
    ET.SubElement(user, "string", name="USERNAME").text = store.require(qq)["name"]
    ET.ElementTree(user).write(root / "USERINFO.xml", encoding="utf-8")
    (root / "USERINFO.xml").chmod(0o600)
    token_payload = result.token.split(".")[1]
    expires = json.loads(base64.urlsafe_b64decode(token_payload + "=" * (-len(token_payload) % 4))).get(
        "exp", 0
    )
    key = Path("secrets/hustrun/service-token").read_bytes().strip()
    account = hmac.new(key, (result.xh or username).encode(), hashlib.sha256).hexdigest()
    try:
        store.login_saved(qq, revision, account, username[:2] + "***" + username[-2:], expires)
    except Exception:
        header.unlink(missing_ok=True)
        raise


def prepare_job(settings, job):
    root = settings.data_dir / "hustrun" / str(settings.bot_qq) / str(job["qq"]) / str(job["id"])
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root.chmod(0o700)
    return root.absolute()
