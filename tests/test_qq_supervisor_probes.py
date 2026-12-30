"""Host probes classify observations without leaking payloads or changing login."""
import json
import asyncio
import fcntl
import os
from dataclasses import asdict
from datetime import datetime, timezone

import httpx
import pytest

from packages.core.config import Settings
from packages.core.db import Database
from services.qq_supervisor.probes import CommandResult, HostProbe, system_login_event


NOW = 1_800_000_000
CID = "a" * 64


def log_line(text, *, at=NOW - 120, level="error"):
    stamp = datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z")
    return f"{stamp} 01-15 08:00:00 [{level}] secret-bot-name | {text}"


class FakeDocker:
    def __init__(self):
        self.calls = []
        self.services = [
            {"Service": "napcat", "State": "running", "ID": CID, "Health": ""},
            {"Service": "qqbot", "State": "running", "ID": "b" * 64, "Health": "healthy"},
        ]
        self.onebot = {"ready": True, "status": "online", "reason": "qq_online"}
        self.logs = ""
        self.ps_error = False
        self.ps_output = None
        self.restart_code = 0
        self.lifecycle = f"{datetime.fromtimestamp(NOW - 1000, timezone.utc).isoformat()} 0 false"

    async def __call__(self, args, *, timeout):
        self.calls.append((args, timeout))
        if "ps" in args:
            if self.ps_error:
                return CommandResult(1, stderr="do not leak this error body")
            return CommandResult(0, self.ps_output if self.ps_output is not None else json.dumps(self.services))
        if args[:2] == ["docker", "exec"]:
            if args[-1] == "/app/napcat/napcat.mjs":
                return CommandResult(0, 'const marker = typeof build < "u" && "4.18.42" || "1.0.0-dev";')
            if args[-1] == "/opt/QQ/resources/app/package.json":
                return CommandResult(0, json.dumps({"version": "3.2.34-53644"}))
        if args[:2] == ["docker", "inspect"]:
            assert args[2] == "--format"
            return CommandResult(0, self.lifecycle)
        if "exec" in args:
            return CommandResult(0, json.dumps(self.onebot)) if self.onebot else CommandResult(1, "raw secret output")
        if "logs" in args:
            return CommandResult(0, self.logs)
        if "restart" in args:
            return CommandResult(self.restart_code)
        raise AssertionError(f"Unexpected subprocess: {args}")


def make_probe(tmp_path, *, heartbeat=NOW - 5, status=None, http_code=200):
    (tmp_path / ".env").write_text("NAPCAT_WEBUI_TOKEN=secret-webui-token\n", encoding="utf-8")
    db = Database(tmp_path / "bot.sqlite3")
    if heartbeat is not None:
        db.set_state("diagnostics", "last_transport_event", {"at": heartbeat})
    docker = FakeDocker()
    requests = []
    state = status or {"isLogin": True, "isOffline": False, "loginPhase": "ready", "coreReady": True}

    def respond(request):
        requests.append(request)
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"code": 0, "data": {"Credential": "secret-bearer-token"}})
        assert request.url.path == "/api/QQLogin/CheckLoginStatus"
        return httpx.Response(http_code, json={"code": 0, "data": state})

    settings = Settings(_env_file=None, bot_qq=800, owner_qq=900)
    probe = HostProbe(tmp_path, db, settings, runner=docker, transport=httpx.MockTransport(respond), clock=lambda: NOW)
    return probe, docker, db, requests, state


async def test_actual_online_ignores_old_kicked_logs_and_keeps_secrets_out(tmp_path):
    probe, docker, _, requests, _ = make_probe(tmp_path)
    docker.logs = log_line("[KickedOffLine] [下线通知] 你的账号当前登录已失效，请重新登录。")
    result = await probe.sample()
    assert result.kind == "online" and result.reason == "qq_online"
    assert not any("logs" in command for command, _ in docker.calls)
    assert {request.url.path for request in requests} == {"/api/auth/login", "/api/QQLogin/CheckLoginStatus"}
    serialized = json.dumps(asdict(result), ensure_ascii=False)
    assert all(secret not in serialized for secret in ("secret-webui-token", "secret-bearer-token", "secret-bot-name"))


async def test_onebot_online_is_authoritative_while_webui_is_unreachable(tmp_path):
    probe, _, _, _, _ = make_probe(tmp_path, http_code=503)
    result = await probe.sample()
    assert result.kind == "online"
    assert result.details["webui_available"] is False


