"""Loopback HTTP/1.1 and offline checks for the dedicated GPT connection."""

import asyncio
from contextlib import asynccontextmanager, suppress
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from packages.core import ai_egress, chatgpt_llm, chatgpt_login, chatgpt_search, gpt_recovery, top20_art
from packages.core.gpt_recovery import GPTFailure
from test_gpt_chat_backend import _completed_sse, _make_gpt_client

PROMPT = [dict(role="user", content="test")]
ROUTE = ("http://127.0.0.1:9876", 1)


@asynccontextmanager
async def loopback():
    connections = []
    requests = []
    clients = set()

    async def handler(reader, writer):
        connections.append(True)
        clients.add(writer)
        try:
            while True:
                header = await reader.readuntil(b"\r\n\r\n")
                requests.append(header)
                if header.startswith(b"CONNECT "):
                    writer.write(b"HTTP/1.1 503 Unavailable\r\nContent-Length: 0\r\n\r\n")
                    await writer.drain()
                    return
                fields = dict(s.split(b": ", 1) for s in header.lower().split(b"\r\n") if b": " in s)
                await reader.readexactly(int(fields[b"content-length"]))
                chunk = _completed_sse("ok").content
                writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n")
                writer.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                await writer.drain()
                # Reproduces the gap between response.completed and the HTTP terminator.
                await asyncio.sleep(0.01)
                writer.write(b"0\r\n\r\n")
                await writer.drain()
        except (asyncio.IncompleteReadError, OSError):
            pass
        finally:
            writer.close()
            clients.discard(writer)

    async with await asyncio.start_server(handler, "127.0.0.1", 0) as server:
        try:
            yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", connections, requests
        finally:
            for writer in list(clients):
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()


async def test_real_http_pool_drains_and_reuses_after_completed(tmp_path, monkeypatch):
    observed = Mock()
    monkeypatch.setattr(ai_egress, "observe", observed)
    client, _ = _make_gpt_client(tmp_path, lambda _: None)
    client.transport = None
    search = chatgpt_search.ChatGPTSearch(tmp_path)
    search.login = client.login
    async with loopback() as (url, connections, requests):
        # The test server acts as an HTTP proxy. It never contacts the origin.
        monkeypatch.setattr(chatgpt_llm, "API", "http://origin.invalid")
        monkeypatch.setattr(chatgpt_search, "API", "http://origin.invalid")
        epoch = 1
        monkeypatch.setattr(ai_egress, "route", lambda: (url, epoch))
        try:
            for _ in range(3):
                assert await client.complete(PROMPT) == "ok"
            assert len(requests) == 3 and len(connections) == 1
            assert [x.kwargs["reused"] for x in observed.call_args_list] == [False, True, True]
            assert all(x.kwargs["first_ms"] >= 0 for x in observed.call_args_list)
            pool = client._pool._transport._pool
            assert (pool._max_connections, pool._max_keepalive_connections, pool._keepalive_expiry) == (
                10,
                4,
                60,
            )
            for _ in range(3):
                _, _, error = await search._call(
                    instructions="sys", content="q", web_search=False, allowed=lambda: True
                )
                assert not error
            assert len(requests) == 6 and len(connections) == 2
            old = client._pool
            epoch += 1
            assert await client.complete(PROMPT) == "ok"
            assert len(connections) == 3 and old.is_closed
            assert observed.call_count == 4
        finally:
            await client.close()
            await search.close()


async def test_proxy_unavailable_no_direct_no_backup_and_one_logical_error(tmp_path, monkeypatch):
    observed = Mock()
    backup = Mock()
    monkeypatch.setattr(ai_egress, "observe", observed)
    client, _ = _make_gpt_client(tmp_path, lambda _: None)
    client.transport = None
    async with loopback() as (url, connections, requests):
        monkeypatch.setattr(chatgpt_llm, "API", "https://origin.invalid")
        monkeypatch.setattr(ai_egress, "route", lambda: (url, 1))
        with gpt_recovery.scope("qq", proxy_url=backup) as recovery, pytest.raises(GPTFailure) as failure:
            await client.complete(PROMPT)
        assert failure.value.kind == "connect"
        assert recovery.login_revision == "rev-1"
        backup.assert_not_called()
        assert len(connections) == len(requests) == 3
        assert all(q.startswith(b"CONNECT origin.invalid:443 ") and b"Bearer" not in q for q in requests)
        assert observed.call_count == 1 and observed.call_args.kwargs["kind"] == "connect"
        await client.close()


@pytest.mark.parametrize("variant", ["group", "search", "login"])
async def test_late_connect_error_never_replays_submitted_request(tmp_path, monkeypatch, variant):
    monkeypatch.setattr(ai_egress, "route", lambda: ROUTE)
    monkeypatch.setattr(ai_egress, "observe", Mock())
    calls = []
    event = "http11.send_request_headers.started"

    async def sent(req):
        calls.append(req)
        await req.extensions["trace"](event, {})
        raise httpx.ConnectError("late")

    def exchange(req):
        calls.append(req)
        req.extensions["trace"](event, {})
        raise httpx.ConnectError("late")

    client, _ = _make_gpt_client(tmp_path, sent)
    if variant == "login":
        login = chatgpt_login.ChatGPTLogin(tmp_path, transport=httpx.MockTransport(exchange))
        with pytest.raises(chatgpt_login.LoginError, match="exchange_network"):
            login._request("POST", chatgpt_login.TOKEN)
    elif variant == "group":
        with pytest.raises(GPTFailure) as failure:
            await client.complete(PROMPT)
        assert failure.value.uncertain
    else:
        search = chatgpt_search.ChatGPTSearch(tmp_path, transport=client.transport)
        search.login = client.login
        assert (await search._call(instructions="sys", content="q", web_search=True, allowed=lambda: True))[
            -1
        ] == "unavailable"
    assert len(calls) == 1


