"""A freshly reauthenticated QQ can recover its WS without reentering QR mode."""
import asyncio
import json
import signal
import time

import httpx
import pytest

from packages.core.config import Settings
from packages.core.db import Database
from services.qq_supervisor import __main__ as runtime
from services.qq_supervisor.controller import RecoveryController
from services.qq_supervisor.models import Probe
from services.qq_supervisor.probes import CommandResult, HostProbe


class Mail:
    def __init__(self, *args, **kwargs):
        self.queued = {}
        self.sends = 0

    def enqueue(self, incident_id, kind, body):
        self.queued.setdefault((incident_id, kind), body)

    def status(self):
        return {"configured": False, "config_status": "unconfigured", "status": "unconfigured"}

    async def tick(self):
        self.sends += 1


async def test_real_host_probe_releases_reauth_latch_then_only_recovers_qqbot(tmp_path):
    clock = [1_800_000_000.0]
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", bot_qq=800, owner_qq=900)
    db = Database(settings.database_path)
    (tmp_path / ".env").write_text("NAPCAT_WEBUI_TOKEN=synthetic-token\n")
    webui = {"isLogin": False, "coreReady": False, "loginPhase": "waiting_qrcode",
             "loginError": "你的账号当前登录已失效，请重新登录。"}
    onebot = {"ready": False, "status": "onebot_unreachable", "reason": "onebot_connection_failed"}
    restarts = []

    async def docker(args, *, timeout):
        if "ps" in args:
            return CommandResult(0, json.dumps([
                {"Service": "napcat", "State": "running", "ID": "a" * 64},
                {"Service": "qqbot", "State": "running", "ID": "b" * 64, "Health": "healthy"},
            ]))
        if "restart" in args:
            restarts.append(args[-1])
            return CommandResult(0)
        if args[:2] == ["docker", "inspect"]:
            return CommandResult(0, "2026-01-01T00:00:00Z 0 false")
        if "logs" in args:
            return CommandResult(0, "")
        if args[:2] == ["docker", "exec"]:
            return CommandResult(1)
        if "exec" in args:
            return CommandResult(0, json.dumps(onebot))
        raise AssertionError(f"Unexpected test command {args}")

    def respond(request):
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"code": 0, "data": {"Credential": "synthetic-bearer"}})
        assert request.url.path == "/api/QQLogin/CheckLoginStatus"
        return httpx.Response(200, json={"code": 0, "data": webui})

    adapter = HostProbe(tmp_path, db, settings, runner=docker,
                        transport=httpx.MockTransport(respond), clock=lambda: clock[0])
    mail = Mail()
    controller = RecoveryController(db, adapter, mail, clock=lambda: clock[0])

    async def step(offset):
        clock[0] = 1_800_000_000 + offset
        state = await controller.tick()
        await asyncio.sleep(0)
        return state

    for offset in (0, 15, 30):
        result = await step(offset)
    assert result["status"] == "reauth_required" and restarts == []

    # User authenticates successfully; its reverse WS has not reconnected yet.
    webui.update(isLogin=True, coreReady=True, loginPhase="ready", loginError="")
    onebot.update(ready=False, status="transport_stale", reason="onebot_disconnected")
    result = await step(90)
    assert result["status"] == "transport_down"
    assert not db.get_state("qq_supervisor", "engine").get("reauth_latched")
    assert restarts == []
    await step(179)
    assert restarts == []
    await step(180)
    assert controller.action_task is not None
    await asyncio.wait_for(controller.action_task, timeout=1)
    assert restarts == ["qqbot"]

    db.set_state("diagnostics", "last_transport_event", {"at": clock[0]})
    onebot.update(ready=True, status="online", reason="qq_online")
    result = await step(195)
    assert result["status"] == "online" and restarts == ["qqbot"]
    assert {kind for _, kind in mail.queued} == {"reauth_required", "offline", "recovered"}
    await controller.close()


def test_runtime_lock_is_exclusive_and_can_be_reacquired_after_release(tmp_path):
    first = runtime.acquire_lock(tmp_path)
    try:
        with pytest.raises(RuntimeError):
            runtime.acquire_lock(tmp_path)
    finally:
        first.close()
    runtime.acquire_lock(tmp_path).close()


def test_observation_report_never_counts_long_unobserved_gaps_as_uptime(tmp_path):
    db = Database(tmp_path / "bot.sqlite3")
    RecoveryController(db, None, Mail())
    now = 1_800_000_000.0
    with db.transaction() as conn:
        for at, kind in ((now - 172799, "online"), (now - 30, "online"), (now - 15, "unknown")):
            conn.execute("INSERT INTO qq_observations(at,kind,reason,details) VALUES(?,?,?,?)",
                         (at, kind, "synthetic", "{}"))
    report = runtime.observation_report(db, now=now)
    assert report["online_seconds"] == 45
    assert report["observed_seconds"] == 60
    assert report["unknown_seconds"] == 172740
    assert report["observation_window_covered"] is False


