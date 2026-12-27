"""Synthetic Gmail jobs: no OAuth token, group transport or external calls."""

import base64
from contextlib import closing
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from packages.core import mail_reader as reader, mail_queue, private_memory
from services.gmail_notifier.client import GmailClient
from services.gmail_notifier.reader import ReadWorker, LIMIT
from test_gmail import message
from test_personal_delivery import env as env, rows, web, drain, query

ROOT = "/api/workspace/agent/inbox"


def sample():
    m = message("mid", "摘要不得泄露完整正文", timestamp=int(time.time()))
    m["payload"] = {
        "mimeType": "multipart/mixed",
        "headers": m["payload"]["headers"],
        "parts": [
            m["payload"],
            {
                "partId": "2",
                "filename": "课程资料.txt",
                "mimeType": "text/plain",
                "body": {"attachmentId": "aa", "size": 4},
            },
        ],
    }
    return m


@pytest.fixture
def worker(env):
    env.db.set_state("features", "gmail", False)
    env.authorized = True
    api = env.api
    values = {
        "mid": sample(),
        "spam": message("spam", labels=["SPAM"]),
        "draft": message("draft", labels=["DRAFT"]),
    }
    api.message_data = values
    api.search = AsyncMock(return_value=[{"id": k} for k in values])
    api.metadata = AsyncMock(side_effect=values.__getitem__)
    api.thread = AsyncMock(return_value=list(values.values()))
    api.attachment = AsyncMock(return_value={"data": base64.urlsafe_b64encode(b"test").decode()})
    return ReadWorker(env.s.model_copy(update={"bot_qq": 0}), env.db, api)


async def test_read_search_private_results_only_and_no_resending(env, worker):
    msg = reader.command(env.s, env.db, "帮我搜索邮件 from:office@example.org", "qq:99")
    assert reader.command(env.s, env.db, "帮我搜索邮件 from:office@example.org", "qq:99") == msg
    assert len(query(env, "select id from mail_reads")) == 1
    assert await worker.tick()
    env.api.search.assert_awaited_once_with("from:office@example.org")
    assert not env.api.message_calls
    mid = re.search("#([a-f0-9]+)", msg)[1]
    assert not env.db.get_state("features", "gmail")
    await drain(env.dispatcher)
    assert env.qq.send.await_args.args[:2] == ("private", 900)
    notice = env.qq.send.await_args.args[2]
    assert "1." in notice and "2." not in notice
    assert mid in notice and "完整正文" not in notice
    assert "结果将私聊" in reader.command(env.s, env.db, f"查看邮件 #{mid} 1", "qq:100")
    assert await worker.tick()
    assert env.api.message_calls == ["mid"]
    await drain(env.dispatcher)
    assert "完整正文" in env.qq.send.await_args.args[2]
    env.api.attachment.assert_not_called()
    assert not query(env, "select * from gmail_seen")
    assert not query(env, "select * from personal_mail")
    assert not query(env, "select * from personal_mail_drafts")
    assert not await worker.tick()


async def test_web_manual_search_thread_selected_attachment_and_cancel(env, worker, monkeypatch):
    library = Mock()
    library.add.return_value = {"id": "x", "name": "课程资料.txt", "version": 1}
    monkeypatch.setattr(private_memory, "PrivateMemory", lambda *_: SimpleNamespace(library=library))
    with web(env) as c:
        env.authorized = False
        assert c.get(ROOT).status_code == 401
        assert c.post(ROOT, json={}).status_code == 401
        env.authorized = True
        assert (
            c.post(ROOT, json={"query": "a", "kind": "search", "nonce": "bound-1", "owner": 900}).status_code
            == 422
        )
        assert (
            c.post(ROOT, json={"kind": "open", "parent": "mid", "index": 0, "nonce": "bound-1"}).status_code
            == 409
        )
        assert (
            c.post(
                ROOT, json={"kind": "search", "query": "https://example.org", "nonce": "bound-2"}
            ).status_code
            == 409
        )
        item = c.post(ROOT, json={"kind": "search", "query": "日期", "nonce": "bound-3"}).json()["id"]
        assert await worker.tick()
        result = c.get(ROOT + "/" + item).json()
        assert result["status"] == "ready" and len(result["items"]) == 1
        assert all(k not in result["items"][0] for k in ("mid", "thread", "id"))
        thread = c.post(ROOT, json={"kind": "thread", "parent": item, "index": 0, "nonce": "bound-4"}).json()[
            "id"
        ]
        assert await worker.tick()
        assert len(c.get(ROOT + "/" + thread).json()["items"]) == 1
        letter = c.post(ROOT, json={"kind": "open", "parent": thread, "index": 0, "nonce": "bound-5"}).json()[
            "id"
        ]
        assert await worker.tick()
        original = c.get(ROOT + "/" + letter).json()
        assert original["files"] == [{"name": "课程资料.txt", "size": 4}]
        assert original["text"] == "摘要不得泄露完整正文"
        assert not library.add.called and not env.api.attachment.called
        job = c.post(
            ROOT, json={"kind": "attachment", "parent": letter, "index": 0, "nonce": "bound-6"}
        ).json()["id"]
        assert await worker.tick()
        assert c.get(ROOT + "/" + job).json()["document"] == "x"
        env.api.attachment.assert_awaited_once()
        assert library.add.call_args.args == ("课程资料.txt", b"test")
        assert library.add.call_args.kwargs["permanent"] is False
        assert not rows(env)
        assert c.post("/api/workspace/agent/digest/settings", json={"mail_read": False}).status_code == 200
        assert c.get(ROOT + "/" + letter).status_code == 404 and not query(env, "select * from mail_reads")
        assert c.post(ROOT, json={"kind": "search", "query": "a", "nonce": "bound-7"}).status_code == 409


