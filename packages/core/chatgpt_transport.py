"""HTTP pools, bounded SSE completion and route checks for ChatGPT Responses."""

from __future__ import annotations

import asyncio
import json
import time

import httpx

from packages.core import ai_egress
from packages.core.gpt_recovery import GPTFailure


class ResponsesPool:
    """One current client per adapter, gracefully retiring on a route change."""

    def __init__(self, transport):
        self.transport = transport
        self._pool = None
        self._pool_key = None
        self._leases = {}

    async def _acquire_client(self, timeout, fallback_proxy, route):
        proxy_url, generation = route
        if self.transport is not None:
            # Test transports never make a connection of their own.
            return (
                httpx.AsyncClient(
                    timeout=timeout, trust_env=False, follow_redirects=False, transport=self.transport
                ),
                False,
                True,
            )
        if fallback_proxy and not proxy_url:
            # The old, opt-in last-attempt proxy exists only on legacy installations.
            try:
                url = httpx.URL(fallback_proxy)
                if (
                    url.scheme not in ("http", "https")
                    or not url.host
                    or url.path != "/"
                    or url.query
                    or url.fragment
                ):
                    raise ValueError
                return (
                    httpx.AsyncClient(proxy=url, trust_env=False, timeout=timeout, follow_redirects=False),
                    False,
                    True,
                )
            except (ValueError, httpx.InvalidURL, TypeError):
                raise GPTFailure("provider") from None
        key = (asyncio.get_running_loop(), proxy_url, generation)
        while self._pool is not None and (self._pool_key != key or self._pool.is_closed):
            await self._retire(self._pool)
            if ai_egress.route() != route:
                raise GPTFailure("connect")
        reused = self._pool is not None
        if not reused:
            # With a custom transport HTTPX ignores limits supplied to AsyncClient.
            self._pool = httpx.AsyncClient(
                timeout=httpx.Timeout(90.0, connect=8.0),
                trust_env=False,
                follow_redirects=False,
                transport=httpx.AsyncHTTPTransport(
                    proxy=proxy_url,
                    retries=0,
                    trust_env=False,
                    limits=httpx.Limits(
                        max_connections=10, max_keepalive_connections=4, keepalive_expiry=60.0
                    ),
                ),
            )
            self._pool_key = key
        client = self._pool
        self._leases[client] = self._leases.get(client, 0) + 1
        return client, reused, False

    async def _retire(self, client):
        if self._pool is client:
            self._pool = self._pool_key = None
        if client is not None and client not in self._leases and not client.is_closed:
            try:
                await client.aclose()
            except (RuntimeError, httpx.HTTPError, OSError):
                pass

    async def _release(self, client):
        if client not in self._leases:  # Ephemeral client
            await client.aclose()
            return
        self._leases[client] -= 1
        if not self._leases[client]:
            del self._leases[client]
            if client is not self._pool:
                await self._retire(client)

    async def close(self):
        await self._retire(self._pool)


async def _lines(chunks):
    """Split SSE without buffering an unlimited line. Support CR, LF and CRLF."""
    total = 0
    buf = bytearray()
    cr = False
    async for chunk in chunks:
        total += len(chunk)
        if total > 4_000_000:
            return
        if cr and chunk.startswith(b"\n"):
            chunk = chunk[1:]
        cr = chunk.endswith(b"\r")
        parts = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
        for part in parts[:-1]:
            buf.extend(part)
            yield buf.decode()
            buf.clear()
        buf.extend(parts[-1])


async def drain(chunks, deadline=None):
    """A valid terminal event is final. Read the HTTP terminator if it is cheap."""
    limit = 0.25 if deadline is None else min(0.25, deadline - time.monotonic() - 0.02)
    if limit <= 0:
        return
    try:
        stop = time.monotonic() + limit
        async with asyncio.timeout(limit):
            remaining = 64 * 1024
            async for chunk in chunks:
                remaining -= len(chunk)
                if remaining <= 0 or time.monotonic() >= stop:
                    break
    except (TimeoutError, OSError, httpx.HTTPError, ValueError):
        # response.close() will discard a connection without proper HTTP framing.
        pass


async def completed(response, timing=None, *, deadline=None, search=False):
    chunks = response.aiter_bytes()
    event = []
    finished = {}
    response_id = None
    async for line in _lines(chunks):
        if line.startswith("data:"):
            event.append(line[5:].lstrip())
        elif not line and event:
            data = json.loads("\n".join(event))
            event = []
            if not isinstance(data, dict) or data.get("type") in {
                "error",
                "response.failed",
                "response.cancelled",
                "response.incomplete",
            }:
                return {}
            if data.get("type") == "response.output_text.delta" and data.get("delta") and timing is not None:
                timing.setdefault("first", time.monotonic())
            if data.get("type") == "response.created":
                if not isinstance(data.get("response"), dict):
                    return {}
                response_id = data["response"].get("id")
            if data.get("type") == "response.output_item.done":
                item, index = data.get("item"), data.get("output_index")
                if not isinstance(item, dict) or type(index) is not int or not 0 <= index < 256:
                    return {}
                if item.get("type") in ("message", "web_search_call") or (
                    not search and item.get("type") == "function_call"
                ):
                    if index in finished or item.get("status", "completed") != "completed":
                        return {}
                    finished[index] = item
            if data.get("type") == "response.completed":
                result = data.get("response")
                if not isinstance(result, dict) or result.get("status") != "completed":
                    return {}
                if response_id and result.get("id") != response_id:
                    return {}
                if not result.get("output") and finished:
                    result["output"] = [finished[i] for i in sorted(finished)]
                await drain(chunks, deadline)
                return result
    return {}
