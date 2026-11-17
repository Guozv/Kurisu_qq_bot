"""Recovery timing and incident ownership survive failures and supervisor restarts."""
import asyncio
import json

import pytest

from packages.core.db import Database
from services.qq_supervisor.controller import RecoveryController
from services.qq_supervisor.models import Probe, SupervisorPolicy


class Adapter:
    def __init__(self, sample=None):
        self.current = sample or Probe("online", "connected")
        self.sample_calls = 0
        self.restarts = []
        self.failure = None
        self.restart_started = asyncio.Event()
        self.restart_release = None

    async def sample(self):
        self.sample_calls += 1
        if self.failure:
            raise self.failure
        return self.current

    async def restart(self, service):
        self.restarts.append(service)
        self.restart_started.set()
        if self.restart_release:
            await self.restart_release.wait()
        return True


class Mail:
    def __init__(self, configured=True):
        self.configured = configured
        self.queued = {}
        self.tick_count = 0

    def enqueue(self, incident_id, kind, body):
        key = incident_id, kind
        if key in self.queued:
            return False
        self.queued[key] = body
        return True

    def status(self):
        return {"configured": self.configured,
                "config_status": "configured" if self.configured else "unconfigured", "status": "idle"}

    async def tick(self):
        self.tick_count += 1


@pytest.fixture
def setup(tmp_path):
    clock = [1000.0]
    db = Database(tmp_path / "bot.sqlite3")
    adapter, mail = Adapter(), Mail()
    controller = RecoveryController(db, adapter, mail, clock=lambda: clock[0])
    return db, clock, adapter, mail, controller


async def step(setup, at, kind=None, reason="synthetic_failure"):
    _, clock, adapter, _, controller = setup
    clock[0] = at
    if kind:
        adapter.current = Probe(kind, reason)
    status = await controller.tick()
    await asyncio.sleep(0)
    return status


def table(db, name):
    assert name in {"qq_incidents", "qq_observations", "qq_recovery_events"}
    conn = db.connect()
    try:
        return [dict(row) for row in conn.execute(f"SELECT * FROM {name}")]
    finally:
        conn.close()


async def confirmed(setup, kind="transport_down", start=1000.0):
    for offset in (0, 15, 30):
        await step(setup, start + offset, kind)


async def test_three_samples_confirm_incident_and_native_grace_begins_at_first_failure(setup):
    db, _, adapter, _, controller = setup
    for at in (1000, 1015):
        result = await step(setup, at, "transport_down")
        assert result["status"] == "suspect"
        assert table(db, "qq_incidents") == []
    result = await step(setup, 1030, "transport_down")
    assert result["status"] == "transport_down"
    assert table(db, "qq_incidents")[0]["started_at"] == 1000
    assert adapter.restarts == []
    await step(setup, 1089)
    assert adapter.restarts == []
    await step(setup, 1090)
    assert adapter.restarts == ["qqbot"]
    await controller.close()


async def test_two_bad_samples_followed_by_real_online_clear_suspicion_without_an_incident(setup):
    db, _, adapter, mail, _ = setup
    await step(setup, 1000, "transport_down")
    await step(setup, 1015)
    result = await step(setup, 1030, "online", "qq_connected")
    assert result["status"] == "online" and result["failure_count"] == 0
    assert table(db, "qq_incidents") == []
    assert adapter.restarts == [] and mail.queued == {}
    await step(setup, 1045, "transport_down")
    assert db.get_state("qq_supervisor", "engine")["first_failure_at"] == 1045


async def test_native_reconnection_never_gets_an_overlapping_restart(setup):
    _, _, adapter, mail, controller = setup
    await confirmed(setup, "reconnecting")
    for at in (1090, 1120, 1300, 3000):
        row = await step(setup, at)
        assert row["status"] == "reconnecting"
    assert adapter.restarts == []
    assert [kind for _, kind in mail.queued] == ["offline"]
    await controller.close()


