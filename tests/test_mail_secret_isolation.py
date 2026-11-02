"""Host-only SMTP authorization must stay outside every ordinary container mount."""
import stat
from pathlib import Path

import pytest
from dotenv import dotenv_values

from packages.core.config import Settings
from scripts import manage

PROJECT = Path(__file__).resolve().parents[1]
KEYS = {"GMAIL_CLIENT_FILE": "gmail-client.json", "GMAIL_TOKEN_FILE": "gmail-token.json"}


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(manage, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)
    return tmp_path


def env_file(root, extra=""):
    path = root / ".env"
    path.write_text("BOT_QQ=800\nOWNER_QQ=900\n" + extra)
    return path


def credential(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(0o600)


def migrate(env):
    manage._prepare_gmail_secrets(env, dotenv_values(env))


@pytest.mark.parametrize("mode", ["old_defaults", "missing_keys", "empty_values"])
def test_default_credentials_are_copied_to_private_gmail_mount_and_old_files_remain(root, mode):
    extra = ""
    if mode == "old_defaults":
        extra = "GMAIL_CLIENT_FILE=secrets/gmail-client.json\nGMAIL_TOKEN_FILE=secrets/gmail-token.json\n"
    elif mode == "empty_values":
        extra = "GMAIL_CLIENT_FILE=\nGMAIL_TOKEN_FILE\n"
    env = env_file(root, extra)
    for key, filename in KEYS.items():
        credential(root / "secrets" / filename, '{"fake": "' + key + '"}')
    mail = root / "secrets/qq-alert-mail.env"
    credential(mail, "SMTP_AUTH_CODE=synthetic-host-only-secret\n")
    mail_before = mail.read_bytes()
    migrate(env)
    values = dotenv_values(env)
    for key, filename in KEYS.items():
        old, new = root / "secrets" / filename, root / "secrets/gmail" / filename
        assert values[key] == f"secrets/gmail/{filename}"
        assert new.read_bytes() == old.read_bytes()
        assert stat.S_IMODE(new.stat().st_mode) == 0o600
    assert stat.S_IMODE((root / "secrets").stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "secrets/gmail").stat().st_mode) == 0o700
    assert mail.read_bytes() == mail_before
    assert not (root / "secrets/gmail/qq-alert-mail.env").exists()


def test_new_credentials_are_never_overwritten_by_legacy_files(root):
    env = env_file(root, "GMAIL_CLIENT_FILE=secrets/gmail-client.json\nGMAIL_TOKEN_FILE=secrets/gmail-token.json\n")
    for filename in KEYS.values():
        credential(root / "secrets" / filename, "legacy-content")
        credential(root / "secrets/gmail" / filename, "new-authorized-content")
    migrate(env)
    for filename in KEYS.values():
        assert (root / "secrets/gmail" / filename).read_text() == "new-authorized-content"
        assert (root / "secrets" / filename).read_text() == "legacy-content"


def test_unconfigured_gmail_updates_paths_without_creating_fake_credentials(root):
    env = env_file(root)
    migrate(env)
    for key, filename in KEYS.items():
        assert dotenv_values(env)[key] == f"secrets/gmail/{filename}"
        assert not (root / "secrets/gmail" / filename).exists()


def test_custom_visible_paths_are_preserved_without_copying_legacy_defaults(root):
    env = env_file(root, "GMAIL_CLIENT_FILE=secrets/gmail/custom-client.json\nGMAIL_TOKEN_FILE=data/custom-token.json\n")
    original = env.read_bytes()
    credential(root / "secrets/gmail/custom-client.json", "custom-client")
    credential(root / "data/custom-token.json", "custom-token")
    credential(root / "secrets/gmail-client.json", "legacy-client")
    migrate(env)
    assert env.read_bytes() == original
    assert (root / "secrets/gmail/custom-client.json").read_text() == "custom-client"
    assert (root / "data/custom-token.json").read_text() == "custom-token"
    assert not (root / "secrets/gmail/gmail-client.json").exists()


