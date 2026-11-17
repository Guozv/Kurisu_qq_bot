import json
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.hustrun import HustStore, HustError
from packages.core.hustrun_upload import parse_end, format_end
from services.hustrun.auth_watch import AuthWatch

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 11, 9, 20, 0, tzinfo=TZ).timestamp()


@pytest.fixture
def setup(tmp_path):
    s = Settings(_env_file=None, data_dir=tmp_path, owner_qq=900, bot_qq=800)
    db = Database(s.database_path)
    now = [NOW]
    st = HustStore(s, db, lambda: now[0])
    st.profile(900, "测试", "track", 2050)
    st.login_saved(900, 1, "synthetic-account", "U***01", NOW + 3600)
    return s, db, st, now


@pytest.mark.parametrize("value", ["18:30", "18:30:15", "2026-11-08 18:30", "2026-11-08T18:30:15"])
def test_explicit_end_is_previewed_and_persisted_until_confirmation(setup, value):
    _, db, st, _ = setup
    reply = st.command(900, "上传 " + value)
    assert format_end(parse_end(value, NOW)) in reply and "确认后立即上传" in reply
    with db.transaction() as c:
        assert c.execute("SELECT count(*) FROM hust_jobs").fetchone()[0] == 0
    code = reply.split()[-1]
    st.command(900, "确认 " + code)
    with db.transaction() as c:
        job = dict(c.execute("SELECT * FROM hust_jobs").fetchone())
    assert json.loads(job["payload"])["end_ms"] == parse_end(value, NOW)
    assert job["day"] == "2026-11-09"  # Submission-day quota remains shared with automatic jobs.
    with pytest.raises(HustError):
        st.command(900, "确认 " + code)


@pytest.mark.parametrize("value", ["21:00", "2026-11-10 18:30", "05:00", "23:00", "2026-11-08", "bad"])
def test_future_or_ambiguous_end_time_is_rejected(setup, value):
    _, _, st, _ = setup
    with pytest.raises(HustError):
        st.command(900, "上传 " + value)


def test_plain_upload_still_uses_default_record_time(setup):
    _, db, st, _ = setup
    code = st.command(900, "上传").split()[-1]
    st.command(900, "确认 " + code)
    with db.transaction() as c:
        assert "end_ms" not in json.loads(c.execute("SELECT payload FROM hust_jobs").fetchone()[0])


def test_auth_notice_is_deduplicated_and_new_login_cancels_stale_notice(setup):
    s, db, st, now = setup
    old = st.user(900)
    assert st.invalidate_login(old)
    assert not st.invalidate_login(old)
    restarted = HustStore(s, db, lambda: now[0])
    assert not restarted.invalidate_login(restarted.user(900))
    with db.transaction() as c:
        row = dict(c.execute("SELECT * FROM outbox WHERE dedupe_key LIKE '%auth-expired:%'").fetchone())
        assert c.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1
    assert st.notification_allowed(row)
    st.login_saved(900, 1, "synthetic-account", "U***01", NOW + 7200)
    assert not st.notification_allowed(row)
    assert not st.invalidate_login(old)
    assert st.user(900)["token_exp"] == NOW + 7200
    with db.transaction() as c:
        assert c.execute("SELECT status FROM outbox").fetchone()[0] == "cancelled"
    assert st.invalidate_login(st.user(900))
    with db.transaction() as c:
        assert c.execute("SELECT count(*) FROM outbox").fetchone()[0] == 2


@pytest.mark.parametrize(
    "code,status,expired",
    [(2001, 200, True), ("2001", 200, True), (None, 401, True), (None, 403, False), (None, 503, False)],
)
async def test_auth_watcher_only_alerts_on_confirmed_auth_failure(setup, code, status, expired):
    _, db, st, _ = setup

    async def probe(auth):
        return SimpleNamespace(api_code=code, http_status=status, ok=False)

    watcher = AuthWatch(
        st,
        probe=probe,
        loader=lambda user: SimpleNamespace(token="synthetic", secret="synthetic", is_token_expired=False),
    )
    await watcher.scan()
    await watcher.scan()
    assert (st.user(900)["token_exp"] == 0) == expired
    with db.transaction() as c:
        assert c.execute("SELECT count(*) FROM outbox").fetchone()[0] == int(expired)


async def test_network_failure_never_invalidates_credentials(setup):
    _, _, st, _ = setup

    async def fail(auth):
        raise TimeoutError()

    watcher = AuthWatch(
        st, probe=fail, loader=lambda u: SimpleNamespace(token="t", secret="s", is_token_expired=False)
    )
    assert await watcher.scan() == "partial"
    assert st.user(900)["token_exp"] == NOW + 3600


