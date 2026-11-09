import json
import sys
from types import SimpleNamespace

import pytest
from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError
from packages.core import config
from services.gmail_notifier import auth


@pytest.fixture
def setup(tmp_path, monkeypatch):
    client = tmp_path / "client.json"
    token = tmp_path / "token.json"
    client.write_text(json.dumps({"installed": {"client_id": "synthetic-client"}}))
    monkeypatch.setattr(
        config, "Settings", lambda: SimpleNamespace(gmail_client_file=client, gmail_token_file=token)
    )
    monkeypatch.setattr(sys, "argv", ["gmail-auth", "--no-browser", "--port", "18084"])
    return token


def test_cli_uses_longer_wait_and_saves_only_after_authorization(setup, monkeypatch):
    seen = {}

    class Flow:
        def run_local_server(self, **kwargs):
            seen.update(kwargs)
            return SimpleNamespace(
                refresh_token="synthetic-refresh", to_json=lambda: '{"refresh_token":"synthetic-refresh"}'
            )

    monkeypatch.setattr(InstalledAppFlow, "from_client_config", lambda *a, **k: Flow())
    auth.main()
    assert seen["timeout_seconds"] == 1800 and seen["open_browser"] is False
    assert seen["host"] == "localhost" and seen["bind_addr"] == "127.0.0.1"
    assert setup.is_file() and setup.stat().st_mode & 0o777 == 0o600


def test_timeout_has_actionable_error_and_does_not_write_token(setup, monkeypatch):
    class Flow:
        def run_local_server(self, **kwargs):
            raise WSGITimeoutError()

    monkeypatch.setattr(InstalledAppFlow, "from_client_config", lambda *a, **k: Flow())
    with pytest.raises(SystemExit, match="旧回调链接已失效"):
        auth.main()
    assert not setup.exists()
