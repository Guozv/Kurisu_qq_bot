"""The admin SSH flow stages grants using a mock issuer in a disposable directory."""

from pathlib import Path
from types import SimpleNamespace
import json
import signal

import httpx
import pytest

from packages.core import ai_egress, chatgpt_login, config
from packages.core.chatgpt_login import API, PLAN, SCOPES, ChatGPTLogin, LoginError
from scripts import account_link
from test_chatgpt_login import Issuer, signing_key as signing_key


@pytest.fixture
def attempt(tmp_path, monkeypatch, signing_key):
    issuer = Issuer(signing_key)
    live = tmp_path / "active"
    original = ChatGPTLogin(live, transport=httpx.MockTransport(issuer))
    snapshots = []
    candidate_dirs = []
    e = SimpleNamespace(live=original, issuer=issuer, fail="", previous=None, snapshots=snapshots)

    def provider(request):
        if str(request.url) == API + "/models":
            if e.fail == "catalog":
                return httpx.Response(503)
            if e.fail == "changed":
                original.select("a")
            if e.fail == "removed":
                return httpx.Response(200, json={"models": [{"visibility": "list", "slug": "new-default"}]})
        return issuer(request)

    class StagedLogin(ChatGPTLogin):
        def __init__(self, path):
            super().__init__(path, transport=httpx.MockTransport(provider))
            if self.root != live:
                assert self.root.parent == Path("/tmp")
                candidate_dirs.append(self.root)

        def begin(self, port):
            assert self.root != live
            snapshots.append(self._read())
            response = super().begin(port)
            e.authorization = response[0]
            issuer.nonce = response[0].nonce
            return response

    def readline(size):
        assert size > 0
        if e.previous is not None:
            assert original.file.read_bytes() == e.previous
        if e.fail == "eof":
            return ""
        if e.fail == "term":
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        if e.fail == "interrupt":
            raise KeyboardInterrupt
        return json.dumps({"code": "mock-code", "state": e.authorization.state, "client_id": "app-one"})

    monkeypatch.setattr(ai_egress, "_db", None)
    monkeypatch.setattr(ai_egress, "_required", False)
    monkeypatch.setattr(config, "Settings", lambda: SimpleNamespace(database_path=tmp_path / "bot.db"))
    monkeypatch.setattr(chatgpt_login, "DEFAULT_DIR", live)
    monkeypatch.setattr(chatgpt_login, "ChatGPTLogin", StagedLogin)
    monkeypatch.setattr(account_link.sys, "stdin", SimpleNamespace(readline=readline))
    old_term = signal.getsignal(signal.SIGTERM)
    yield e
    assert signal.getsignal(signal.SIGTERM) == old_term
    assert candidate_dirs and all(not p.exists() for p in candidate_dirs)


def existing(e):
    auth, _ = e.live.begin(16456)
    e.issuer.nonce = auth.nonce
    e.live.finish(auth, dict(state=auth.state, client_id="app-one", code="old-mock"))
    e.live.select("b")
    e.previous = e.live.file.read_bytes()


@pytest.mark.parametrize("mode", ["fresh", "reauthorize", "removed"])
def test_commit_verified_candidate_only(attempt, mode, capsys):
    e = attempt
    if mode != "fresh":
        existing(e)
    e.fail = mode
    account_link.inside("login")
    assert e.live.access().model == {"fresh": "a", "reauthorize": "b", "removed": "new-default"}[mode]
    assert set(e.snapshots[0]) <= {"host", "revision", "client_id", "subject"}
    if e.previous:
        previous = json.loads(e.previous)
        assert e.live.access().revision != previous["revision"]
        assert e.live._read()["host"] == previous["host"]
    assert capsys.readouterr().out.splitlines()[-1] == "success"


@pytest.mark.parametrize("mode", ["scope", "catalog", "subject", "eof", "term", "interrupt"])
def test_failed_candidate_does_not_change_active_session(attempt, mode):
    e = attempt
    existing(e)
    e.fail = mode
    expected = LoginError
    if mode == "scope":
        e.issuer.scopes = SCOPES.replace(PLAN, "")
    if mode == "subject":
        e.issuer.claims = {"sub": "other"}
    if mode == "term":
        expected = SystemExit
    if mode == "eof":
        expected = ValueError
    if mode == "interrupt":
        expected = KeyboardInterrupt
    with pytest.raises(expected):
        account_link.inside("login")
    assert e.live.file.read_bytes() == e.previous
    assert e.live.access().model == "b"


def test_concurrent_configuration_wins(attempt):
    e = attempt
    existing(e)
    e.fail = "changed"
    with pytest.raises(account_link.Invalid):
        account_link.inside("login")
    assert e.live.access().model == "a"


def test_consent_recovery_uses_old_client_but_no_token(attempt, capsys):
    e = attempt
    existing(e)
    with e.live._guard():
        e.live._save(dict(e.live._read(), scopes=[]))
    e.previous = e.live.file.read_bytes()
    account_link.inside("login")
    output = capsys.readouterr().out
    assert "prompt=consent" in output
    assert not set(e.snapshots[0]).intersection({"id_token", "access_token", "refresh_token"})
    assert e.live.status()["plan"] is True