async def test_expired_credentials_alert_without_network_or_repeated_schedule_messages(setup):
    _, db, st, now = setup
    st.command(900, "自动 on 18:00-20:00")
    now[0] = NOW + 7200

    async def forbidden(auth):
        pytest.fail("Local expiry needs no campus request")

    watcher = AuthWatch(st, probe=forbidden)
    await watcher.scan()
    st.schedule()
    await watcher.scan()
    st.schedule()
    with db.transaction() as c:
        assert c.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1


async def test_old_probe_failure_cannot_override_a_new_login(setup):
    _, db, st, _ = setup

    async def probe(auth):
        st.login_saved(900, 1, "synthetic-account", "U***01", NOW + 7200)
        return SimpleNamespace(api_code=2001, http_status=200, ok=False)

    watcher = AuthWatch(
        st, probe=probe, loader=lambda u: SimpleNamespace(token="t", secret="s", is_token_expired=False)
    )
    await watcher.scan()
    assert st.user(900)["token_exp"] == NOW + 7200
    with db.transaction() as c:
        assert c.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0


def test_runner_passes_confirmed_end_time_to_upstream_without_network(setup, tmp_path, monkeypatch):
    import sys
    from services.hustrun import runner
    import hustrun.pipeline as pipeline

    s, db, st, _ = setup
    code = st.command(900, "上传 18:30").split()[-1]
    st.command(900, "确认 " + code)
    with db.transaction() as c:
        job_id = c.execute("SELECT id FROM hust_jobs").fetchone()[0]
        c.execute("UPDATE hust_jobs SET state='running' WHERE id=?", (job_id,))
    credentials = tmp_path / "fake-auth"
    credentials.mkdir()
    (credentials / "USERINFO.xml").write_text('<map><string name="USERNAME">测试</string></map>')
    seen = []

    def prepare(config, options):
        seen.append(options.end_ms)
        return SimpleNamespace(session_path="", result=SimpleNamespace(api_code="", http_status=0))

    async def available(*args, **kwargs):
        return {'available': True}
    monkeypatch.setattr('services.hustrun.availability.check_day', available)
    monkeypatch.setattr(runner, "Settings", lambda: s)
    monkeypatch.setattr(runner, "HustStore", lambda *a, **k: st)
    monkeypatch.setattr(runner, "home", lambda *a: credentials)
    monkeypatch.setattr(sys, "argv", ["runner", str(job_id)])
    monkeypatch.setattr(pipeline, "prepare_route", prepare)
    monkeypatch.setattr(
        pipeline, "submit_session", lambda *a, **k: pytest.fail("No real submission in this test")
    )
    runner.main()
    assert seen == [parse_end("18:30", NOW)]


def test_confirmation_crossing_midnight_requires_new_preview(setup):
    _, _, st, now = setup
    now[0] = datetime(2026, 11, 9, 23, 59, 30, tzinfo=TZ).timestamp()
    st.login_saved(900, 1, "synthetic-account", "U***01", now[0] + 3600)
    code = st.command(900, "上传 18:30").split()[-1]
    now[0] += 45
    with pytest.raises(HustError, match="跨日"):
        st.command(900, "确认 " + code)


def test_multiple_record_dates_can_be_submitted_on_one_day(setup):
    _, db, st, _ = setup
    first = st.enqueue(900, end_ms=parse_end('2026-11-07 18:00', NOW))
    second = st.enqueue(900, end_ms=parse_end('2026-11-08 18:00', NOW))
    assert first != second
    with pytest.raises(HustError, match='运动日期 2026-11-07'):
        st.enqueue(900, end_ms=parse_end('2026-11-07 19:00', NOW))
    with db.transaction() as c:
        rows = c.execute('SELECT day,record_day FROM hust_jobs ORDER BY id').fetchall()
    assert [r['day'] for r in rows] == ['2026-11-09', '2026-11-09']
    assert [r['record_day'] for r in rows] == ['2026-11-07', '2026-11-08']


def test_record_day_reservations_are_atomic_and_failed_tasks_can_retry(setup):
    from concurrent.futures import ThreadPoolExecutor
    _, db, st, _ = setup
    def attempt(_):
        try:
            return st.enqueue(900, end_ms=parse_end('2026-11-08 18:00', NOW))
        except HustError:
            return None
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(attempt, range(4)))
    assert sum(r is not None for r in results) == 1
    with db.transaction() as c:
        c.execute("UPDATE hust_jobs SET state='failed'")
    assert st.enqueue(900, end_ms=parse_end('2026-11-08 19:00', NOW))
