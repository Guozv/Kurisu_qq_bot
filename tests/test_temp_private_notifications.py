"""Synthetic OneBot text receipts, group membership checks and outbox transitions."""

import json

import httpx
import pytest

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import NapCatClient, SendRejected, SendUncertain, TempSessionUnavailable
from packages.core.notifications import Dispatcher


def envelope(data):
    return {"status": "ok", "retcode": 0, "data": data}


def rejected(code="NERONET_SEND_REJECTED", retcode=1500):
    return {"status": "failed", "retcode": retcode, "wording": code + ": fixture"}


def members(group):
    return envelope([{"group_id": group, "user_id": 8}, {"group_id": group, "user_id": "9"}])


def kit(tmp_path, replies, *, backend="neronet", during=None):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=8, owner_qq=7, allowed_groups="10",
                        qq_protocol_backend=backend, napcat_http_url="https://qq.example.org")
    calls = []

    def respond(request):
        action = request.url.path.lstrip("/")
        params = json.loads(request.content)
        calls.append((action, params))
        if during:
            during(action)
        response = replies.pop(0)
        if isinstance(response, Exception):
            raise response
        return httpx.Response(200, json=response)

    return settings, NapCatClient(settings, httpx.MockTransport(respond)), calls


async def test_friend_private_send_never_discovers_or_reads_authorizations(tmp_path):
    _, client, calls = kit(tmp_path, [envelope({"message_id": 42})])
    got = await client.send("private", 9, "结果", temporary_groups=lambda: pytest.fail("friend lookup"))
    assert got == {"message_id": 42}
    assert calls == [("send_private_msg", {"user_id": 9, "message": [{"type": "text", "data": {"text": "结果"}}]})]


async def test_definite_rejection_retries_once_as_private_to_same_person(tmp_path):
    _, client, calls = kit(tmp_path, [rejected(), members(10), envelope({"message_id": 43})])
    assert await client.send("private", 9, "本人通知", temporary_groups=lambda: [10, 11]) == {"message_id": 43}
    assert [a for a, p in calls] == ["send_private_msg", "get_group_member_list", "send_private_msg"]
    assert calls[1][1] == {"group_id": 10, "no_cache": True}
    assert calls[-1][1] == {**calls[0][1], "group_id": 10}


@pytest.mark.parametrize("result", [
    rejected("NERONET_SEND_NO_RESPONSE"), rejected("NERONET_SEND_TRANSPORT_FAILED"),
    rejected("NERONET_SEND_UNCONFIRMED"), rejected("NERONET_SEND_FAILED"),
    {"status": "failed", "retcode": 1500}, {"status": "ok", "retcode": False},
    {"status": "failed", "retcode": 1500, "wording": "NERONET_SEND_REJECTED", "message": "NERONET_SEND_UNCONFIRMED"},
    {}, [], envelope(None), envelope({}), envelope({"message_id": 0}), httpx.ReadTimeout("fixture timeout"),
])
async def test_missing_or_ambiguous_ack_never_retries(tmp_path, result):
    _, client, calls = kit(tmp_path, [result])
    with pytest.raises(SendUncertain):
        await client.send("private", 9, "结果", temporary_groups=lambda: pytest.fail("uncertain lookup"))
    assert len(calls) == 1


@pytest.mark.parametrize("backend,code", [
    ("napcat", "NERONET_SEND_REJECTED"), ("neronet", "NERONET_ACTION_FORBIDDEN"),
    ("neronet", "NERONET_ACTION_DISABLED"),
])
async def test_no_temp_route_on_unsupported_backend_or_acl_denial(tmp_path, backend, code):
    _, client, calls = kit(tmp_path, [rejected(code, 1400)], backend=backend)
    with pytest.raises(SendRejected):
        await client.send("private", 9, "结果", temporary_groups=lambda: pytest.fail("forbidden lookup"))
    assert len(calls) == 1


@pytest.mark.parametrize("roster", [[], [{"group_id": 10, "user_id": 9}],
                                   [{"group_id": 10, "user_id": 8}],
                                   [{"group_id": 11, "user_id": 8}, {"group_id": 11, "user_id": 9}]])