@pytest.mark.parametrize("blocked", ["reauth_required", "wrong_account"])
async def test_authorization_and_wrong_account_remain_latched_across_process_restart(setup, blocked):
    db, clock, adapter, mail, controller = setup
    await step(setup, 1000, blocked, "credential_revoked")
    # A transiently unavailable backend must not turn revoked credentials into a restart candidate.
    await step(setup, 1015, "core_unhealthy")
    row = await step(setup, 1030, "transport_down")
    assert row["status"] == blocked
    incident = row["incident_id"]
    await controller.close()
    restarted = RecoveryController(Database(db.path), adapter, mail, clock=lambda: clock[0])
    setup = db, clock, adapter, mail, restarted
    for at, kind in ((1090, "core_unhealthy"), (1300, "transport_down"), (3000, "unknown")):
        row = await step(setup, at, kind)
        assert row["status"] == blocked and row["incident_id"] == incident
    assert adapter.restarts == []
    assert [kind for _, kind in mail.queued] == ["reauth_required"]
    row = await step(setup, 3015, "online", "qq_connected")
    assert row["status"] == "online" and row["incident_id"] is None
    assert table(db, "qq_incidents")[0]["closed_at"] == 3015
    assert "reauth_latched" not in db.get_state("qq_supervisor", "engine")
    assert [kind for _, kind in mail.queued] == ["reauth_required", "recovered"]
    await restarted.close()


@pytest.mark.parametrize("kind,service", [("transport_down", "qqbot"), ("core_unhealthy", "napcat")])
async def test_recovery_only_targets_the_component_identified_by_the_probe(setup, kind, service):
    _, _, adapter, _, controller = setup
    await confirmed(setup, kind)
    await step(setup, 1090)
    assert adapter.restarts == [service]
    assert all(target in {"qqbot", "napcat"} for target in adapter.restarts)
    await controller.close()


async def test_cooldown_budget_survives_restart_and_is_per_component(setup):
    db, clock, adapter, mail, controller = setup
    await confirmed(setup)
    await step(setup, 1090)
    await step(setup, 1105)  # drain completed restart before rebuilding the supervisor
    await controller.close()
    restarted = RecoveryController(Database(db.path), adapter, mail, clock=lambda: clock[0])
    setup = db, clock, adapter, mail, restarted
    await step(setup, 1180, "core_unhealthy")
    assert adapter.restarts == ["qqbot", "napcat"]
    await step(setup, 1195)
    await step(setup, 2889, "transport_down")
    assert adapter.restarts == ["qqbot", "napcat"]
    await step(setup, 2890)
    assert adapter.restarts == ["qqbot", "napcat", "qqbot"]
    recoveries = db.get_state("qq_supervisor", "engine")["recoveries"]
    assert recoveries["qqbot"]["count"] == 2 and recoveries["napcat"]["count"] == 1
    await restarted.close()


async def test_settle_window_blocks_a_second_component_even_if_first_restart_finished(setup):
    _, _, adapter, _, controller = setup
    await confirmed(setup)
    await step(setup, 1090)
    await step(setup, 1105, "core_unhealthy")
    await step(setup, 1179)
    assert adapter.restarts == ["qqbot"]
    await step(setup, 1180)
    assert adapter.restarts == ["qqbot", "napcat"]
    await controller.close()


async def test_interrupted_restart_keeps_budget_and_settle_window(setup):
    db, clock, adapter, mail, controller = setup
    adapter.restart_release = asyncio.Event()
    await confirmed(setup)
    await step(setup, 1090)
    await adapter.restart_started.wait()
    await controller.close()
    restarted = RecoveryController(Database(db.path), adapter, mail, clock=lambda: clock[0])
    assert restarted.engine["last_action_result"] == "interrupted_or_unknown"
    setup = db, clock, adapter, mail, restarted
    await step(setup, 1105, "core_unhealthy")
    assert adapter.restarts == ["qqbot"]
    assert restarted.engine["recoveries"]["qqbot"]["last_attempt_at"] == 1090
    await restarted.close()


async def test_active_maintenance_does_not_probe_or_recover_and_expires(setup):
    db, _, adapter, _, controller = setup
    db.set_state("qq_supervisor", "maintenance", {"until": 1100, "reason": "release"})
    for at in (1000, 1050, 1099):
        result = await step(setup, at, "core_unhealthy")
        assert result["status"] == "maintenance"
    assert adapter.sample_calls == 0 and adapter.restarts == []
    for at in (1100, 1115, 1130, 1189):
        await step(setup, at)
    assert adapter.restarts == []
    await step(setup, 1190)
    assert adapter.restarts == ["napcat"]
    await controller.close()