@pytest.mark.parametrize("heartbeat", [None, NOW - 91])
async def test_onebot_online_still_requires_recent_transport_event(tmp_path, heartbeat):
    probe, _, _, _, _ = make_probe(tmp_path, heartbeat=heartbeat)
    result = await probe.sample()
    assert result.kind == "transport_down" and result.reason == "heartbeat_stale"


async def test_account_mismatch_never_counts_as_online(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path)
    docker.onebot = {"ready": False, "status": "wrong_account"}
    result = await probe.sample()
    assert result.kind == "wrong_account" and result.reason == "account_mismatch"


async def test_cached_online_webui_cannot_override_dead_business_network(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path)
    docker.onebot = {"ready": False, "status": "network_unresponsive", "reason": "qq_network_timeout"}
    result = await probe.sample()
    assert result.kind == "core_unhealthy" and result.reason == "qq_network_timeout"
    assert result.details["napcat_running"] is True
    assert result.details["qq_native_login"] is True
    assert result.details["login_phase"] == "ready"
    assert result.details["onebot_status"] == "network_unresponsive"


async def test_rejected_business_probe_remains_unknown_and_does_not_request_restart(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path)
    docker.onebot = {"ready": False, "status": "network_unverified", "reason": "qq_network_unverified"}
    result = await probe.sample()
    assert result.kind == "unknown" and result.reason == "qq_network_unverified"
    assert not any("restart" in command for command, _ in docker.calls)


@pytest.mark.parametrize("phase", ["reconnecting", "initializing", "qrcode_scanned", "quick_login"])
async def test_native_recovery_is_not_misclassified_as_core_crash(tmp_path, phase):
    probe, docker, _, _, _ = make_probe(tmp_path, status={
        "isLogin": False, "coreReady": False, "loginPhase": phase,
        "loginError": "你的账号当前登录已失效，请重新登录。",
    })
    docker.onebot = {"ready": False, "status": "onebot_unreachable"}
    result = await probe.sample()
    assert result.kind == "reconnecting"
    assert not any("restart" in args for args, _ in docker.calls)


@pytest.mark.parametrize("message,reason", [
    ("你的账号当前登录已失效，请重新登录。", "session_invalidated"),
    ("快速登录失败，错误码: 5", "quick_login_rejected"),
])
async def test_explicit_credential_rejection_is_safe_reauth_state(tmp_path, message, reason):
    probe, docker, _, _, _ = make_probe(tmp_path, status={
        "isLogin": False, "coreReady": False, "loginPhase": "waiting_qrcode",
        "loginError": message + " secret-token https://private.example/secret",
        "qrcodeurl": "https://qq.example/secret-qr",
    })
    docker.onebot = None
    result = await probe.sample()
    assert result.kind == "reauth_required" and result.reason == reason
    encoded = json.dumps(asdict(result))
    assert "secret" not in encoded and "https" not in encoded


async def test_routine_qr_expiry_is_not_a_session_revocation(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path, status={
        "isLogin": False, "coreReady": False, "loginPhase": "waiting_qrcode", "loginError": "二维码已过期，请刷新",
    })
    docker.onebot = None
    docker.logs = log_line("[Core] [Login] Login Error,ErrType: 1 ErrCode:3")
    result = await probe.sample()
    assert result.kind == "unknown" and result.reason == "login_state_unknown"


async def test_system_kick_survives_qr_error_overwrite_without_retaining_its_text(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path, heartbeat=NOW - 150, status={
        "isLogin": False, "coreReady": False, "loginPhase": "waiting_qrcode", "loginError": "二维码已过期，请刷新",
    })
    docker.onebot = None
    docker.logs = log_line("[KickedOffLine] [下线通知] 你的账号当前登录已失效，请重新登录。")
    result = await probe.sample()
    assert result.kind == "reauth_required"
    assert result.source_at == NOW - 120
    assert "下线通知" not in json.dumps(asdict(result), ensure_ascii=False)


async def test_recent_system_kick_allows_native_recovery_grace(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path, heartbeat=NOW - 90, status={
        "isLogin": False, "coreReady": False, "loginPhase": "waiting_qrcode",
    })
    docker.onebot = None
    docker.logs = log_line("[KickedOffLine] [下线通知] 你的账号当前登录已失效，请重新登录。", at=NOW - 20)
    result = await probe.sample()
    assert result.kind == "reconnecting"
    assert result.details["login_failure_reason"] == "session_invalidated"
    assert result.source_at == NOW - 20


