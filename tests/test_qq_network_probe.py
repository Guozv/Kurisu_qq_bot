"""Local heartbeats and cached account flags must not mask a dead QQ network."""
import asyncio
import json
import time

import httpx
import pytest

from packages.core import qq_probe
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import SendRejected
from packages.core.qq_diagnostics import observe_event
from nonebot.adapters.onebot.v11 import HeartbeatMetaEvent, PrivateMessageEvent


def setup(tmp_path, monkeypatch, behavior=None):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
                        onebot_access_token="NETWORK-SECRET")
    db = Database(settings.database_path)
    db.set_state("diagnostics", "last_transport_event", {"at": time.time()})
    db.set_state("diagnostics", "onebot_connection", {"connected": True, "at": time.time() - 100})
    calls = []

    class Client:
        def __init__(self, settings):
            self.settings = settings

        async def call(self, action, params):
            if action == "get_login_info":
                return {"user_id": self.settings.bot_qq}
            if action == "get_status":
                return {"online": True, "good": True}
            assert action == "get_stranger_info"
            assert params == {"user_id": self.settings.owner_qq or self.settings.bot_qq, "no_cache": True}
            calls.append(params)
            if isinstance(behavior, Exception):
                raise behavior
            if callable(behavior):
                return await behavior()
            return {"user_id": params["user_id"]} if behavior is None else behavior

    monkeypatch.setattr(qq_probe, "NapCatClient", Client)
    return settings, db, calls


async def test_good_status_and_heartbeats_do_not_hide_real_network_timeout(tmp_path, monkeypatch):
    settings, db, calls = setup(tmp_path, monkeypatch, httpx.ReadTimeout("NETWORK-SECRET"))
    result = await qq_probe.probe(settings, db)
    assert not result["ready"] and result["status"] == "network_unresponsive"
    assert result["reason"] == "qq_network_timeout" and len(calls) == 1
    assert "NETWORK-SECRET" not in json.dumps(result) + json.dumps(db.get_state("diagnostics", "qq_network_probe"))


async def test_idle_qq_is_healthy_when_real_read_only_query_succeeds_and_is_cached(tmp_path, monkeypatch):
    settings, db, calls = setup(tmp_path, monkeypatch)
    assert (await qq_probe.probe(settings, db))["ready"]
    assert (await qq_probe.probe(settings, db))["ready"]
    assert len(calls) == 1
    assert set(db.get_state("diagnostics", "qq_network_probe")) == {
        "bot_id", "target_id", "connection_at", "at", "outcome",
    }


async def test_real_new_incoming_message_proves_network_without_extra_queries(tmp_path, monkeypatch):
    settings, db, calls = setup(tmp_path, monkeypatch, TimeoutError())
    db.set_state("diagnostics", "last_message_event", {"bot_id": 800, "at": time.time()})
    assert (await qq_probe.probe(settings, db))["ready"] and not calls


@pytest.mark.parametrize("message", [{"bot_id": 801, "at": 0}, {"bot_id": 800, "at": 0}])
async def test_old_or_wrong_bot_messages_do_not_hide_network_failure(tmp_path, monkeypatch, message):
    settings, db, calls = setup(tmp_path, monkeypatch, TimeoutError())
    db.set_state("diagnostics", "last_message_event", message)
    assert (await qq_probe.probe(settings, db))["status"] == "network_unresponsive"
    assert len(calls) == 1


@pytest.mark.parametrize("failure", [SendRejected("NETWORK-SECRET"), {"user_id": 901}, None])
async def test_unsupported_or_unexpected_query_result_is_unverified_not_a_restart_signal(tmp_path, monkeypatch, failure):
    if failure is None:
        failure = {"unexpected": "NETWORK-SECRET"}
    settings, db, _ = setup(tmp_path, monkeypatch, failure)
    result = await qq_probe.probe(settings, db)
    assert not result["ready"] and result["status"] == "network_unverified"
    assert "NETWORK-SECRET" not in json.dumps(result) + json.dumps(db.get_state("diagnostics", "qq_network_probe"))


async def test_reconnecting_onebot_invalidates_old_network_success(tmp_path, monkeypatch):
    settings, db, calls = setup(tmp_path, monkeypatch)
    assert (await qq_probe.probe(settings, db))["ready"]
    db.set_state("diagnostics", "onebot_connection", {"connected": True, "at": time.time()})
    assert (await qq_probe.probe(settings, db))["ready"]
    assert len(calls) == 2


async def test_failed_query_is_rechecked_after_short_cache_not_counted_forever(tmp_path, monkeypatch):
    settings, db, calls = setup(tmp_path, monkeypatch, TimeoutError())
    assert not (await qq_probe.probe(settings, db))["ready"]
    assert not (await qq_probe.probe(settings, db))["ready"]
    assert len(calls) == 1
    cache = db.get_state("diagnostics", "qq_network_probe")
    cache["at"] -= 11
    db.set_state("diagnostics", "qq_network_probe", cache)
    assert not (await qq_probe.probe(settings, db))["ready"] and len(calls) == 2


async def test_network_probe_has_its_own_short_deadline(tmp_path, monkeypatch):
    async def slow():
        await asyncio.sleep(1)
    settings, db, _ = setup(tmp_path, monkeypatch, slow)
    monkeypatch.setattr(qq_probe, "NETWORK_TIMEOUT_SECONDS", .01)
    result = await asyncio.wait_for(qq_probe.probe(settings, db), timeout=.5)
    assert result["status"] == "network_unresponsive"


async def test_concurrent_probes_share_one_network_query_and_do_not_claim_unverified_online(tmp_path, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    async def wait():
        started.set()
        await release.wait()
        return {"user_id": 900}
    settings, db, calls = setup(tmp_path, monkeypatch, wait)
    first = asyncio.create_task(qq_probe.probe(settings, db))
    await started.wait()
    second = await qq_probe.probe(settings, db)
    assert second["status"] == "network_unverified" and second["reason"] == "qq_network_check_pending"
    assert len(calls) == 1
    release.set()
    assert (await first)["ready"]
    assert (await qq_probe.probe(settings, db))["ready"] and len(calls) == 1


def test_only_actual_incoming_messages_update_business_evidence(tmp_path, monkeypatch):
    settings, db, _ = setup(tmp_path, monkeypatch)
    heartbeat = HeartbeatMetaEvent(time=int(time.time()), self_id=800, post_type="meta_event",
                                   meta_event_type="heartbeat", status={"online": True, "good": True}, interval=30000)
    observe_event(db, settings, heartbeat)
    assert db.get_state("diagnostics", "last_message_event") is None
    message = PrivateMessageEvent(time=int(time.time()), self_id=800, post_type="message", message_type="private",
                                  sub_type="friend", user_id=900, message_id=1, font=0,
                                  message=[{"type": "text", "data": {"text": "PRIVATE-BODY"}}],
                                  raw_message="PRIVATE-BODY", sender={"user_id": 900, "nickname": "PRIVATE-NAME"})
    observe_event(db, settings, message)
    evidence = db.get_state("diagnostics", "last_message_event")
    assert set(evidence) == {"at", "event_class", "post_type", "bot_id"}
    assert evidence["bot_id"] == 800 and evidence["post_type"] == "message"
    assert "PRIVATE" not in json.dumps(evidence)
    observe_event(db, settings, heartbeat)
    assert db.get_state("diagnostics", "last_message_event") == evidence