@pytest.mark.parametrize("once", [True, False])
async def test_runtime_diagnostic_modes_never_restart_or_send_mail_and_release_lock(tmp_path, monkeypatch, once):
    from services.qq_supervisor import mail as mail_module
    from services.qq_supervisor import probes as probes_module

    settings = Settings(_env_file=None, data_dir=tmp_path / "data", bot_qq=800, owner_qq=900)
    db = Database(settings.database_path)
    db.set_state("qq_supervisor", "engine", {"failures": 3, "first_failure_at": time.time() - 180,
                                              "recoveries": {}, "observation_started_at": time.time()})
    handlers, restarts, instances = {}, [], []
    monkeypatch.setattr(runtime, "Settings", lambda: settings)
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda sig, callback: handlers.update({sig: callback}))

    class Adapter:
        def __init__(self, *args):
            pass

        async def sample(self):
            if not once:
                handlers[signal.SIGTERM]()
            return Probe("core_unhealthy", "napcat_not_running")

        async def restart(self, service):
            restarts.append(service)
            return True

    class FakeMail(Mail):
        def __init__(self, *args, **kwargs):
            super().__init__()
            instances.append(self)

    monkeypatch.setattr(probes_module, "HostProbe", Adapter)
    monkeypatch.setattr(mail_module, "MailDispatcher", FakeMail)
    await runtime.run(tmp_path, once=once, observe_only=not once)
    assert restarts == [] and all(instance.sends == 0 for instance in instances)
    assert db.get_state("qq_supervisor", "engine")["recoveries"] == {}
    runtime.acquire_lock(tmp_path).close()


async def test_signal_during_probe_cannot_schedule_a_new_recovery(tmp_path, monkeypatch):
    from services.qq_supervisor import mail as mail_module
    from services.qq_supervisor import probes as probes_module

    settings = Settings(_env_file=None, data_dir=tmp_path / "data", bot_qq=800, owner_qq=900)
    db = Database(settings.database_path)
    db.set_state("qq_supervisor", "engine", {"failures": 3, "first_failure_at": time.time() - 180,
                                              "recoveries": {}, "observation_started_at": time.time()})
    handlers, restarts = {}, []
    monkeypatch.setattr(runtime, "Settings", lambda: settings)
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda sig, callback: handlers.update({sig: callback}))

    class Adapter:
        def __init__(self, *args):
            pass

        async def sample(self):
            handlers[signal.SIGTERM]()
            return Probe("core_unhealthy", "napcat_not_running")

        async def restart(self, service):
            restarts.append(service)
            return True

    monkeypatch.setattr(probes_module, "HostProbe", Adapter)
    monkeypatch.setattr(mail_module, "MailDispatcher", Mail)
    await asyncio.wait_for(runtime.run(tmp_path), timeout=1)
    assert restarts == []
    assert db.get_state("qq_supervisor", "engine")["recoveries"] == {}


async def test_shutdown_holds_singleton_until_active_mail_submission_finishes(tmp_path, monkeypatch):
    from services.qq_supervisor import mail as mail_module
    from services.qq_supervisor import probes as probes_module

    settings = Settings(_env_file=None, data_dir=tmp_path / "data", bot_qq=800, owner_qq=900)
    handlers = {}
    mail_started, release_mail = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(runtime, "Settings", lambda: settings)
    monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", lambda sig, callback: handlers.update({sig: callback}))

    class Adapter:
        def __init__(self, *args):
            pass

        async def sample(self):
            return Probe("online", "qq_online")

        async def restart(self, service):
            pytest.fail("online QQ must not be restarted")

    class ActiveMail(Mail):
        async def tick(self):
            mail_started.set()
            await release_mail.wait()
            return "sent"

    monkeypatch.setattr(probes_module, "HostProbe", Adapter)
    monkeypatch.setattr(mail_module, "MailDispatcher", ActiveMail)
    task = asyncio.create_task(runtime.run(tmp_path))
    try:
        await asyncio.wait_for(mail_started.wait(), timeout=1)
        handlers[signal.SIGTERM]()
        await asyncio.sleep(0)
        assert not task.done()
        with pytest.raises(RuntimeError):
            runtime.acquire_lock(tmp_path)
        release_mail.set()
        await asyncio.wait_for(task, timeout=1)
        runtime.acquire_lock(tmp_path).close()
    finally:
        release_mail.set()
        if not task.done():
            await asyncio.wait_for(task, timeout=1)


async def test_maintenance_registered_after_scheduling_blocks_queued_real_restart(tmp_path):
    clock = [1_800_000_000.0]
    settings = Settings(_env_file=None, data_dir=tmp_path / "data", bot_qq=800, owner_qq=900)
    db = Database(settings.database_path)
    db.set_state("qq_supervisor", "engine", {"failures": 3, "first_failure_at": clock[0] - 180,
                                              "recoveries": {}, "observation_started_at": clock[0]})
    commands = []

    async def docker(args, *, timeout):
        commands.append(args)
        return CommandResult(0)

    adapter = HostProbe(tmp_path, db, settings, runner=docker, clock=lambda: clock[0])

    async def failed_core():
        return Probe("core_unhealthy", "napcat_not_running")

    adapter.sample = failed_core
    controller = RecoveryController(db, adapter, Mail(), clock=lambda: clock[0])
    await controller.tick()
    assert controller.action_task is not None
    # The deployment lease starts before the newly queued task gets CPU time.
    db.set_state("qq_supervisor", "maintenance", {"until": clock[0] + 300, "reason": "deployment"})
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert commands == []
    await controller.close()
