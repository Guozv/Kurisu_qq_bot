"""QQ readiness distinguishes account, API reachability and current transport."""
import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from websockets.asyncio.client import connect

from apps.qqbot.router import Router
from packages.core.config import Settings
from packages.core.db import Database
from packages.core import qq_probe


def setup_probe(tmp_path, monkeypatch, *, account=800, online=True, age=2, connected=None, error=None):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
                        onebot_access_token="secret-probe-token")
    db = Database(settings.database_path)
    if age is not None:
        db.set_state("diagnostics", "last_transport_event", {"at": time.time() - age})
    if connected is not None:
        db.set_state("diagnostics", "onebot_connection", {"connected": connected, "at": time.time()})

    class FakeClient:
        calls = []
        def __init__(self, settings):
            self.settings = settings

        async def call(self, action, params):
            self.calls.append((action, params))
            if error:
                raise error
            if action == "get_stranger_info":
                return {"user_id": self.settings.owner_qq}
            return {"user_id": account} if action == "get_login_info" else {"online": online}

    monkeypatch.setattr(qq_probe, "NapCatClient", FakeClient)
    return settings, db


async def test_qq_readiness_requires_matching_online_account_and_fresh_transport(tmp_path, monkeypatch):
    settings, db = setup_probe(tmp_path, monkeypatch)
    result = await qq_probe.probe(settings, db)
    assert result["ready"] is True and result["status"] == "online"
    assert 0 <= result["heartbeat_age_seconds"] < 5
    assert "secret-probe-token" not in json.dumps(result)


@pytest.mark.parametrize("overrides,status,reason", [
    ({"account": 801}, "wrong_account", "unexpected_qq_account"),
    ({"online": False}, "onebot_unreachable", "qq_offline"),
    ({"age": None}, "transport_stale", "qq_transport_not_observed"),
    ({"age": 100}, "transport_stale", "qq_transport_stale"),
    ({"age": 0, "connected": False}, "transport_stale", "onebot_disconnected"),
    ({"error": httpx.ConnectError("private-response-secret")}, "onebot_unreachable", "onebot_connection_failed"),
])
async def test_readiness_reports_safe_specific_failure(tmp_path, monkeypatch, overrides, status, reason):
    settings, db = setup_probe(tmp_path, monkeypatch, **overrides)
    result = await qq_probe.probe(settings, db)
    assert result["ready"] is False and result["status"] == status and result["reason"] == reason
    assert "private-response-secret" not in json.dumps(result)


async def test_probe_deadline_applies_to_both_onebot_calls(tmp_path, monkeypatch):
    settings, db = setup_probe(tmp_path, monkeypatch)

    class SlowClient:
        def __init__(self, settings):
            pass

        async def call(self, action, params):
            await asyncio.sleep(0.03)
            return {"user_id": 800} if action == "get_login_info" else {"online": True}

    monkeypatch.setattr(qq_probe, "NapCatClient", SlowClient)
    monkeypatch.setattr(qq_probe, "PROBE_TIMEOUT_SECONDS", 0.05)
    result = await qq_probe.probe(settings, db)
    assert result["reason"] == "onebot_timeout"


async def test_probe_missing_configuration_does_not_contact_qq(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    monkeypatch.setattr(qq_probe, "NapCatClient", lambda settings: pytest.fail("unexpected QQ request"))
    result = await qq_probe.probe(settings, Database(settings.database_path))
    assert result["status"] == "not_configured"


def test_probe_cli_uses_json_and_exit_zero_for_unavailable_qq(tmp_path):
    env = {**os.environ, "DATA_DIR": str(tmp_path), "BOT_QQ": "0", "ONEBOT_ACCESS_TOKEN": "",
           "NAPCAT_HTTP_URL": "http://127.0.0.1:9"}
    run = subprocess.run([sys.executable, "-m", "packages.core.qq_probe"], env=env,
                         cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=10)
    assert run.returncode == 0 and run.stderr == ""
    assert json.loads(run.stdout)["status"] == "not_configured"


def test_status_reports_missing_mail_and_selects_only_safe_supervisor_fields(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    db = Database(settings.database_path)
    router = Router(settings, db, llm=SimpleNamespace())
    assert "QQ 监管：未运行" in router.status()
    assert "邮件告警：未配置" in router.status()
    db.set_state("qq_supervisor", "status", {
        "status": "reauth_required", "reason": "session_revoked", "since": time.time() - 50,
        "last_recovered_at": time.time() - 500, "mail_status": {"status": "unconfigured", "password": "hidden"},
        "recovery_counts": {"qqbot": 1, "napcat": 0, "password": "hidden"}, "secret": "hidden",
    })
    result = router.status()
    assert "需要重新扫码" in result and "qqbot=1" in result
    safe = qq_probe.supervisor_status(db)
    assert "hidden" not in json.dumps(safe)
    assert "hidden" not in result


async def test_nonebot_liveness_and_readiness_register_current_ws_connection(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {**os.environ, "BOT_BIND_HOST": "127.0.0.1", "BOT_PORT": str(port), "BOT_QQ": "100",
           "OWNER_QQ": "200", "DATA_DIR": str(tmp_path), "ONEBOT_ACCESS_TOKEN": "test-ws-token",
           "NAPCAT_HTTP_URL": "http://127.0.0.1:9", "LLM_BASE_URL": "", "LLM_MODEL": ""}
    process = subprocess.Popen([sys.executable, "-m", "apps.qqbot"],
                               cwd=Path(__file__).resolve().parents[1], env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    db = Database(tmp_path / "bot.sqlite3")
    try:
        async with httpx.AsyncClient() as client:
            for _ in range(100):
                if process.poll() is not None:
                    pytest.fail("NoneBot startup failed")
                try:
                    health = await client.get(f"http://127.0.0.1:{port}/healthz", timeout=0.2)
                    if health.status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.03)
            else:
                pytest.fail("NoneBot did not start")
            assert health.json()["status"] == "running"
            readiness = await client.get(f"http://127.0.0.1:{port}/readyz", timeout=6)
            assert readiness.status_code == 503 and readiness.json()["ready"] is False
            assert db.get_state("diagnostics", "onebot_connection")["connected"] is False
            url = f"ws://127.0.0.1:{port}/onebot/v11/ws"
            async with connect(url, additional_headers={"X-Self-ID": "100", "Authorization": "Bearer test-ws-token"}):
                for _ in range(100):
                    if db.get_state("diagnostics", "onebot_connection", {}).get("connected") is True:
                        break
                    await asyncio.sleep(0.01)
                else:
                    pytest.fail("Current bot connection was not recorded")
            for _ in range(100):
                if db.get_state("diagnostics", "onebot_connection", {}).get("connected") is False:
                    break
                await asyncio.sleep(0.01)
            else:
                pytest.fail("Bot disconnection was not recorded")
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
