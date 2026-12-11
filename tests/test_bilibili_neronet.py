import base64
import hashlib
import json

import httpx
import pytest

from packages.core import napcat
from packages.core.bilibili import BiliError
from packages.core.config import Settings
from packages.core.napcat import NapCatClient, SendRejected, SendUncertain


URL = "http://bilibili:8092/media/" + "x" * 43
MIB = 1024 * 1024


def client(handler):
    return NapCatClient(Settings(_env_file=None, qq_protocol_backend="neronet", napcat_http_url="http://qq.test"),
                        httpx.MockTransport(handler))


def ok(**data):
    return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": data})


def send(bot, data, *, kind="group", as_file=False, name="fixture.mp4", **options):
    return bot.send_media(kind, 42, URL, name, as_file=as_file, expected_size=len(data),
                          expected_sha256=hashlib.sha256(data).hexdigest(), **options)


@pytest.mark.parametrize("kind", ["group", "private"])
@pytest.mark.parametrize("as_file", [False, True])
@pytest.mark.parametrize("large", [False, True])
async def test_single_verified_final_action(monkeypatch, kind, as_file, large):
    data = b"abc" * (130 if large else 2)
    monkeypatch.setattr(napcat, "_NERONET_JSON_BUDGET", 250)
    monkeypatch.setattr(napcat, "_NERONET_STREAM_CHUNK", 128)
    blocks, final = [], []

    def transport(req):
        if req.method == "GET":
            assert req.url == URL and "authorization" not in req.headers
            return httpx.Response(200, content=data, headers={"Content-Type": "video/mp4"})
        p = json.loads(req.content)
        assert URL.encode() not in req.content
        if req.url.path == "/upload_file_stream":
            stream = p["stream_id"]
            if p.get("is_complete"):
                assert b"".join(blocks) == data
                return ok(type="response", status="file_complete", stream_id=stream, received_chunks=len(blocks),
                          total_chunks=len(blocks), file_size=len(data), file_name="media.mp4",
                          file_path=f"/runtime/stream/files/{stream}/media.mp4", sha256=hashlib.sha256(data).hexdigest())
            assert p["chunk_index"] == len(blocks)
            if not blocks:
                assert (p["file_size"], p["total_chunks"], p["filename"]) == (len(data), 4, "media.mp4")
            blocks.append(base64.b64decode(p["chunk_data"], validate=True))
            return ok(type="stream", status="chunk_received", stream_id=stream, total_chunks=4, received_chunks=len(blocks))
        final.append(req.url.path)
        assert p["group_id" if kind == "group" else "user_id"] == 42
        if as_file:
            assert p["upload_file"] and p["name"] == "fixture.mp4"
            src = p["file"]
        else:
            assert len(p["message"]) == 1 and p["message"][0]["type"] == "video"
            src = p["message"][0]["data"]["file"]
        if large:
            assert src.startswith("/runtime/stream/files/") and src.endswith("/media.mp4")
        else:
            assert not blocks and base64.b64decode(src.removeprefix("base64://"), validate=True) == data
        return ok(file_id="file", message_id=1)

    await send(client(transport), data, kind=kind, as_file=as_file)
    assert final == [f"/upload_{kind}_file" if as_file else f"/send_{kind}_msg"]


@pytest.mark.parametrize("delta", [-1, 0, 1])
async def test_actual_serialized_json_budget(delta):
    # Align the envelope so adding/removing one ASCII byte straddles exactly 32 MiB.
    budget = 32 * MIB
    name = "媒体.mp4"
    envelope = {"group_id": 42, "message": [{"type": "video", "data": {"file": "base64://", "name": name}}]}
    pad = (budget - napcat._json_bytes(envelope)) % 4 + 4
    n = (budget - napcat._json_bytes(envelope) - pad) // 4 * 3
    name += "x" * (pad + delta)
    data = bytes(n)
    seen = []

    def transport(req):
        if req.method == "GET":
            return httpx.Response(200, content=data, headers={"Content-Type": "video/mp4"})
        seen.append(req.url.path)
        if req.url.path == "/upload_file_stream":
            return httpx.Response(503)
        assert len(req.content) == budget + delta
        return ok(message_id=1)

    action = send(client(transport), data, name=name)
    if delta > 0:
        with pytest.raises(SendRejected):
            await action
        assert seen == ["/upload_file_stream"] * 2  # First chunk and scoped reset.
    else:
        await action
        assert seen == ["/send_group_msg"]


@pytest.mark.parametrize("as_file,cap", [(False, 100 * MIB), (True, 300 * MIB)])
@pytest.mark.parametrize("delta", [-1, 0, 1])
async def test_size_limit_checked_before_read(as_file, cap, delta):
    calls = []

    def transport(req):
        calls.append(req.method)
        return httpx.Response(503)

    with pytest.raises(BiliError if delta > 0 else SendRejected):
        await client(transport).send_media("group", 42, URL, "m.mp4", as_file=as_file,
                                           expected_size=cap + delta, expected_sha256="0" * 64)
    assert calls == ([] if delta > 0 else ["GET"])


@pytest.mark.parametrize("failure", ["partial", "wrong_mime", "length", "oversize", "truncated", "checksum", "redirect", "encoding"])
async def test_bad_ticket_never_reaches_onebot(failure):
    data = b"sample"
    headers = {"Content-Type": "video/mp4"}
    code = 200
    body = data
    if failure == "partial":
        code = 206
    elif failure == "wrong_mime":
        headers["Content-Type"] = "text/html"
    elif failure == "length":
        headers["Content-Length"] = "123"
    elif failure in {"oversize", "truncated", "checksum"}:
        body = {"oversize": data + data, "truncated": data[:2], "checksum": data.upper()}[failure]
    elif failure == "redirect":
        code, headers["Location"] = 302, "http://unused.invalid/"
    else:
        headers["Content-Encoding"] = "other"

    def transport(req):
        assert req.method == "GET" and req.url == URL
        return httpx.Response(code, content=body, headers=headers)

    with pytest.raises((BiliError, SendRejected)):
        await send(client(transport), data)


@pytest.mark.parametrize("failure", ["disconnect", "missing_receipt", "http_500", "generic", "explicit_refusal"])
async def test_uncertain_final_is_not_retried(failure):
    final = []

    def transport(req):
        if req.method == "GET":
            return httpx.Response(200, content=b"x", headers={"Content-Type": "video/mp4"})
        final.append(req.url.path)
        if failure == "disconnect":
            raise httpx.ReadError("lost")
        if failure == "missing_receipt":
            return ok()
        if failure == "http_500":
            return httpx.Response(500)
        message = "NERONET_DOWNLOAD_REFUSED: fixture" if failure == "explicit_refusal" else "failed"
        return httpx.Response(200, json={"status": "failed", "retcode": 1400, "wording": message})

    with pytest.raises(BiliError if failure == "explicit_refusal" else SendUncertain):
        await send(client(transport), b"x")
    assert final == ["/send_group_msg"]


async def test_spool_exhaustion_is_known_before_final(monkeypatch):
    def no_disk():
        raise OSError("no space")
    monkeypatch.setattr(napcat.tempfile, "TemporaryFile", no_disk)
    with pytest.raises(SendRejected):
        await send(client(lambda _: pytest.fail("no action expected")), b"x")
