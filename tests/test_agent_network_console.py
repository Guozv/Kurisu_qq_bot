"""Network control permissions at the real owner web boundary. No outbound traffic."""

import time
from unittest.mock import Mock

import pytest

from packages.core import ai_egress, personal_delivery
from test_admin_management import ORIGIN, client, env as env, login

BASE = "/api/workspace/agent/"
PATH = BASE + "network"


@pytest.fixture
def network(env, monkeypatch):
    personal_delivery.install(env.s, env.db)
    status = dict(
        mode="dedicated",
        verified=True,
        paused=False,
        healthy=True,
        updated_at=time.time(),
        tcp_ms=32.4,
        tls_ms=81.2,
        first_ms=None,
        requests=10,
        successes=9,
        reused=6,
        pending="",
        last_error="",
        endpoint="http://example.invalid:7890",
        session="private-session",
    )
    command = Mock(return_value=status)
    monkeypatch.setattr(ai_egress, "status", lambda db: status)
    monkeypatch.setattr(ai_egress, "command", command)
    return status, command


async def test_network_owner_only_and_no_raw_parameters(env, network):
    info, command = network
    async with client(env) as c:
        assert (await c.get(PATH)).status_code == 401
        action = {"action": "test"}
        assert (await c.post(PATH, headers={"Origin": ORIGIN}, json=action)).status_code == 401
        headers = await login(c)
        assert (await c.post(PATH, headers={"Origin": ORIGIN}, json=action)).status_code == 403
        for data in (
            {},
            {"action": "activate"},
            {"action": ["test"]},
            {"action": "restart\ninvalid"},
            {"action": "test", "host": "example.invalid"},
            {"action": "restart", "args": ["other"]},
        ):
            assert (await c.post(PATH, headers=headers, json=data)).status_code == 422
        old = {"key": "backup", "value": True, "revision": 0}
        assert (await c.post(BASE + "reliability", headers=headers, json=old)).status_code == 409
        result = await c.get(PATH)
        assert result.json() == {k: v for k, v in info.items() if k not in {"endpoint", "session"}}
        env.s.owner_qq = 901
        assert (await c.get(PATH)).status_code == 403
        assert (await c.post(PATH, headers=headers, json=action)).status_code == 403
        command.assert_not_called()


async def test_network_legacy_and_preverification_cannot_activate(env, network):
    status, command = network
    async with client(env) as c:
        headers = await login(c)
        for mode, verified in (("legacy", True), ("legacy", False), ("dedicated", False)):
            status.update(mode=mode, verified=verified)
            assert (await c.get(PATH)).json()["mode"] == mode
            for action in ("test", "restart", "pause", "resume"):
                r = await c.post(PATH, headers=headers, json={"action": action})
                assert r.status_code == 409
        command.assert_not_called()


async def test_network_dispatch_and_conflict_responses_hide_private_details(env, network):
    status, command = network
    async with client(env) as c:
        headers = await login(c)
        for action in ("test", "restart", "pause", "resume"):
            status.update(paused=action == "resume")
            result = await c.post(PATH, headers=headers, json={"action": action})
            assert result.is_success
            command.assert_called_once_with(env.db, action)
            command.reset_mock()
            assert "example.invalid" not in result.text and "private-session" not in result.text
        command.side_effect = ValueError("private-session")
        result = await c.post(PATH, headers=headers, json={"action": "restart"})
        assert result.status_code == 409 and "private-session" not in result.text