async def test_pause_prevents_chat_search_image_and_refresh(tmp_path, monkeypatch):
    monkeypatch.setattr(ai_egress, "route", Mock(side_effect=GPTFailure("connect")))
    monkeypatch.setattr(ai_egress, "observe", Mock())
    called = Mock(side_effect=AssertionError("network contacted"))
    client, _ = _make_gpt_client(tmp_path, called)
    search = chatgpt_search.ChatGPTSearch(tmp_path, transport=client.transport)
    search.login = client.login
    with pytest.raises(GPTFailure):
        await client.complete(PROMPT)
    assert (await search._call(instructions="sys", content="q", web_search=True, allowed=lambda: True))[
        -1
    ] == "unavailable"
    with pytest.raises(GPTFailure):
        await top20_art.generate("test", b"")
    with pytest.raises(chatgpt_login.LoginError, match="exchange_network"):
        chatgpt_login.ChatGPTLogin(tmp_path, transport=client.transport)._request("POST", chatgpt_login.TOKEN)
    called.assert_not_called()


async def test_route_change_during_backoff_stops_before_retry(tmp_path, monkeypatch):
    route = ROUTE
    monkeypatch.setattr(ai_egress, "route", lambda: route)
    monkeypatch.setattr(ai_egress, "observe", Mock())
    handler = AsyncMock(side_effect=httpx.ConnectError("down"))
    client, _ = _make_gpt_client(tmp_path, handler)

    async def switch(delay):
        nonlocal route
        route = (None, 2)

    monkeypatch.setattr(asyncio, "sleep", switch)
    with pytest.raises(GPTFailure) as failure:
        await client.complete(PROMPT)
    assert failure.value.kind == "connect"
    handler.assert_awaited_once()


@pytest.mark.parametrize("trail", ["timeout", "error", "huge", "cancel"])
async def test_bad_trailer_cannot_discard_answer_or_swallow_cancellation(trail):
    class Trailing(httpx.AsyncByteStream):
        async def __aiter__(self):
            for c in _completed_sse("成功").content:
                yield bytes([c])
            if trail == "timeout":
                await asyncio.sleep(5)
            elif trail == "error":
                raise httpx.ReadError("trailer interrupted")
            elif trail == "huge":
                yield b"x" * 65536
                raise AssertionError("drain unbounded")
            else:
                raise asyncio.CancelledError

    response = httpx.Response(200, stream=Trailing())
    try:
        async with asyncio.timeout(1):
            if trail == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await chatgpt_llm._completed_chat(response)
            else:
                result = await chatgpt_llm._completed_chat(response)
                assert result["output"][0]["content"][0]["text"] == "成功"
    finally:
        await response.aclose()


def test_prewrite_attempts_reserve_four_seconds_for_final_handshake(monkeypatch):
    now = 100.0
    monkeypatch.setattr(gpt_recovery.time, "monotonic", lambda: now)
    monkeypatch.setattr(gpt_recovery.random, "uniform", lambda *_: 1.15)
    handshake = gpt_recovery.Handshake(now + 12, route=ROUTE)
    for failed in (0, 1):
        now += handshake.attempt_budget(failed)
        now += handshake.retry_delay(httpx.ConnectTimeout("failed"), failed)
    assert handshake.attempt_budget(2) == pytest.approx(4.0)
    with pytest.raises(GPTFailure):
        handshake.retry_delay(httpx.ConnectTimeout("failed"), 2)


async def test_recheck_pause_before_authenticated_write(monkeypatch):
    monkeypatch.setattr(ai_egress, "route", Mock(side_effect=GPTFailure("connect")))
    handshake = gpt_recovery.Handshake(None, route=ROUTE)
    await handshake.trace("http11.send_request_headers.started", {"request": Mock(method=b"CONNECT")})
    with pytest.raises(GPTFailure):
        await handshake.trace("http11.send_request_headers.started", {"request": Mock(method=b"POST")})
    assert not handshake.written


async def test_auth_and_image_select_only_the_dedicated_proxy(monkeypatch, tmp_path):
    monkeypatch.setattr(ai_egress, "route", lambda: ROUTE)
    transport = Mock(return_value=httpx.MockTransport(lambda request: httpx.Response(200, json={"ok": True})))
    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    login = chatgpt_login.ChatGPTLogin(tmp_path)
    assert login._request("POST", chatgpt_login.TOKEN) == {"ok": True}
    transport.assert_called_once_with(proxy=ROUTE[0], retries=0, trust_env=False)

    client = Mock(side_effect=httpx.ConnectError("unavailable"))
    monkeypatch.setattr(httpx, "AsyncClient", client)
    with pytest.raises(httpx.ConnectError):
        await top20_art.generate("test", b"")
    client.assert_called_once()
    assert client.call_args.kwargs["proxy"] == ROUTE[0]
    assert client.call_args.kwargs["trust_env"] is False
