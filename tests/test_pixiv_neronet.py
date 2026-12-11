import base64
import hashlib
import json

import httpx
import pytest

from packages.core import napcat
from packages.core.config import Settings
from packages.core.napcat import NapCatClient, SendRejected, SendUncertain
from packages.core.pixiv import PixivError


def ticket(index):
    return "http://pixiv:8093/media/" + str(index).zfill(43)


def settings(backend="neronet", **kwargs):
    return Settings(_env_file=None, napcat_http_url="http://qq.test", bot_qq=800,
                    qq_protocol_backend=backend, **kwargs)


def ok(**data):
    return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": data})


def asset(data=b"image", mime="image/png"):
    return httpx.Response(200, content=data, headers={"Content-Type": mime})


@pytest.mark.parametrize(("kind", "forward"), [("private", False), ("private", True), ("group", True)])
async def test_neronet_pixiv_images(kind, forward):
    targets = {"private": "user_id", "group": "group_id"}
    images = [{"url": ticket(i), "page": i} for i in range(1, 3 if forward else 2)]
    calls = []

    def transport(request):
        calls.append(request)
        if request.method == "GET":
            assert request.url.host == "pixiv" and "authorization" not in request.headers
            return asset(request.url.path[-1].encode())
        assert request.url.path == (f"/send_{kind}_forward_msg" if forward else f"/send_{kind}_msg")
        body = json.loads(request.content)
        assert body[targets[kind]] == 900
        segments = ([n["data"]["content"][1] for n in body["messages"]] if forward else body["message"])
        assert [s["data"]["file"] for s in segments] == ["base64://" + ("MQ==" if i == 1 else "Mg==")
                                                         for i in range(1, len(images) + 1)]
        return ok(message_id=42)

    def authorized():
        assert len(calls) == len(images)

    result = await NapCatClient(settings(), httpx.MockTransport(transport)).send_images(
        kind, 900, images, "公开作品", forward=forward, before_send=authorized)
    assert result == {"message_id": 42}
    assert [r.method for r in calls] == ["GET"] * len(images) + ["POST"]


@pytest.mark.parametrize("fail", [None, "second_batch_rejected", "permissions_revoked", "download"])
async def test_neronet_forward_splits_by_encoded_json_without_retrying_partial_delivery(monkeypatch, fail):
    monkeypatch.setattr(napcat, "_NERONET_JSON_BUDGET", 480)
    calls = []
    reads = []

    def transport(request):
        if request.method == "GET":
            reads.append(request.url.path[-1])
            if fail == "download" and len(reads) == 4:
                return httpx.Response(404)
            return asset(bytes([int(reads[-1])]) * 36)
        assert len(reads) == 4
        assert len(request.content) <= 480
        body = json.loads(request.content)
        nodes = body["messages"]
        calls.append([base64.b64decode(n["data"]["content"][1]["data"]["file"][9:])[0] for n in nodes])
        if fail == "second_batch_rejected" and len(calls) == 2:
            return httpx.Response(413)
        return ok(message_id=len(calls))

    def authorized():
        if fail == "permissions_revoked" and calls:
            raise PixivError("cancelled")

    client = NapCatClient(settings(), httpx.MockTransport(transport))
    send = client.send_images("group", 900, [{"url": ticket(i), "page": i} for i in range(1, 5)],
                              "标题", forward=True, before_send=authorized)
    if fail == "download":
        with pytest.raises(SendRejected):
            await send
        assert not calls
    elif fail:
        with pytest.raises(SendUncertain):
            await send
        assert calls == ([[1, 2], [3, 4]] if fail == "second_batch_rejected" else [[1, 2]])
    else:
        assert await send == {"message_id": 2}
        assert calls == [[1, 2], [3, 4]]


@pytest.mark.parametrize("kind", ["private", "group"])
@pytest.mark.parametrize("large", [False, True])
async def test_neronet_pixiv_file_transfer(kind, large, monkeypatch):
    monkeypatch.setattr(napcat, "_NERONET_JSON_BUDGET", 320)
    monkeypatch.setattr(napcat, "_NERONET_STREAM_CHUNK", 200)
    data = b"abc" * (207 if large else 4)
    blocks, events = [], []

    def transport(request):
        if request.method == "GET":
            return asset(data, "text/plain; charset=utf-8")
        event = request.url.path
        events.append(event)
        params = json.loads(request.content)
        if event == "/upload_file_stream":
            stream_id = params["stream_id"]
            count = (len(data) + 199) // 200
            if params.get("is_complete"):
                assert b"".join(blocks) == data
                return ok(type="response", stream_id=stream_id, status="file_complete", total_chunks=count,
                          received_chunks=count, file_path=f"/runtime/data/stream/files/{stream_id}/asset",
                          file_name="asset", file_size=len(data), sha256=hashlib.sha256(data).hexdigest())
            assert params["chunk_index"] == len(blocks)
            if not blocks:
                assert params["total_chunks"] == count and params["file_size"] == len(data)
                assert params["expected_sha256"] == hashlib.sha256(data).hexdigest()
                assert params["filename"] == "asset"
            blocks.append(base64.b64decode(params["chunk_data"], validate=True))
            return ok(type="stream", stream_id=stream_id, status="chunk_received",
                      total_chunks=count, received_chunks=len(blocks))
        assert event == f"/upload_{kind}_file"
        assert params["user_id" if kind == "private" else "group_id"] == 900
        assert params["name"] == "作品.txt" and params["upload_file"] is True
        if large:
            assert params["file"].startswith("/runtime/data/stream/files/") and params["file"].endswith("/asset")
        else:
            assert base64.b64decode(params["file"][9:], validate=True) == data
        return ok(file_id="receipt")

    client = NapCatClient(settings(), httpx.MockTransport(transport))
    result = await client.send_media(kind, 900, ticket(1), "作品.txt", as_file=True, provider="pixiv")
    assert result == {"file_id": "receipt"}
    assert events.count("/upload_file_stream") == (5 if large else 0)