@pytest.mark.parametrize("action", ["switch", "account", "disable"])
async def test_stale_result_and_owner_during_read(env, worker, action):
    async def during(_):
        if action == "switch":
            env.api.profile = AsyncMock(return_value={"emailAddress": "other@example.org"})
        elif action == "disable":
            env.db.set_state("features", "personal_agent", False)
        else:
            mail_queue.bind_account(env.db, env.s, "new")
        return []

    env.api.search = AsyncMock(side_effect=during)
    key = reader.new(env.s, env.db, "search", "client:1", query="校务", notify=True)
    assert await worker.tick()
    assert not rows(env) and not env.api.metadata.called
    with closing(env.db.connect()) as c:
        assert not reader.read(c, env.s, key)


async def test_mail_ttl_and_scope(env, worker):
    key = reader.new(env.s, env.db, "search", "client:2", query="校务", notify=True)
    assert await worker.tick()
    with closing(env.db.connect()) as c:
        assert not reader.read(c, env.s.model_copy(update={"owner_qq": 777}), key)
        assert not reader.read(c, env.s.model_copy(update={"bot_qq": 777}), key)
        assert not reader.read(c, env.s, key, time.time() + 3601)
    with env.db.transaction() as c:
        c.execute("update mail_reads set expires=1")
    assert not await worker.tick()
    await drain(env.dispatcher)
    assert not env.qq.send.called
    assert not query(env, "select * from mail_reads")


async def test_invalid_and_oversize_attachments(env, worker):
    rec = env.api.message_data["mid"]["payload"]["parts"][1]
    rec["body"]["size"] = LIMIT + 1
    key = reader.new(env.s, env.db, "search", "client:1", query="资料")
    await worker.tick()
    opened = reader.new(env.s, env.db, "open", "client:2", parent=key, index=0)
    await worker.tick()
    job = reader.new(env.s, env.db, "attachment", "client:3", parent=opened, index=0)
    await worker.tick()
    assert not env.api.attachment.called
    assert query(env, "select status from mail_reads where id=?", job)[0]["status"] == "failed"


async def test_gmail_api_only_issues_get(tmp_path):
    requests = []

    def on(req):
        requests.append(req)
        return httpx.Response(200, json={"messages": []})

    api = GmailClient(tmp_path / "missing", transport=httpx.MockTransport(on))
    api._token = AsyncMock(return_value="synthetic")
    await api.search("example")
    await api.metadata("a")
    await api.thread("t")
    assert all(r.method == "GET" for r in requests)
    assert [r.url.path.rsplit("/", 1)[-1] for r in requests] == ["messages", "a", "t"]
    assert requests[0].url.params.get("includeSpamTrash") == "false"
    assert requests[1].url.params.get("format") == "metadata"


def test_mail_instructions_do_not_run_on_discussion_or_offline(env):
    assert reader.command(env.s, env.db, "搜索邮件是什么意思", "qq:10") is None
    assert "跳过" in reader.command(env.s, env.db, "搜索邮件 通知，但是不要联网", "qq:91")
    assert not query(env, "SELECT id FROM mail_reads")
