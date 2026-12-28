"""Unsent connection retries are bounded and can never imply a second generation."""

import httpx
import pytest
from packages.core import chatgpt_llm
from packages.core.agent_metrics import DOCUMENT_ATTEMPTS, GUARD, RunLimitExceeded
from packages.core.agent_store import Stale
from test_gpt_chat_backend import _make_gpt_client, _completed_sse


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError],
)
async def test_only_connection_establishment_can_reuse_a_reservation(tmp_path, monkeypatch, error):
    monkeypatch.setattr(chatgpt_llm, "_CONNECT_BACKOFF", (0, 0))
    attempted = []

    def respond(request):
        attempted.append(True)
        if len(attempted) == 1:
            raise error("interrupted", request=request)
        return _completed_sse("recovered")

    client, _ = _make_gpt_client(tmp_path, respond)
    state = [0, 1]
    token = DOCUMENT_ATTEMPTS.set(state)
    try:
        if error in (httpx.ConnectError, httpx.ConnectTimeout):
            assert await client.complete([dict(role="user", content="hi")]) == "recovered"
            assert len(attempted) == 2
        else:
            with pytest.raises(RunLimitExceeded):
                await client.complete([dict(role="user", content="hi")])
            assert len(attempted) == 1
        assert state == [1, 1]
    finally:
        DOCUMENT_ATTEMPTS.reset(token)


async def test_revoke_during_handshake(tmp_path, monkeypatch):
    monkeypatch.setattr(chatgpt_llm, "_CONNECT_BACKOFF", (0,))
    attempted = []

    def respond(req):
        attempted.append(True)
        raise httpx.ConnectError("connection failed", request=req)

    client, _ = _make_gpt_client(tmp_path, respond)
    token = DOCUMENT_ATTEMPTS.set([0, 1])
    guard = GUARD.set(lambda: not attempted)
    try:
        with pytest.raises(Stale):
            await client.complete([dict(role="user", content="hi")])
        assert len(attempted) == 1
    finally:
        GUARD.reset(guard)
        DOCUMENT_ATTEMPTS.reset(token)