async def test_recent_kick_survives_log_rotation_and_qr_refresh_until_online(tmp_path):
    probe, docker, db, _, state = make_probe(tmp_path, heartbeat=NOW - 90, status={
        "isLogin": False, "coreReady": False, "loginPhase": "reconnecting",
    })
    docker.onebot = None
    docker.logs = log_line("[KickedOffLine] [下线通知] 你的账号当前登录已失效，请重新登录。", at=NOW - 20)
    first = await probe.sample()
    assert first.kind == "reconnecting" and first.source_at == NOW - 20
    docker.logs = ""
    state.update(loginPhase="waiting_qrcode", loginError="二维码已过期，请刷新")
    probe.clock = lambda: NOW + 100
    second = await probe.sample()
    assert second.kind == "reauth_required"
    assert second.details["login_failure_reason"] == "session_invalidated"
    assert second.source_at == NOW - 20
    state.update(isLogin=True, coreReady=True, loginPhase="ready", loginError="")
    docker.onebot = {"ready": True, "status": "online"}
    db.set_state("diagnostics", "last_transport_event", {"at": NOW + 100})
    assert (await probe.sample()).kind == "online"
    assert probe._login_failure is None


async def test_native_reconnect_remembers_explicit_error_even_after_it_is_cleared(tmp_path):
    probe, docker, _, _, state = make_probe(tmp_path, status={
        "isLogin": False, "coreReady": False, "loginPhase": "reconnecting",
        "loginError": "你的用户身份已失效，请重新登录。",
    })
    docker.onebot = None
    first = await probe.sample()
    assert first.kind == "reconnecting"
    assert first.source_at == NOW
    assert first.details["login_failure_reason"] == "session_invalidated"
    state.update(loginPhase="waiting_qrcode", loginError="")
    probe.clock = lambda: NOW + 100
    assert (await probe.sample()).kind == "reauth_required"


async def test_verified_qq_online_but_transport_stale_clears_old_authorization_failure(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path, status={
        "isLogin": False, "coreReady": False, "loginPhase": "waiting_qrcode",
        "loginError": "你的用户身份已失效，请重新登录。",
    })
    probe._login_failure = {"reason": "session_invalidated", "at": NOW - 120}
    docker.onebot = {"ready": False, "status": "transport_stale"}
    result = await probe.sample()
    assert result.kind == "transport_down"
    assert result.details["account_matches"] is True and result.details["onebot_online"] is True
    assert probe._login_failure is None


async def test_old_kick_is_not_reintroduced_after_auth_recovers_before_websocket(tmp_path):
    probe, docker, _, _, state = make_probe(tmp_path, heartbeat=NOW - 150, status={
        "isLogin": False, "coreReady": False, "loginPhase": "waiting_qrcode",
    })
    docker.onebot = None
    docker.logs = log_line("[KickedOffLine] [下线通知] 你的账号当前登录已失效，请重新登录。", at=NOW - 120)
    assert (await probe.sample()).kind == "reauth_required"
    docker.onebot = {"ready": False, "status": "transport_stale"}
    probe.clock = lambda: NOW + 10
    assert (await probe.sample()).kind == "transport_down"
    docker.onebot = None
    probe.clock = lambda: NOW + 20
    state["loginError"] = ""
    assert (await probe.sample()).kind == "unknown"
    assert probe._login_failure is None


async def test_persisted_partial_auth_recovery_watermark_filters_old_kick_after_restart(tmp_path):
    probe, docker, db, _, _ = make_probe(tmp_path, heartbeat=NOW - 500, status={
        "isLogin": False, "coreReady": False, "loginPhase": "waiting_qrcode",
    })
    db.set_state("qq_supervisor", "engine", {"last_online_at": NOW - 1000, "last_authenticated_at": NOW - 30})
    docker.onebot = None
    docker.logs = log_line("[KickedOffLine] [下线通知] 你的账号当前登录已失效，请重新登录。", at=NOW - 100)
    assert (await probe.sample()).kind == "unknown"


