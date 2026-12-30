"""HTTP acknowledgement boundaries and durable notification outcomes."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import NapCatClient, SendRejected, SendUncertain
from packages.core.notifications import Dispatcher


def success(**data):
    return {"status": "ok", "retcode": 0, "data": data}


def failure(code, **extra):
    return {"status": "failed", "retcode": 1400, "message": code, **extra}


def transport(tmp_path, backend, reply, *, status=200):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900, allowed_groups="100",
                        qq_protocol_backend=backend, napcat_http_url="https://onebot.invalid")
    calls = []

    def respond(request):
        calls.append(request.url.path)
        if isinstance(reply, bytes):
            return httpx.Response(status, content=reply)
        return httpx.Response(status, json=reply)

    client = NapCatClient(settings, httpx.MockTransport(respond))
    client.ready = AsyncMock(return_value=True)
    return settings, client, calls


@pytest.mark.parametrize("backend", ["neronet", "napcat"])
@pytest.mark.parametrize("feature,kind,fmt,action", [
    ("ddl", "private", "text", "send_private_msg"),
    ("pixiv", "group", "text", "send_group_msg"),
    ("steam", "group", "text", "send_group_forward_msg"),
    ("steam", "group", "forward", "send_group_forward_msg"),
    ("pixiv", "group", "forward", "send_group_forward_msg"),
    ("pixiv", "private", "forward", "send_private_forward_msg"),
])
async def test_uncertain_outbox_never_replays_on_restart(tmp_path, backend, feature, kind, fmt, action):
    settings, client, calls = transport(tmp_path, backend, success(message_id=0))
    db = Database(settings.database_path)
    body = json.dumps({"title": "Heading", "nodes": ["fixture"]}) if fmt == "forward" else "fixture"
    db.enqueue(feature + ":fixture", kind, 100 if kind == "group" else 900, body, message_format=fmt)
    async with client:
        for _ in range(2):
            await Dispatcher(settings, db, client).tick()
    assert calls == ["/" + action]
    with db.transaction() as conn:
        assert tuple(conn.execute("SELECT status, attempts, last_error, next_attempt FROM outbox").fetchone()) == (
            "uncertain", 1, "acknowledgement_missing", 0,
        )


@pytest.mark.parametrize("backend", ["neronet", "napcat"])
@pytest.mark.parametrize("reply", [
    b'{"status":"ok","retcode":0,"data":{"message_id":0,"message_id":10}}',
    b'{"invalid"', [], {}, None, success(), success(file_id="opaque"),
    *[success(message_id=value) for value in (None, True, False, "", "  ", "junk", "0", 0, "01", 1.0,
                                               "1٢", "2\n", "+1", "1" * 21)],
    {**success(message_id=9), "retcode": False}, {**success(message_id=9), "retcode": 0.0},
    {**success(message_id=9), "status": "failed"}, {**success(message_id=9), "message_id": 88},
    {**success(message_id=9), "message": "NERONET_SEND_FAILED"},
    failure("NERONET_SEND_REJECTED", data={"message_id": 5}),
    failure("NERONET_ACTION_DISABLED", data={"file_id": "receipt"}),
    failure("NERONET_SEND_REJECTED", wording="NERONET_SEND_UNCONFIRMED"),
    failure("NERONET_ACTION_DISABLED: NERONET_SEND_NO_RESPONSE"),
    failure("NERONET_SEND_REJECTED", retcode=True),
    failure("NERONET_SEND_REJECTED", retcode=0),
    failure("NERONET_SEND_FAILED"), failure("NERONET_SEND_TRANSPORT_FAILED"),
    failure("NERONET_SEND_NO_RESPONSE"), failure("NERONET_SEND_UNCONFIRMED"),
    failure("ambiguous private marker"), {"status": "failed", "retcode": 1500},
])
async def test_malformed_or_conflicting_sends_remain_uncertain_on_all_paths(tmp_path, backend, reply):
    _, client, calls = transport(tmp_path, backend, reply)
    async with client:
        for send in (
            client.send("private", 900, "fixture", temporary_groups=lambda: pytest.fail("unsafe fallback")),
            client.send("group", 100, "fixture"),
            client.send_group_forward(100, "title", ["fixture"]),
            client.send_forward("private", 900, "title", ["fixture"], require_receipt=True),
            client._media_call("send_group_msg", {}, timeout=1),
        ):
            with pytest.raises(SendUncertain) as error:
                await send
            assert "private marker" not in str(error.value)
    assert len(calls) == 5


@pytest.mark.parametrize("value", [None, True, False, -1, 0, "0", "-1", "  ", "", "id\n", {}, []])
async def test_invalid_file_receipt_cannot_be_replaced_by_message_id(tmp_path, value):
    _, client, _ = transport(tmp_path, "neronet", success(file_id=value, message_id=12))
    async with client:
        with pytest.raises(SendUncertain):
            await client._media_call("upload_group_file", {}, timeout=1, receipt_field="file_id")


@pytest.mark.parametrize("backend", ["neronet", "napcat"])
async def test_signed_message_ids_opaque_file_ids_and_confirmed_rejections(tmp_path, backend):
    _, client, _ = transport(tmp_path, backend, success(message_id="-200", file_id="/opaque-id"))
    async with client:
        assert (await client.send("group", 100, "fixture"))["message_id"] == "-200"
        assert (await client.send_forward("private", 900, "Title", ["fixture"]))["message_id"] == "-200"
        data = await client._media_call("upload_private_file", {}, timeout=1, receipt_field="file_id")
        assert data["file_id"] == "/opaque-id"
    _, client, _ = transport(tmp_path, backend, failure("NERONET_ACTION_FORBIDDEN"))
    async with client:
        with pytest.raises(SendRejected):
            await client.send_group_forward(100, "Title", ["fixture"])


async def test_dispatcher_checks_injected_client_receipts_before_committing(tmp_path):
    settings, client, calls = transport(tmp_path, "neronet", success(message_id=8))
    db = Database(settings.database_path)
    client.send = AsyncMock(return_value=None)
    db.enqueue("ddl:fixture", "private", 900, "fixture")
    await Dispatcher(settings, db, client).tick()
    with db.transaction() as conn:
        assert conn.execute("SELECT status FROM outbox").fetchone()[0] == "uncertain"
    assert not calls


@pytest.mark.parametrize("status", [400, 401, 403, 413])
@pytest.mark.parametrize("reply", [
    success(message_id=8001), success(file_id="/upload"),
    failure("NERONET_ACTION_DISABLED", data={"message_id": 8001}),
    failure("NERONET_SEND_UNCONFIRMED"), failure("rich media transfer failed"),
    b'{"status":"failed","retcode":1400,"message":"NERONET_ACTION_DISABLED","data":{"message_id":1},"data":{}}',
    b'{"status":"ok","data":{"message_id":8',
])
async def test_http_error_never_overrides_a_possible_media_delivery(tmp_path, status, reply):
    _, client, calls = transport(tmp_path, "neronet", reply, status=status)
    async with client:
        with pytest.raises(SendUncertain):
            await client.send_forward("private", 900, "fixture", ["test"], require_receipt=True)
        with pytest.raises(SendUncertain):
            await client._media_call("upload_group_file", {}, receipt_field="file_id", timeout=1)
    assert calls == ["/send_private_forward_msg", "/upload_group_file"]


@pytest.mark.parametrize("status,reply", [
    (413, b""), (403, b"<html>Forbidden</html>"), (401, {"detail": "Unauthorized"}),
    (400, failure("NERONET_ACTION_DISABLED")),
])
async def test_definite_http_refusals_remain_rejected(tmp_path, status, reply):
    _, client, _ = transport(tmp_path, "neronet", reply, status=status)
    async with client:
        with pytest.raises(SendRejected):
            await client._media_call("send_group_msg", {}, timeout=1)