@pytest.mark.parametrize("custom", [
    "secrets/custom-client.json", "secrets/gmail/../qq-alert-mail.env",
    "/app/secrets/custom-client.json", "/app/secrets/gmail/../qq-alert-mail.env",
])
def test_invisible_custom_secret_paths_fail_clearly_without_rewriting_or_moving(root, custom):
    env = env_file(root, f"GMAIL_CLIENT_FILE={custom}\n")
    before = env.read_bytes()
    credential(root / "secrets/gmail-token.json", "legacy-token")
    with pytest.raises(SystemExit, match="GMAIL_CLIENT_FILE.*secrets/gmail"):
        migrate(env)
    assert env.read_bytes() == before
    assert (root / "secrets/gmail-token.json").read_text() == "legacy-token"
    assert not (root / "secrets/gmail/gmail-token.json").exists()


def test_absolute_host_custom_secret_path_is_not_silently_lost(root):
    path = root / "secrets/custom-client.json"
    credential(path, "custom")
    env = env_file(root, f"GMAIL_CLIENT_FILE={path}\n")
    before = env.read_bytes()
    with pytest.raises(SystemExit, match="GMAIL_CLIENT_FILE"):
        migrate(env)
    assert path.read_text() == "custom" and env.read_bytes() == before


def test_environment_override_cannot_keep_an_unmounted_legacy_secret_path(root, monkeypatch):
    env = env_file(root)
    monkeypatch.setenv("GMAIL_CLIENT_FILE", "secrets/other-client.json")
    with pytest.raises(SystemExit, match="GMAIL_CLIENT_FILE"):
        migrate(env)


@pytest.mark.parametrize("linked", ["directory", "old_file", "new_file"])
def test_migration_does_not_follow_secret_symlinks(root, linked):
    env = env_file(root)
    outside = root / "outside"
    outside.mkdir()
    credential(outside / "secret.json", "host-only-value")
    if linked == "directory":
        (root / "secrets").mkdir()
        (root / "secrets/gmail").symlink_to(outside, target_is_directory=True)
    elif linked == "old_file":
        (root / "secrets").mkdir()
        (root / "secrets/gmail-client.json").symlink_to(outside / "secret.json")
    else:
        (root / "secrets/gmail").mkdir(parents=True)
        (root / "secrets/gmail/gmail-client.json").symlink_to(outside / "secret.json")
    with pytest.raises(SystemExit, match="符号链接"):
        migrate(env)
    assert (outside / "secret.json").read_text() == "host-only-value"


def test_prepare_integrates_migration_before_loading_runtime_settings(root, monkeypatch):
    env = env_file(root, "GMAIL_CLIENT_FILE=secrets/gmail-client.json\nGMAIL_TOKEN_FILE=secrets/gmail-token.json\n")
    credential(root / "secrets/gmail-client.json", '{"installed": {"fake": true}}')
    credential(root / "secrets/gmail-token.json", '{"token": "synthetic-token"}')
    monkeypatch.setattr(manage, "runtime_ids", lambda: (0, 0))
    manage.prepare()
    settings = Settings()
    assert settings.gmail_client_file.read_text() == '{"installed": {"fake": true}}'
    assert settings.gmail_token_file.read_text() == '{"token": "synthetic-token"}'
    assert dotenv_values(env)["GMAIL_CLIENT_FILE"] == "secrets/gmail/gmail-client.json"
    assert (root / "data/bot.sqlite3").exists()


def test_container_mount_and_defaults_exclude_host_only_smtp_authorization(monkeypatch):
    for key in KEYS:
        monkeypatch.delenv(key, raising=False)
    settings = Settings(_env_file=None)
    assert settings.gmail_client_file == Path("secrets/gmail/gmail-client.json")
    assert settings.gmail_token_file == Path("secrets/gmail/gmail-token.json")
    compose = (PROJECT / "compose.yaml").read_text()
    assert "./secrets/gmail:/app/secrets/gmail" in compose
    assert "./secrets:/app/secrets" not in compose
    assert "qq-alert-mail.env" not in compose
    assert "smtp_auth_code" not in Settings.model_fields
    assert "SMTP_AUTH_CODE" not in dotenv_values(PROJECT / ".env.example")
