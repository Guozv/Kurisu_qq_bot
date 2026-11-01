from types import SimpleNamespace

import pytest

from packages.core.db import Database
from packages.core.webchat import WebChatClient
from services.chatgpt_web.browser import BrowserBridge


@pytest.mark.parametrize("blocked,expected", [(True, "verification_required"), (False, "login_required")])
async def test_google_login_gate_never_submits_messages(tmp_path, monkeypatch, blocked, expected):
    settings = SimpleNamespace(owner_qq=42, chatgpt_web_base_url="https://chatgpt.com",
                               chatgpt_web_profile_dir=tmp_path / "profile", chatgpt_web_timeout_seconds=10)
    bridge = BrowserBridge(settings, Database(tmp_path / "db"))

    class Page:
        url = "https://accounts.google.com/signin"
        def is_closed(self):
            return False
        async def title(self):
            return "Sign in - Google Accounts"
        def get_by_text(self, *args, **kwargs):
            return self
        @property
        def first(self):
            return self
        async def is_visible(self):
            return blocked

    async def no_challenge(selectors):
        return None

    bridge.started = True
    bridge.page = Page()
    monkeypatch.setattr(bridge, "_visible", no_challenge)
    result = await bridge.send("private prompt must stay unsent", "google-gate")
    assert result["status"] == expected
    assert bridge._receipt("google-gate") is None
    if blocked:
        assert result["error_code"] == "external_auth_blocked"
        assert "Google" in WebChatClient.render(result)