async def test_static_runtime_versions_are_read_once_for_each_container_id(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path)
    first = await probe.sample()
    second = await probe.sample()
    assert first.details["napcat_version"] == "4.18.42"
    assert first.details["qq_version"] == "3.2.34-53644"
    assert second.details["napcat_version"] == "4.18.42"
    reads = [args for args, _ in docker.calls if args[:2] == ["docker", "exec"]]
    assert len(reads) == 2
    docker.services[0]["ID"] = "c" * 64
    assert (await probe.sample()).details["napcat_version"] == "4.18.42"
    reads = [args for args, _ in docker.calls if args[:2] == ["docker", "exec"]]
    assert len(reads) == 4


async def test_lifecycle_refreshes_after_online_to_failure_transition(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path)
    first = await probe.sample()
    assert first.details["napcat_started_at"] == NOW - 1000
    assert first.details["napcat_restart_count"] == 0
    assert first.details["napcat_oom_killed"] is False
    docker.lifecycle = f"{datetime.fromtimestamp(NOW + 5, timezone.utc).isoformat()} 1 true"

    probe.clock = lambda: NOW + 10
    assert (await probe.sample()).details["napcat_restart_count"] == 0
    docker.onebot = {"ready": False, "status": "network_unresponsive", "reason": "qq_network_timeout"}
    second = await probe.sample()
    assert second.details["napcat_started_at"] == NOW + 5
    assert second.details["napcat_restart_count"] == 1
    assert second.details["napcat_oom_killed"] is True
    assert (await probe.sample()).details["napcat_restart_count"] == 1
    assert len([args for args, _ in docker.calls if args[:2] == ["docker", "inspect"]]) == 2

    probe.clock = lambda: NOW + 25
    await probe.sample()
    assert len([args for args, _ in docker.calls if args[:2] == ["docker", "inspect"]]) == 3


async def test_recovered_session_watermark_filters_previous_kick(tmp_path):
    probe, docker, db, _, _ = make_probe(tmp_path, heartbeat=NOW - 500, status={
        "isLogin": False, "coreReady": False, "loginPhase": "waiting_qrcode",
    })
    db.set_state("qq_supervisor", "status", {"last_online_at": NOW - 30})
    db.set_state("qq_supervisor", "engine", {"last_online_at": NOW - 45})
    docker.onebot = None
    docker.logs = log_line("[KickedOffLine] [下线通知] 你的账号当前登录已失效，请重新登录。", at=NOW - 100)
    assert (await probe.sample()).kind == "unknown"


def test_chat_messages_containing_internal_words_are_not_system_events():
    line = log_line("[接收] [群聊] user says [KickedOffLine] [下线通知] 登录已失效")
    assert system_login_event(line) is None
    assert system_login_event(log_line("[Core] [Login] Login Error,ErrType: 1 ErrCode:3")) is None


def test_native_console_quick_login_rejection_is_recognized_without_reason_text():
    stamp = datetime.fromtimestamp(NOW - 120, timezone.utc).isoformat().replace("+00:00", "Z")
    line = f"{stamp} [NapCat] [WebUi] 自动快速登录失败: 用户身份已失效，secret https://private.example/"
    event = system_login_event(line)
    assert event == {"at": NOW - 120, "reason": "session_invalidated"}
    assert system_login_event(log_line("[接收] [群聊] " + line)) is None


async def test_missing_napcat_container_is_core_unhealthy(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path)
    docker.services = []
    docker.onebot = None
    assert (await probe.sample()).kind == "core_unhealthy"


async def test_missing_qqbot_with_live_qq_is_transport_failure(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path)
    docker.services = docker.services[:1]
    docker.onebot = None
    result = await probe.sample()
    assert result.kind == "transport_down" and result.reason == "qqbot_not_running"


async def test_unrecognized_probe_cli_is_unknown_instead_of_restart(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path)
    docker.onebot = {"status": "unsupported_new_version", "error": "do not log this"}
    result = await probe.sample()
    assert result.kind == "unknown" and result.reason == "onebot_probe_unavailable"


async def test_bad_webui_auth_is_unknown_instead_of_restart(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path, http_code=401)
    docker.onebot = None
    result = await probe.sample()
    assert result.kind == "unknown" and result.reason == "webui_unauthorized"