async def test_observe_only_does_not_consume_a_restart_budget(setup):
    db, _, adapter, _, controller = setup
    controller.recovery_enabled = False
    await confirmed(setup)
    for at in (1090, 1200, 3000):
        await step(setup, at)
    assert adapter.restarts == []
    assert db.get_state("qq_supervisor", "engine")["recoveries"] == {}
    assert table(db, "qq_recovery_events") == []
    controller.recovery_enabled = True
    await step(setup, 3015)
    assert adapter.restarts == ["qqbot"]
    await controller.close()


async def test_offline_alert_at_two_minutes_is_deduplicated_across_restart(setup):
    db, clock, adapter, mail, controller = setup
    await confirmed(setup, "unknown")
    await step(setup, 1119)
    assert mail.queued == {}
    row = await step(setup, 1120)
    incident = row["incident_id"]
    await step(setup, 1200)
    await controller.close()
    restarted = RecoveryController(Database(db.path), adapter, mail, clock=lambda: clock[0])
    setup = db, clock, adapter, mail, restarted
    await step(setup, 1500)
    assert set(mail.queued) == {(incident, "offline")}
    await step(setup, 1515, "online", "qq_connected")
    await step(setup, 1530)
    assert set(mail.queued) == {(incident, "offline"), (incident, "recovered")}
    assert adapter.restarts == []
    await restarted.close()


async def test_slow_restart_does_not_block_new_probes_or_the_independent_mail_task(setup):
    _, _, adapter, mail, controller = setup
    adapter.restart_release = asyncio.Event()
    await confirmed(setup)
    await asyncio.wait_for(step(setup, 1090), timeout=1)
    await asyncio.wait_for(adapter.restart_started.wait(), timeout=1)
    probes_before = adapter.sample_calls
    result, _ = await asyncio.wait_for(asyncio.gather(step(setup, 1120), mail.tick()), timeout=1)
    assert result["pending_action"] == "qqbot"
    assert adapter.sample_calls == probes_before + 1 and mail.tick_count == 1
    assert len(mail.queued) == 1
    await step(setup, 1300, "core_unhealthy")
    assert adapter.restarts == ["qqbot"]
    adapter.restart_release.set()
    await asyncio.sleep(0)
    await step(setup, 1315)
    assert adapter.restarts == ["qqbot", "napcat"]
    await controller.close()


async def test_observations_persist_only_approved_metadata_and_safe_reason_codes(setup):
    db, clock, adapter, mail, controller = setup
    secret = "synthetic-credential-never-store"
    adapter.current = Probe("unknown", "bad reason " + secret, source_at=900,
                            details={"raw_message": secret, "token": secret, "exception": secret,
                                     "onebot_online": False, "napcat_version": "4.18.42",
                                     "transport_age_seconds": 95, "heartbeat_age_seconds": float("inf")})
    await step(setup, 1000)
    observations = table(db, "qq_observations")
    assert len(observations) == 1
    assert observations[0]["reason"] == "unknown" and observations[0]["source_at"] == 900
    assert json.loads(observations[0]["details"]) == {
        "onebot_online": False, "napcat_version": "4.18.42", "transport_age_seconds": 95,
    }
    assert secret not in json.dumps(observations)
    await controller.close()
    RecoveryController(Database(db.path), adapter, mail, clock=lambda: clock[0])
    assert table(db, "qq_observations") == observations


@pytest.mark.parametrize("bad_source", ["exception", "wrong_type", "timeout"])
async def test_probe_source_errors_become_unknown_without_restarting(setup, bad_source):
    _, _, adapter, _, controller = setup
    if bad_source == "exception":
        adapter.failure = RuntimeError("sensitive details must not be stored")
    elif bad_source == "wrong_type":
        adapter.current = {"kind": "core_unhealthy", "raw_error": "unsafe"}
    else:
        async def stalled():
            await asyncio.Event().wait()
        adapter.sample = stalled
        controller.policy = SupervisorPolicy(probe_timeout=0.001)
    for at in (1000, 1015, 1030, 1090, 1300):
        result = await step(setup, at)
    assert result["status"] == "unknown" and result["reason"] == "probe_failed"
    assert adapter.restarts == []
    await controller.close()


async def test_missing_email_config_is_reported_without_hiding_the_qq_incident(setup):
    _, _, _, mail, _ = setup
    mail.configured = False
    await confirmed(setup, "reauth_required")
    result = await step(setup, 1090)
    assert result["status"] == "reauth_required"
    assert result["mail_configured"] is False and result["mail_status"] == "unconfigured"
    assert len(mail.queued) == 1


