"""A long-lived worker must not reuse an earlier mailbox after re-authorization."""

import asyncio
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from packages.core import personal_delivery
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.mail_queue import account_for
from services.gmail_notifier.auth import credential_revision, save_credentials
from services.gmail_notifier.client import GmailClient, AuthorizationRequired
from services.gmail_notifier.service import GmailNotifier


@pytest.fixture
def fake(tmp_path, monkeypatch):
    path = tmp_path / "test.json"
    save_credentials(path, "alpha")

    def load(filename, scopes):
        return SimpleNamespace(token=Path(filename).read_text(), valid=True)

    monkeypatch.setattr("services.gmail_notifier.client.Credentials.from_authorized_user_file", load)
    requests = []

    async def api(request):
        key = request.headers["authorization"].split()[1]
        requests.append((key, request.url.path))
        if request.url.path.endswith("/profile"):
            return httpx.Response(200, json={"emailAddress": key + "@example.org", "historyId": "100"})
        return httpx.Response(200, json={"id": "test", "historyId": "100"})

    client = GmailClient(path, transport=httpx.MockTransport(api))
    return SimpleNamespace(path=path, client=client, requests=requests)


async def test_rebind_inflight_cross_task_and_removal(fake):
    api = fake.client
    assert (await api.profile())["emailAddress"] == "alpha@example.org"
    save_credentials(fake.path, "beta")
    assert (await asyncio.create_task(api.profile()))["emailAddress"] == "beta@example.org"
    # Other consumer has already re-bound, this task still belongs to the old batch.
    with pytest.raises(AuthorizationRequired):
        await api.message("old")
    assert len(fake.requests) == 2
    assert (await api.profile())["emailAddress"] == "beta@example.org"
    await api.message("new")
    fake.path.unlink()
    with pytest.raises(AuthorizationRequired):
        await api.message("gone")
    assert fake.requests[-1][0] == "beta" and fake.requests[-1][1].endswith("/new")


async def test_rebind_during_fetch_drops_result(fake):
    api = fake.client
    await api.profile()

    def handler(request):
        save_credentials(fake.path, "beta")
        return httpx.Response(200, json={"payload": "private body"})

    api._transport = httpx.MockTransport(handler)
    with pytest.raises(AuthorizationRequired):
        await api.message("mid")


async def test_refresh_does_not_overwrite_interactive_grant(fake):
    api = fake.client
    await api.profile()
    credentials = api._credentials
    credentials.valid = False
    credentials.refresh_token = "placeholder"
    credentials.refresh = lambda req: save_credentials(fake.path, "beta")
    credentials.to_json = lambda: "stale"
    with pytest.raises(AuthorizationRequired):
        await api.profile()
    assert fake.path.read_text() == "beta"
    assert (await api.profile())["emailAddress"] == "beta@example.org"


def test_final_refresh_guard(fake):
    old = credential_revision(fake.path)
    save_credentials(fake.path, "beta")
    with pytest.raises(ValueError):
        save_credentials(fake.path, "racing", expected=old)
    assert fake.path.read_text() == "beta"


async def test_ordinary_baselines_new_mailbox_and_revokes_old_route(fake, tmp_path):
    settings = Settings(_env_file=None, bot_qq=800, owner_qq=900, data_dir=tmp_path, gmail_enabled=True)
    db = Database(settings.database_path)
    personal_delivery.install(settings, db)
    notifier = GmailNotifier(settings, db, None, fake.client)
    assert await notifier.tick() == "baselined"
    with closing(db.connect()) as c:
        original = account_for(c, settings)
        assert original
    save_credentials(fake.path, "beta")
    assert await notifier.tick() == "baselined"
    with closing(db.connect()) as c:
        assert account_for(c, settings) and account_for(c, settings) != original
        assert not c.execute("select * from outbox").fetchall()
    fake.path.unlink()
    assert await notifier.tick() == "awaiting_configuration"
    with closing(db.connect()) as c:
        assert not account_for(c, settings)
    assert len(fake.requests) == 2