async def test_expired_webui_bearer_http_200_unauthorized_is_reissued_once(tmp_path):
    probe, _, _, _, _ = make_probe(tmp_path)
    probe._credential = "expired-secret-credential"
    counts = {"auth": 0, "status": 0}
    expected = {"isLogin": True, "coreReady": True, "loginPhase": "ready"}

    def respond(request):
        if request.url.path == "/api/auth/login":
            counts["auth"] += 1
            return httpx.Response(200, json={"code": 0, "data": {"Credential": "fresh-secret-credential"}})
        counts["status"] += 1
        if request.headers.get("authorization") == "Bearer expired-secret-credential":
            return httpx.Response(200, json={"code": -1, "message": "Unauthorized"})
        assert request.headers["authorization"] == "Bearer fresh-secret-credential"
        return httpx.Response(200, json={"code": 0, "data": expected})

    probe.transport = httpx.MockTransport(respond)
    assert await probe._webui() == (expected, None)
    assert counts == {"auth": 1, "status": 2}
    assert await probe._webui() == (expected, None)
    assert counts == {"auth": 1, "status": 3}


async def test_reissued_webui_bearer_still_rejected_is_not_an_infinite_retry(tmp_path):
    probe, _, _, _, _ = make_probe(tmp_path)
    probe._credential = "expired-secret-credential"
    auth = []

    def respond(request):
        if request.url.path == "/api/auth/login":
            auth.append(request)
            return httpx.Response(200, json={"code": 0, "data": {"Credential": "rejected-secret-credential"}})
        return httpx.Response(200, json={"code": -1, "message": "Unauthorized"})

    probe.transport = httpx.MockTransport(respond)
    assert await probe._webui() == (None, "webui_unauthorized")
    assert len(auth) == 1
    assert probe._credential is None


async def test_both_apis_unreachable_on_running_container_is_core_unhealthy(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path, http_code=503)
    docker.onebot = None
    result = await probe.sample()
    assert result.kind == "core_unhealthy" and result.reason == "webui_unreachable"


async def test_docker_failure_returns_unknown_and_drops_raw_stderr(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path)
    docker.ps_error = True
    docker.onebot = None
    result = await probe.sample()
    assert result.kind == "unknown" and result.reason == "docker_probe_failed"
    assert "do not leak" not in json.dumps(asdict(result))


async def test_compose_json_lines_format_is_supported(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path)
    docker.ps_output = "\n".join(json.dumps(item) for item in docker.services)
    assert (await probe.sample()).kind == "online"


@pytest.mark.parametrize("service", ["qqbot", "napcat"])
async def test_restart_is_fixed_project_and_single_service_only(tmp_path, service):
    probe, docker, _, _, _ = make_probe(tmp_path)
    if service == "qqbot":
        docker.onebot = {"ready": False, "status": "transport_stale"}
    else:
        docker.onebot = None
        docker.services[0]["State"] = "exited"
    assert await probe.restart(service)
    args, timeout = docker.calls[-1]
    assert args == ["docker", "compose", "-p", "myllm-qqbot", "-f", str(tmp_path / "compose.yaml"), "restart", service]
    assert timeout == 90


@pytest.mark.parametrize("service", ["qqbot", "napcat"])
async def test_stale_automatic_recovery_evidence_cannot_restart_a_healthy_service(tmp_path, service):
    probe, docker, _, _, _ = make_probe(tmp_path)
    if service == "qqbot":
        docker.onebot = {"ready": False, "status": "transport_stale"}
        assert (await probe.sample()).kind == "transport_down"
    else:
        docker.onebot = None
        docker.services[0]["State"] = "exited"
        assert (await probe.sample()).kind == "core_unhealthy"
    # An automatic action has been queued, but the underlying service recovers
    # before that action acquires the shared deployment lock.
    docker.onebot = {"ready": True, "status": "online"}
    docker.services[0]["State"] = "running"
    assert await probe.restart(service) is False
    assert not any("restart" in command for command, _ in docker.calls)


async def test_automatic_napcat_restart_refuses_native_recovery_or_network_timeout(tmp_path):
    probe, docker, _, _, login = make_probe(tmp_path)
    docker.onebot = {"ready": False, "status": "network_unresponsive", "reason": "qq_network_timeout"}
    assert await probe.restart("napcat") is False

    login.update(isLogin=False, coreReady=False, loginPhase="qrcode_scanned", qrLoginAccepted=True)
    docker.onebot = {"ready": False, "status": "onebot_unreachable"}
    assert await probe.restart("napcat") is False
    assert not any("restart" in command for command, _ in docker.calls)


@pytest.mark.parametrize("service", ["", "other-project", "qqbot; reboot", "qqbot napcat", "maintenance"])
async def test_invalid_recovery_targets_never_execute(tmp_path, service):
    probe, docker, _, _, _ = make_probe(tmp_path)
    with pytest.raises(ValueError):
        await probe.restart(service)
    assert docker.calls == []