async def test_membership_requires_both_ids_in_same_allowed_group_and_caches_misses(tmp_path, roster):
    _, client, calls = kit(tmp_path, [rejected(), envelope(roster), rejected()])
    for _ in range(2):
        with pytest.raises(SendRejected):
            await client.send("private", 9, "结果", temporary_groups=lambda: [10])
    assert [a for a, p in calls] == ["send_private_msg", "get_group_member_list", "send_private_msg"]


async def test_revocation_during_membership_read_prevents_second_send(tmp_path):
    groups = [10]
    _, client, calls = kit(tmp_path, [rejected(), members(10)],
                           during=lambda action: groups.clear() if action == "get_group_member_list" else None)
    with pytest.raises(SendRejected):
        await client.send("private", 9, "结果", temporary_groups=lambda: groups)
    assert len(calls) == 2


@pytest.mark.parametrize("reply,error", [(rejected("NERONET_TEMP_SESSION_UNKNOWN", 1400), TempSessionUnavailable),
                                         (rejected("NERONET_SEND_UNCONFIRMED"), SendUncertain)])
async def test_temp_refusal_or_missing_ack_never_tries_a_different_group(tmp_path, reply, error):
    _, client, calls = kit(tmp_path, [rejected(), members(10), reply])
    with pytest.raises(error):
        await client.send("private", 9, "结果", temporary_groups=lambda: [10, 11])
    assert len(calls) == 3 and calls[-1][1]["group_id"] == 10


@pytest.mark.parametrize("result,expected", [(envelope({"message_id": 33}), "sent"),
                                           (rejected("NERONET_SEND_NO_RESPONSE"), "uncertain")])
async def test_dispatcher_only_sends_new_eligible_hustrun_text_and_does_not_replay_failure(tmp_path, result, expected):
    from unittest.mock import AsyncMock

    s, client, calls = kit(tmp_path, [rejected(), members(10), result])
    client.ready = AsyncMock(return_value=True)
    db = Database(s.database_path)
    d = Dispatcher(s, db, client)
    with db.transaction() as c:
        c.execute("INSERT INTO hust_users(bot,qq) VALUES(8,9)")
        d.hustrun.notify(c, 9, "job:1:result", "旧通知")
        c.execute("UPDATE outbox SET status='failed',attempts=3,last_error='onebot_rejected'")
        d.hustrun.notify(c, 9, "job:2:result", "新通知")
    await d.tick()
    await Dispatcher(s, db, client).tick()
    with db.transaction() as c:
        rows = c.execute("SELECT status,attempts,last_error FROM outbox ORDER BY id").fetchall()
    assert tuple(rows[0]) == ("failed", 3, "onebot_rejected")
    assert rows[1]["status"] == expected and rows[1]["attempts"] == 1
    assert len(calls) == 3 and all(p["message"][0]["data"]["text"] == "新通知" for a,p in calls if a == "send_private_msg")

@pytest.mark.parametrize("restriction", ["not_allowed", "blacklisted", "expired", "unbound"])
async def test_dispatcher_rechecks_scope_before_a_temp_send(tmp_path, restriction):
    from unittest.mock import AsyncMock

    def revoke_during_discovery(action):
        if action != "get_group_member_list":
            return
        with db.transaction() as c:
            if restriction == "expired":
                c.execute("UPDATE outbox SET expires_at=1")
            elif restriction == "unbound":
                c.execute("UPDATE hust_users SET active=0 WHERE qq=9")

    s, client, calls = kit(tmp_path, [rejected(), members(10)], during=revoke_during_discovery)
    client.ready = AsyncMock(return_value=True)
    db = Database(s.database_path)
    d = Dispatcher(s, db, client)
    with db.transaction() as c:
        c.execute("INSERT INTO hust_users(bot,qq) VALUES(8,9)")
        d.hustrun.notify(c, 9, "job:2:result", "新通知")
    if restriction == "not_allowed":
        db.set_state("access", "groups", [])
    elif restriction == "blacklisted":
        d.blacklist.add(9, 10)
    await d.tick()
    assert sum(action == "send_private_msg" for action, _ in calls) == 1
    assert all(action != "send_group_msg" for action, _ in calls)
    assert sum(action == "get_group_member_list" for action, _ in calls) == (restriction in {"unbound","expired"})
