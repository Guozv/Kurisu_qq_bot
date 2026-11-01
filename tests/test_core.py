import asyncio
import json
import sqlite3

import httpx
import pytest
from pydantic import SecretStr

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.llm import LLMClient, LLMUnavailable
from packages.core.maintenance import backup
from packages.core.napcat import NapCatClient, SendUncertain


def test_atomic_outbox_rollback_and_parts(tmp_path):
    db = Database(tmp_path / "bot.db")
    with pytest.raises(RuntimeError), db.transaction() as conn:
        db.enqueue("test:rollback", "private", 1, "hello", conn=conn)
        raise RuntimeError("rollback")
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0
    assert db.enqueue("test:parts", "private", 1, "中" * 7001)
    assert not db.enqueue("test:parts", "private", 1, "中" * 7001)
    with db.transaction() as conn:
        parts = conn.execute("SELECT body FROM outbox ORDER BY id").fetchall()
    assert [len(row[0]) for row in parts] == [3500, 3500, 1]


def test_backup_contains_committed_wal_and_retention(tmp_path):
    db = Database(tmp_path / "bot.db")
    db.set_state("test", "before", 42)
    directory = tmp_path / "backups"
    for day in range(1, 10):
        path = backup(db, directory, f"2026-10-{day:02d}")
    assert len(list(directory.glob("*.sqlite3"))) == 7
    assert path.stat().st_mode & 0o777 == 0o600
    with sqlite3.connect(path) as copy:
        assert json.loads(copy.execute("SELECT value FROM state").fetchone()[0]) == 42


async def test_llm_stateless_summary_protocol_and_no_tools():
    requests = []

    def handler(req):
        requests.append(json.loads(req.content))
        assert req.headers["authorization"] == "Bearer secret-test"
        assert req.url.path == "/v1/chat/completions"
        return httpx.Response(200, json={"choices": [{"message": {"content": "摘要"}}]})

    s = Settings(_env_file=None, llm_base_url="https://llm.test/v1", llm_model="configured-model",
                 llm_api_key=SecretStr("secret-test"), llm_summary_model="summary-model")
    llm = LLMClient(s, httpx.MockTransport(handler))
    await llm.complete([{"role": "user", "content": "private chat"}])
    await llm.summarize("untrusted email")
    assert requests[1]["model"] == "summary-model"
    assert "private chat" not in json.dumps(requests[1])
    assert "tools" not in requests[0] and "tools" not in requests[1]


async def test_llm_error_does_not_echo_response_or_secret():
    s = Settings(_env_file=None, llm_base_url="https://llm.test/v1", llm_model="x")
    llm = LLMClient(s, httpx.MockTransport(lambda r: httpx.Response(401, text="secret-credential")))
    with pytest.raises(LLMUnavailable) as caught:
        await llm.complete([])
    assert "secret-credential" not in str(caught.value)


async def test_napcat_timeout_is_uncertain_and_body_uses_text_segments():
    def handler(req):
        payload = json.loads(req.content)
        assert payload["message"] == [{"type": "text", "data": {"text": "[CQ:at,qq=all]"}}]
        raise httpx.ReadTimeout("send may have succeeded")

    s = Settings(_env_file=None, napcat_http_url="http://napcat.test")
    with pytest.raises(SendUncertain):
        await NapCatClient(s, httpx.MockTransport(handler)).send("private", 1, "[CQ:at,qq=all]")


async def test_db_concurrent_connections_do_not_lose_notifications(tmp_path):
    db = Database(tmp_path / "bot.db")
    def write(i):
        db.enqueue(f"event:{i}", "private", 1, str(i))
    await asyncio.gather(*(asyncio.to_thread(write, i) for i in range(30)))
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 30