@pytest.mark.parametrize("failure", ["chunk", "complete_hash", "complete_path", "receipt"])
async def test_neronet_pixiv_stream_failure_does_not_send_unverified_file(monkeypatch, failure):
    monkeypatch.setattr(napcat, "_NERONET_JSON_BUDGET", 150)
    data = b"xyz" * 300
    events = []

    def transport(request):
        if request.method == "GET":
            return asset(data, "application/zip")
        params = json.loads(request.content)
        if request.url.path == "/upload_group_file":
            events.append("attempt")
            return ok()
        assert request.url.path == "/upload_file_stream"
        stream_id = params["stream_id"]
        if params.get("reset"):
            events.append("reset")
            return ok(type="reset", stream_id=stream_id)
        if params.get("is_complete"):
            events.append("complete")
            return ok(type="response", stream_id=stream_id, status="file_complete", total_chunks=1,
                      received_chunks=1, file_path="/etc/passwd" if failure == "complete_path"
                      else f"/runtime/stream/files/{stream_id}/asset", file_name="asset",
                      file_size=len(data), sha256="" if failure == "complete_hash" else hashlib.sha256(data).hexdigest())
        events.append("chunk")
        if failure == "chunk":
            return httpx.Response(500)
        return ok(type="stream", stream_id=stream_id, status="chunk_received", total_chunks=1, received_chunks=1)

    client = NapCatClient(settings(), httpx.MockTransport(transport))
    with pytest.raises(SendUncertain if failure == "receipt" else SendRejected):
        await client.send_media("group", 900, ticket(1), "asset.zip", as_file=True, provider="pixiv")
    if failure == "receipt":
        assert events == ["chunk", "complete", "attempt"]
    elif failure == "chunk":
        assert events == ["chunk", "reset"]
    else:
        assert events == ["chunk", "complete", "reset"]


@pytest.mark.parametrize(("status", "headers", "error"), [
    (307, {"Location": "http://untrusted.test/"}, SendRejected),
    (200, {"Content-Type": "image/png", "Content-Length": "99"}, ValueError),
    (200, {"Content-Type": "text/html"}, ValueError),
])
async def test_neronet_pixiv_download_is_scoped_and_validated(status, headers, error):
    def transport(request):
        assert request.method == "GET" and request.url.host == "pixiv"
        return httpx.Response(status, content=b"123", headers=headers)

    client = NapCatClient(settings(), httpx.MockTransport(transport))
    with pytest.raises(error):
        await client.send_images("private", 900, [{"url": ticket(1), "page": 1}], "caption")


async def test_neronet_refuses_alternate_ticket_origin_even_if_configured():
    def transport(_request):
        pytest.fail("An alternate Pixiv origin must not be fetched")

    client = NapCatClient(settings(pixiv_internal_url="http://alternate.test"), httpx.MockTransport(transport))
    with pytest.raises(ValueError, match="ticket origin"):
        await client.send_images("private", 900, [{"url": ticket(1).replace("pixiv:8093", "alternate.test"),
                                                   "page": 1}], "caption")


async def test_napcat_preserves_pixiv_onebot_url_transport():
    requests = []

    def transport(request):
        assert request.method == "POST"
        requests.append((request.url.path, json.loads(request.content)))
        return ok(file_id="receipt", message_id=42)

    client = NapCatClient(settings("napcat"), httpx.MockTransport(transport))
    await client.send_images("group", 900, [{"url": ticket(1), "page": 1}], "caption", forward=True)
    await client.send_media("private", 900, ticket(2), "asset.txt", as_file=True, provider="pixiv")
    assert requests[0][0] == "/send_group_forward_msg"
    assert requests[0][1]["messages"][0]["data"]["content"][1]["data"]["file"] == ticket(1)
    assert requests[1] == ("/upload_private_file", {"user_id": 900, "file": ticket(2),
                                                   "name": "asset.txt", "upload_file": True})