async def test_native_revocation_evidence_survives_unknown_probes_and_controller_restart(setup):
    db, clock, adapter, mail, controller = setup
    adapter.current = Probe("reconnecting", "native_recovery", source_at=995,
                            details={"login_failure_reason": "session_invalidated"})
    await step(setup, 1000)
    await controller.close()
    restarted = RecoveryController(Database(db.path), adapter, mail, clock=lambda: clock[0])
    setup = db, clock, adapter, mail, restarted
    # A new QR or a rotated log snapshot can lose the original error while recovery runs.
    for at in (1015, 1030, 1084):
        result = await step(setup, at, "unknown", "qr_expired_or_probe_unknown")
        assert result["status"] != "reauth_required"
    result = await step(setup, 1085, "unknown")
    assert result["status"] == "reauth_required"
    assert result["reason"] == "session_invalidated"
    assert [kind for _, kind in mail.queued] == ["reauth_required"]
    assert adapter.restarts == []
    await restarted.close()


async def test_successful_online_clears_pending_revocation_evidence(setup):
    _, _, adapter, mail, controller = setup
    adapter.current = Probe("reconnecting", "native_recovery", source_at=1000,
                            details={"login_failure_reason": "session_invalidated"})
    await step(setup, 1000)
    await step(setup, 1015, "online", "qq_connected")
    for at in (1030, 1045, 1060, 1090, 1120):
        result = await step(setup, at, "unknown")
    assert result["status"] == "unknown"
    assert "reauth_required" not in [kind for _, kind in mail.queued]
    assert adapter.restarts == []
    await controller.close()


async def test_authenticated_account_clears_authorization_lock_before_transport_recovers(setup):
    db, _, adapter, _, controller = setup
    await confirmed(setup, "reauth_required")
    adapter.current = Probe("transport_down", "reverse_ws_stale",
                            details={"account_matches": True, "onebot_online": True})
    result = await step(setup, 1090)
    assert result["status"] == "transport_down"
    assert adapter.restarts == []
    assert "reauth_latched" not in db.get_state("qq_supervisor", "engine")
    await step(setup, 1179)
    assert adapter.restarts == []
    await step(setup, 1180)
    assert adapter.restarts == ["qqbot"]
    assert db.get_state("qq_supervisor", "engine")["last_authenticated_at"] == 1180
    await controller.close()


@pytest.mark.parametrize("event_time", [1000, 999, 2000])
async def test_stale_or_future_revocation_events_cannot_override_authenticated_session(setup, event_time):
    _, _, adapter, mail, controller = setup
    await step(setup, 1000, "online", "qq_connected")
    adapter.current = Probe("reconnecting", "old_or_future_event", source_at=event_time,
                            details={"login_failure_reason": "session_invalidated"})
    await step(setup, 1015)
    for at in (1030, 1045, 1105):
        result = await step(setup, at, "unknown")
    assert result["status"] == "unknown"
    assert "reauth_required" not in [kind for _, kind in mail.queued]
    assert adapter.restarts == []
    await controller.close()


async def test_profile_lookup_timeouts_alert_without_restarting_native_session(setup):
    db, _, adapter, mail, controller = setup
    for at in (1000, 1015, 1030, 1090, 1120, 1300, 3000):
        status = await step(setup, at, 'core_unhealthy', 'qq_network_timeout')
    assert status['status'] == 'core_unhealthy'
    assert status['reason'] == 'qq_network_timeout'
    assert adapter.restarts == []
    assert table(db, 'qq_recovery_events') == []
    assert [kind for _, kind in mail.queued] == ['offline']
    await controller.close()
    restarted = RecoveryController(db, adapter, mail, clock=lambda: 4000)
    await restarted.tick()
    await asyncio.sleep(0)
    assert adapter.restarts == []
    await restarted.close()


async def test_confirmed_native_container_failure_still_recovers(setup):
    _, _, adapter, _, controller = setup
    for at in (1000, 1015, 1030, 1090):
        await step(setup, at, 'core_unhealthy', 'napcat_not_running')
    assert adapter.restarts == ['napcat']
    await controller.close()


async def test_manual_recovery_budget_blocks_automatic_native_restart(setup):
    db,_,adapter,_,controller=setup
    db.set_state('qq_supervisor','manual_recovery',{'at':1000,'status':'running','id':'test'})
    for at in (1000,1015,1030,1090,1300):
        await step(setup,at,'core_unhealthy','napcat_not_running')
    assert adapter.restarts==[]
    await controller.close()
