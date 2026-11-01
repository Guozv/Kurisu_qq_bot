import base64
import stat
from types import SimpleNamespace

import httpx
import pytest

from packages.core.db import Database
from services.gmail_notifier.auth import SCOPES, save_credentials
from services.gmail_notifier.client import AuthorizationRequired, GmailClient, HistoryExpired
from services.gmail_notifier.service import GmailNotifier, clean_body


def message(mid, text="Hello", timestamp=1001, labels=None):
    return {
        "id": mid, "threadId": mid, "internalDate": str(timestamp * 1000),
        "labelIds": labels if labels is not None else ["INBOX"],
        "payload": {
            "mimeType": "text/plain",
            "headers": [{"name": "From", "value": "Alice <alice@example.com>"},
                        {"name": "Subject", "value": "Test subject"}],
            "body": {"data": base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")},
        },
    }


class FakeAPI:
    def __init__(self):
        self.profile_history = "10"
        self.message_data = {}
        self.ids = []
        self.next_history = "20"
        self.expired = False
        self.matches = set()
        self.message_calls = []
        self.match_calls = []
        self.history_calls = []
        self.authorized = True

    def configured(self):
        return True

    async def profile(self):
        if not self.authorized:
            raise AuthorizationRequired()
        return {"emailAddress": "owner@example.com", "historyId": self.profile_history}

    async def history(self, start):
        self.history_calls.append(start)
        if self.expired:
            raise HistoryExpired()
        return self.ids, self.next_history

    async def matching_ids(self, query, since):
        self.match_calls.append((query, since))
        return self.matches

    async def message(self, mid):
        self.message_calls.append(mid)
        return self.message_data.get(mid, {})


class FakeLLM:
    def __init__(self):
        self.inputs = []
        self.fail = False

    async def summarize(self, text):
        self.inputs.append(text)
        if self.fail:
            raise RuntimeError("unavailable")
        return "这是一份中文摘要。"


@pytest.fixture
def fixture(tmp_path):
    settings = SimpleNamespace(owner_qq=123456, gmail_enabled=True, gmail_query="in:inbox -category:promotions -category:social", gmail_summary_threshold=1200, gmail_token_file=tmp_path / "token.json")
    db = Database(tmp_path / "test.sqlite3")
    api, llm = FakeAPI(), FakeLLM()
    now = [1000.0]
    service = GmailNotifier(settings, db, llm, api, clock=lambda: now[0])
    return settings, db, api, llm, service, now


def outbox(db):
    with db.transaction() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM outbox ORDER BY id")]


async def test_initial_baseline_never_fetches_old_mail_and_keeps_race_boundary(fixture):
    _, db, api, _, service, now = fixture
    api.matches = {"old"}
    api.message_data["old"] = message("old", timestamp=999)
    assert await service.tick() == "baselined"
    assert not api.message_calls and not api.match_calls
    assert not outbox(db)
    # A new arrival after profile's cursor is consumed on the next pass.
    now[0] = 1010
    api.ids = ["new"]
    api.matches.add("new")
    api.message_data["new"] = message("new")
    assert await service.tick() == "ok"
    assert api.history_calls == ["10"]
    assert len(outbox(db)) == 1


async def test_filtered_mail_only_goes_to_owner_and_restarts_do_not_duplicate(fixture):
    settings, db, api, llm, service, now = fixture
    await service.tick()
    now[0] = 1010
    api.ids = ["good", "promo", "social", "good"]
    api.message_data = {mid: message(mid) for mid in api.ids}
    api.matches = {"good"}
    await service.tick()
    notifications = outbox(db)
    assert len(notifications) == 1
    assert notifications[0]["target_kind"] == "private"
    assert notifications[0]["target_id"] == settings.owner_qq
    assert "#all/good" in notifications[0]["body"]
    # Restart from durable checkpoint even if Gmail returns overlapping IDs.
    restarted = GmailNotifier(settings, db, llm, api, clock=lambda: 1020)
    await restarted.tick()
    assert api.history_calls[-1] == "20"
    assert len(outbox(db)) == 1


async def test_history_expiry_recovery_uses_prior_sync_and_replays_new_boundary(fixture):
    settings, db, api, llm, service, now = fixture
    await service.tick()
    now[0] = 1300
    api.expired = True
    api.profile_history = "30"
    api.matches = {"after", "before"}
    api.message_data = {"after": message("after", timestamp=1100), "before": message("before", timestamp=999)}
    await service.tick()
    assert api.match_calls[-1][1] == 1000
    assert len(outbox(db)) == 1
    assert "#all/after" in outbox(db)[0]["body"]
    api.expired = False
    api.ids = ["after", "during"]
    api.matches.add("during")
    api.message_data["during"] = message("during", timestamp=1301)
    restarted = GmailNotifier(settings, db, llm, api, clock=lambda: 1310)
    await restarted.tick()
    assert api.history_calls[-1] == "30"
    assert len(outbox(db)) == 2


async def test_checkpoint_and_notifications_rollback_together(fixture, monkeypatch):
    _, db, api, _, service, now = fixture
    await service.tick()
    api.ids, api.matches = ["a", "b"], {"a", "b"}
    api.message_data = {mid: message(mid) for mid in api.ids}
    enqueue = db.enqueue
    calls = []

    def fail_second(*args, **kwargs):
        calls.append(args[0])
        if len(calls) == 2:
            raise RuntimeError("simulated disk interruption")
        return enqueue(*args, **kwargs)

    monkeypatch.setattr(db, "enqueue", fail_second)
    with pytest.raises(RuntimeError):
        await service.tick()
    assert not outbox(db)
    assert service._state(service.account)["history_id"] == "10"
    monkeypatch.setattr(db, "enqueue", enqueue)
    await service.tick()
    assert len(outbox(db)) == 2


async def test_long_message_summary_is_stateless_and_failure_falls_back(fixture):
    _, _, _, llm, service, _ = fixture
    long = message("long", "中文正文" * 400)
    text = await service.render(long)
    assert "中文摘要（AI 生成）" in text
    assert "这是一份中文摘要" in text
    assert llm.inputs == ["中文正文" * 400]
    llm.fail = True
    text = await service.render(long)
    assert "摘要暂不可用" in text
    assert len(text) < 1200


async def test_spam_is_excluded_even_when_remote_query_returns_it(fixture):
    _, db, api, _, service, _ = fixture
    await service.tick()
    api.ids, api.matches = ["spam"], {"spam"}
    api.message_data["spam"] = message("spam", labels=["SPAM"])
    await service.tick()
    assert not outbox(db)


async def test_disabled_missing_config_and_auth_revocation(fixture):
    settings, db, api, _, service, _ = fixture
    db.set_state("features", "gmail", False)
    assert await service.tick() == "disabled"
    db.set_state("features", "gmail", True)
    settings.owner_qq = 0
    assert await service.tick() == "awaiting_configuration"
    settings.owner_qq = 123456
    api.authorized = False
    assert await service.tick() == "authorization_required"
    assert await service.tick() == "authorization_required"
    assert len(outbox(db)) == 1
    assert "授权已失效" in outbox(db)[0]["body"]


def test_clean_html_alternatives_and_attachments():
    payload = {"mimeType": "multipart/mixed", "parts": [
        {"mimeType": "multipart/alternative", "parts": [
            {"mimeType": "text/plain", "body": {"data": "cGxhaW4"}},
            {"mimeType": "text/html", "body": {"data": "PGI-aHRtbDwvYj4"}},
        ]},
        {"filename": "secret.txt", "mimeType": "text/plain", "body": {"data": "c2VjcmV0"}},
    ]}
    assert clean_body(payload) == "plain"
    html = "<html><head>hide</head><script>bad()</script><style>bad</style><p>Hello</p><p>世界</p></html>"
    assert clean_body({"mimeType": "text/html", "body": {"data": base64.urlsafe_b64encode(html.encode()).decode()}}) == "Hello\n世界"


def test_credentials_are_written_atomically_and_readonly_scope(tmp_path):
    path = tmp_path / "secrets/token.json"
    save_credentials(path, '{"token": "not-a-real-token"}')
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    save_credentials(path, '{"token": "replacement"}')
    assert path.read_text() == '{"token": "replacement"}'
    assert SCOPES == ["https://www.googleapis.com/auth/gmail.readonly"]


async def test_client_pages_history_and_filter_requests(tmp_path, monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        assert request.method == "GET"
        if request.url.path.endswith("/history"):
            assert request.url.params["historyTypes"] == "messageAdded"
            if "pageToken" not in request.url.params:
                return httpx.Response(200, json={"history": [{"messagesAdded": [{"message": {"id": "a"}}]}], "nextPageToken": "next", "historyId": "20"})
            return httpx.Response(200, json={"history": [{"messagesAdded": [{"message": {"id": "a"}}, {"message": {"id": "b"}}]}], "historyId": "30"})
        assert request.url.params["q"] == "(label:important) after:1000"
        return httpx.Response(200, json={"messages": [{"id": "b"}]})

    client = GmailClient(tmp_path / "token", transport=httpx.MockTransport(handler))

    async def token():
        return "fake"

    monkeypatch.setattr(client, "_token", token)
    assert await client.history("10") == (["a", "b"], "30")
    assert await client.matching_ids("label:important", 1000.9) == {"b"}
    assert len(seen) == 3


async def test_client_history_404_has_typed_recovery_error(tmp_path, monkeypatch):
    client = GmailClient(tmp_path / "token", transport=httpx.MockTransport(lambda request: httpx.Response(404)))

    async def token():
        return "fake"

    monkeypatch.setattr(client, "_token", token)
    with pytest.raises(HistoryExpired):
        await client.history("expired")
