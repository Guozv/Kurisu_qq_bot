"""Offline checks for the owner-only GPT reliability policy."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, closing
import ssl
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from packages.core import agent_metrics, chatgpt_llm, gpt_recovery, proactive
from packages.core.agent_metrics import Metrics, measure
from packages.core.db import Database
from packages.core.gpt_recovery import GPTFailure, scope
from packages.core.llm_errors import LLMUnavailable
from test_gpt_chat_backend import _completed_sse, _make_gpt_client

PROMPT = [{"role": "user", "content": "owner-doc-not-in-metrics"}]


@pytest.fixture
def metrics(tmp_path):
    return Metrics(SimpleNamespace(bot_qq=800, owner_qq=900), Database(tmp_path / "metrics.sqlite3"))


@pytest.fixture
def delays(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(chatgpt_llm.asyncio, "sleep", sleep)
    return sleep


def events(metrics, now=None):
    with metrics.db.transaction() as c:
        return list(proactive._service_events(c, 800, 900, now or time.time(), True))


def rows(metrics):
    with closing(metrics.db.connect()) as c:
        return [dict(row) for row in c.execute("SELECT * FROM agent_samples")]


async def test_unsent_connect_failures_share_one_reservation(tmp_path, delays, metrics):
    def flaky(req):
        if delays.await_count < 2:
            raise httpx.ConnectError("broken", request=req)
        return _completed_sse("OK")

    client, _ = _make_gpt_client(tmp_path, flaky)
    attempts = [0, 1]
    token = agent_metrics.DOCUMENT_ATTEMPTS.set(attempts)
    try:
        with metrics.track("direct"), scope("qq:private") as trace:
            assert await client.complete(PROMPT) == "OK"
            assert trace.failure is None
    finally:
        agent_metrics.DOCUMENT_ATTEMPTS.reset(token)
    assert attempts == [1, 1]
    assert delays.await_count == 2
    assert 0.8 < delays.await_args_list[0].args[0] < 1.2
    assert 2.4 < delays.await_args_list[1].args[0] < 3.6
    assert events(metrics) == []
    data = rows(metrics)
    assert "owner-doc" not in str(data) and "qq:private" not in str(data)
    assert [s["outcome"] for s in data if s["stage"] == "gpt"] == ["failed", "failed", "ok"]
    info = metrics.summary()["gpt_health"]
    assert (info["requests"], info["connect_retries"], info["success_rate"]) == (1, 2, 100)


async def test_resumption_and_failure_once_per_stable_job(tmp_path, delays, metrics):
    failed, _ = _make_gpt_client(tmp_path, lambda _: (_ for _ in ()).throw(httpx.ConnectError("drop")))
    ok, _ = _make_gpt_client(tmp_path, lambda _: _completed_sse("OK"))
    for idx in range(3):
        with metrics.track("direct" if idx == 0 else "agent"), scope("durable:one") as trace:
            with pytest.raises(GPTFailure) as err:
                await failed.complete(PROMPT)
            assert err.value.kind == "connect" and err.value.retryable and not err.value.uncertain
            assert trace.failure is err.value
            trace.defer()
    assert metrics.summary()["gpt_health"]["requests"] == 0
    with metrics.track("agent"), scope("durable:one"):
        await ok.complete(PROMPT)
    assert metrics.summary()["gpt_health"]["requests"] == 1
    assert events(metrics) == []
    with metrics.track("direct"), scope("two"):
        await ok.complete(PROMPT)
        with pytest.raises(GPTFailure):
            await failed.complete(PROMPT)
        measure("send", 1, outcome="ok")
    assert metrics.summary()["gpt_health"]["failures"] == 1
    assert metrics.summary()["gpt_health"]["latest_error"] == "connect"
    assert events(metrics) == []


@pytest.mark.parametrize(
    "failure", [httpx.ReadError, httpx.WriteError, httpx.ReadTimeout, httpx.RemoteProtocolError]
)
async def test_uncertain_submission_never_replayed(tmp_path, failure, delays):
    requests = []

    def disconnected(request):
        requests.append(request)
        raise failure("https://invalid/private", request=request)

    client, _ = _make_gpt_client(tmp_path, disconnected)
    with scope("key"), pytest.raises(GPTFailure) as err:
        await client.complete_message(PROMPT)
    assert len(requests) == 1
    assert not err.value.retryable and err.value.uncertain
    assert "private" not in str(err.value)
    delays.assert_not_awaited()


async def test_failed_after_headers_never_replayed(tmp_path, delays):
    async def sent(request):
        trace = request.extensions["trace"]
        await trace("http11.send_request_headers.started", {})
        raise httpx.ConnectError("unexpected late handshake error")

    client, _ = _make_gpt_client(tmp_path, sent)
    with scope("one"), pytest.raises(GPTFailure) as err:
        await client.complete_message(PROMPT)
    assert err.value.uncertain
    delays.assert_not_awaited()


async def test_no_retry_after_partial_stream_or_incomplete_reply(tmp_path, delays):
    class Partial(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"response.created","response":{"id":"stream"}}\n\n'
            raise httpx.ConnectError("unexpected close")

    for result in (httpx.Response(200, stream=Partial()), httpx.Response(200, text="data: {}\n\n")):
        client, _ = _make_gpt_client(tmp_path, lambda _, response=result: response)
        with scope("one"), pytest.raises(GPTFailure) as err:
            await client.complete_message(PROMPT)
        assert err.value.uncertain
    delays.assert_not_awaited()


async def test_bad_certificate_stops_without_backup(tmp_path, delays):
    def cert(request):
        raise httpx.ConnectError("invalid") from ssl.SSLCertVerificationError("bad")

    client, _ = _make_gpt_client(tmp_path, cert)
    with scope("key", proxy_url="https://trusted.invalid"), pytest.raises(GPTFailure) as err:
        await client.complete_message(PROMPT)
    assert err.value.kind == "certificate" and not err.value.retryable
    delays.assert_not_awaited()


@pytest.mark.parametrize(
    ("status", "kind"), [(401, "auth"), (402, "quota"), (403, "auth"), (429, "rate_limit"), (500, "provider")]
)
async def test_response_status_policy(tmp_path, delays, status, kind):
    client, _ = _make_gpt_client(tmp_path, lambda _: httpx.Response(status, headers={"Retry-After": "35"}))
    with scope("key"), pytest.raises(GPTFailure) as err:
        await client.complete_message(PROMPT)
    assert err.value.kind == kind
    assert err.value.retryable == (status == 429)
    assert err.value.retry_after == (35 if status == 429 else None)
    delays.assert_not_awaited()


async def test_failed_pool_does_not_interrupt_active_stream(tmp_path, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    pools = []

    class Pool:
        def __init__(self, **kwargs):
            self.closed = self.is_closed = False
            self.proxy = kwargs.get("proxy")
            pools.append(self)

        @asynccontextmanager
        async def stream(self, method, url, **kw):
            trace = kw["extensions"]["trace"]
            msg = kw["json"]["input"][0]["content"][0]["text"]
            if msg == "one":
                started.set()
                await release.wait()
                assert self is pools[0] and not self.is_closed
            elif msg == "broken":
                raise httpx.ReadError("drop")
            await trace("http11.send_request_headers.started", {})
            yield _completed_sse(msg)

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr(chatgpt_llm.httpx, "AsyncClient", Pool)
    monkeypatch.setattr(chatgpt_llm.httpx, "AsyncHTTPTransport", lambda **kwargs: object())
    client, _ = _make_gpt_client(tmp_path, lambda _: None)
    client.transport = None

    async def run(text):
        with scope(text):
            return await client.complete([dict(role="user", content=text)])

    first = asyncio.create_task(run("one"))
    await asyncio.wait_for(started.wait(), 2)
    with pytest.raises(GPTFailure):
        await run("broken")
    assert not pools[0].is_closed
    assert await run("fresh") == "fresh"
    release.set()
    assert await first == "one"
    assert pools[0].is_closed and not pools[1].is_closed
    assert not client._leases
    await client.close()
    assert pools[1].is_closed


async def test_backup_only_on_last_prewrite_attempt_and_timer(tmp_path, monkeypatch, delays):
    pools = []

    class Pool:
        def __init__(self, **kwargs):
            assert not kwargs["trust_env"] and not kwargs["follow_redirects"]
            self.is_closed = False
            self.proxy = kwargs.get("proxy")
            pools.append(self)

        @asynccontextmanager
        async def stream(self, method, url, **kw):
            trace = kw["extensions"]["trace"]
            if self.proxy is None:
                raise httpx.ConnectError("tls")
            assert url == chatgpt_llm.API + "/responses"
            await trace("http11.send_request_headers.started", {})
            assert trace.__self__.timer.when() is None
            yield _completed_sse("ok")

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr(chatgpt_llm.httpx, "AsyncClient", Pool)
    monkeypatch.setattr(chatgpt_llm.httpx, "AsyncHTTPTransport", lambda **kwargs: object())
    client, _ = _make_gpt_client(tmp_path, lambda _: None)
    client.transport = None
    with scope("one", proxy_url="http://gateway.invalid:8090"):
        assert await client.complete(PROMPT) == "ok"
    assert len(pools) == 3
    assert all(p.is_closed for p in pools)
    assert [bool(p.proxy) for p in pools] == [False, False, True]
    monkeypatch.setattr(gpt_recovery, "CONNECT_WINDOW", 0.05)
    with scope("two"), pytest.raises(GPTFailure) as err:
        await client.complete(PROMPT)
    assert err.value.retryable and len(pools) == 4


def test_independent_alerts_and_recovery(metrics):
    def terminal(key, outcome="failed"):
        with metrics.track("direct"), scope(key):
            for _ in range(6):
                measure("gpt", 30, outcome=outcome)
            measure("send", 10, outcome="ok")

    for _ in range(4):
        terminal("one")
    assert events(metrics) == []
    with metrics.track("auto"):
        measure("gpt", 2, outcome="failed")
    terminal("two")
    assert events(metrics) == []
    terminal("three")
    current = events(metrics)
    assert len(current) == 1 and "主人私聊" in current[0][-1] and current[0][1] == 1
    with metrics.track("auto"):
        measure("gpt", 2, outcome="ok")
    assert events(metrics) == current
    terminal("four", "ok")
    assert events(metrics)[0][1] == 2
    assert metrics.summary()["gpt_health"]["by_source"] == [
        {"source": "private", "requests": 4, "failures": 3, "successes": 1},
        {"source": "auto", "requests": 2, "failures": 1, "successes": 1},
    ]


def test_old_attempts_and_old_outage_do_not_raise_new_alert(metrics):
    now = time.time()
    metrics.db.set_state("personal_outage", "800:900:gpt", {"at": now, "down": True})
    with metrics.db.transaction() as c:
        for i in range(3):
            c.execute(
                "insert into agent_samples(bot,owner,turn,source,stage,outcome,at) values (800,900,?,'direct','gpt','failed',?)",
                (str(i), now - i),
            )
    assert not events(metrics)
    for _ in range(3):
        with metrics.track("direct"):
            measure("gpt", 1, outcome="failed")
    assert not events(metrics, time.time() + 1801)


async def test_budget_and_cancellation_dont_trigger_service_alarms(tmp_path, metrics):
    client, _ = _make_gpt_client(tmp_path, lambda _: _completed_sse("ok"))
    token = agent_metrics.DOCUMENT_ATTEMPTS.set([1, 1])
    try:
        with metrics.track("direct"), scope("cancelled"), pytest.raises(agent_metrics.RunLimitExceeded):
            await client.complete(PROMPT)
    finally:
        agent_metrics.DOCUMENT_ATTEMPTS.reset(token)
    assert metrics.summary()["gpt_health"]["requests"] == 0
    with pytest.raises(asyncio.CancelledError), metrics.track("direct"), scope("stopped"):
        measure("gpt", 12, outcome="failed")
        raise asyncio.CancelledError
    assert metrics.summary()["gpt_health"]["requests"] == 0


async def test_disabled_scope_preserves_legacy_network_policy(tmp_path, delays):
    def down(request):
        raise httpx.WriteError("dropped")

    client, _ = _make_gpt_client(tmp_path, down)
    with scope("key", enabled=False), pytest.raises(LLMUnavailable, match="WriteError"):
        await client.complete(PROMPT)
    assert delays.await_count == 3


async def test_429_exhausted_quota_does_not_trigger_auto_retry(tmp_path, delays):
    error = {"error": {"code": "insufficient_quota"}}
    client, _ = _make_gpt_client(tmp_path, lambda _: httpx.Response(429, json=error))
    with scope("key"), pytest.raises(GPTFailure) as err:
        await client.complete(PROMPT)
    assert err.value.kind == "quota" and not err.value.retryable
    delays.assert_not_awaited()


async def test_handshake_diagnostic_and_tunnel_connect_not_user_payload(tmp_path, metrics):
    async def transport(request):
        trace = request.extensions["trace"]
        for phase in ("connection.connect_tcp", "connection.start_tls"):
            await trace(phase + ".started", {})
            await trace(phase + ".complete", {})
        await trace("http11.send_request_headers.started", {"request": SimpleNamespace(method=b"CONNECT")})
        assert not trace.__self__.written
        await trace("http11.send_request_headers.started", {"request": SimpleNamespace(method=b"POST")})
        assert trace.__self__.written
        return _completed_sse("ok")

    client, _ = _make_gpt_client(tmp_path, transport)
    with metrics.track("direct"), scope("key"):
        assert await client.complete(PROMPT) == "ok"
    assert {"gpt_tls", "gpt_tcp", "gpt_call", "gpt_request"} <= {r["stage"] for r in rows(metrics)}


async def test_backup_permission_rechecked_after_backoff(tmp_path, delays, monkeypatch):
    from unittest.mock import Mock

    def down(request):
        raise httpx.ConnectError("drop")

    client, _ = _make_gpt_client(tmp_path, down)
    acquire = Mock(wraps=client._acquire_client)
    monkeypatch.setattr(client, "_acquire_client", acquire)
    permission = Mock(return_value="https://trusted.invalid")

    async def revoke(_):
        permission.return_value = None

    delays.side_effect = revoke
    with scope("key", proxy_url=permission), pytest.raises(GPTFailure):
        await client.complete(PROMPT)
    permission.assert_called_once_with()
    assert all(c.args[1] is None for c in acquire.call_args_list)


async def test_connection_timer_also_bounds_injected_transports(tmp_path, monkeypatch):
    async def wait(request):
        await asyncio.sleep(0.2)
        return _completed_sse("unexpected")

    client, _ = _make_gpt_client(tmp_path, wait)
    monkeypatch.setattr(gpt_recovery, "CONNECT_WINDOW", 0.01)
    with scope("key"), pytest.raises(GPTFailure) as err:
        await client.complete(PROMPT)
    # Custom transports may not publish write events. No proof of non-submission.
    assert err.value.uncertain and not err.value.retryable