async def test_recovery_does_not_compete_with_held_deployment_lock(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path)
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    lock = os.open(data / "deploy.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert await probe.restart("qqbot") is False
        assert docker.calls == []
    finally:
        os.close(lock)


async def test_queued_recovery_observes_maintenance_registered_before_it_runs(tmp_path):
    probe, docker, db, _, _ = make_probe(tmp_path)
    queued = asyncio.create_task(probe.restart("qqbot"))
    db.set_state("qq_supervisor", "maintenance", {"until": NOW + 600})
    assert await queued is False
    assert docker.calls == []


async def test_recovery_rechecks_maintenance_after_live_probe(tmp_path):
    probe, docker, db, _, _ = make_probe(tmp_path)
    docker.onebot = None
    docker.services[0]["State"] = "exited"
    sample = probe.sample

    async def sample_during_maintenance():
        result = await sample()
        db.set_state("qq_supervisor", "maintenance", {"until": NOW + 600})
        return result

    probe.sample = sample_during_maintenance
    assert await probe.restart("napcat") is False
    assert not any("restart" in args for args, _ in docker.calls)


async def test_recovery_holds_shared_lock_during_docker_command_and_releases_it(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path)
    docker.onebot = None
    docker.services[0]["State"] = "exited"

    async def run(args, *, timeout):
        check = os.open(tmp_path / "data" / "deploy.lock", os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(check)
        return await docker(args, timeout=timeout)

    probe.runner = run
    assert await probe.restart("napcat") is True
    check = os.open(tmp_path / "data" / "deploy.lock", os.O_RDWR)
    try:
        fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(check)
    assert (tmp_path / "data").stat().st_mode & 0o777 == 0o700
    assert (tmp_path / "data" / "deploy.lock").stat().st_mode & 0o777 == 0o600


async def test_symlink_recovery_lock_never_opens_external_target(tmp_path):
    probe, docker, _, _, _ = make_probe(tmp_path)
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    external = tmp_path / "unrelated-file"
    external.write_text("leave unchanged")
    (data / "deploy.lock").symlink_to(external)
    assert await probe.restart("napcat") is False
    assert docker.calls == []
    assert external.read_text() == "leave unchanged"


async def test_manual_recovery_lease_blocks_automatic_adapter_restart(tmp_path):
    probe,docker,db,_,_=make_probe(tmp_path)
    db.set_state('qq_supervisor','manual_recovery',{'at':NOW,'status':'running','id':'explicit'})
    assert not await probe.restart('napcat')
    assert not await probe.restart('napcat',manual_id='wrong')
    assert not await probe.restart('napcat',manual_id='explicit')  # QQ is now healthy.
    assert not any('restart' in args for args,_ in docker.calls)
    docker.onebot={'ready':False,'status':'network_unresponsive','reason':'qq_network_timeout'}
    assert await probe.restart('napcat',manual_id='explicit')
    assert sum('restart' in args for args,_ in docker.calls)==1


async def test_manual_recovery_checks_native_confirmation_even_if_business_probe_times_out(tmp_path):
    probe,docker,db,_,_=make_probe(tmp_path,status={'isLogin':False,'coreReady':False,'loginPhase':'qrcode_scanned','qrLoginAccepted':True})
    docker.onebot={'ready':False,'status':'network_unresponsive','reason':'qq_network_timeout'}
    db.set_state('qq_supervisor','manual_recovery',{'at':NOW,'status':'running','id':'explicit'})
    assert not await probe.restart('napcat',manual_id='explicit')
    assert not any('restart' in args for args,_ in docker.calls)


@pytest.mark.parametrize("backend", ["napcat", "neronet"])
@pytest.mark.parametrize("reason", ["diagnostics_busy", "diagnostics_unavailable"])
async def test_local_diagnostic_failure_never_implies_a_qq_restart(tmp_path, monkeypatch, backend, reason):
    probe, docker, db, _, _ = make_probe(tmp_path, http_code=503)
    probe.settings.qq_protocol_backend = backend
    docker.onebot = {"ready": False, "status": "network_unverified", "reason": reason}
    monkeypatch.setattr(db, "get_state", lambda *_: pytest.fail("do not wait again for the same database"))
    sample = await probe.sample()
    assert (sample.kind, sample.reason) == ("unknown", reason)
    assert not any("restart" in command for command, _ in docker.calls)
