import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.hustrun import HustStore
from packages.core.hustrun_schedule import parse_window

TZ = ZoneInfo("Asia/Shanghai")


def stamp(day=8, hour=17, minute=0, second=0):
    return datetime(2026, 11, day, hour, minute, second, tzinfo=TZ).timestamp()


@pytest.fixture
def setup(tmp_path):
    s = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900)
    db = Database(s.database_path)
    clock = [stamp()]
    draws = []

    def draw(n):
        draws.append(n)
        return 0

    store = HustStore(s, db, lambda: clock[0], randbelow=draw)
    store.profile(900, "测试", "track", 2050)
    store.login_saved(900, 1, "synthetic-account", "U***01", stamp(day=12))
    return s, db, store, clock, draws


@pytest.mark.parametrize(
    "value",
    ["05:59-08:00", "18:00-23:00", "20:00-18:00", "18:00-18:00", "22:00-06:00", "18:60-20:00", "18-20"],
)
def test_window_validation(value):
    with pytest.raises(ValueError):
        parse_window(value)


def test_random_plan_persists_and_is_not_rerolled_by_polling_or_restart(setup):
    s, db, store, clock, draws = setup
    response = store.command(900, "自动 on 18:00-20:00")
    assert "随机" in response and "18:00" in response
    before = store.schedule_info(900)
    assert before["planned_at"] == stamp(hour=18)
    store.schedule()
    store.schedule()
    store.command(900, "自动 on 18:00-20:00")
    restarted = HustStore(
        s, db, lambda: clock[0], randbelow=lambda n: pytest.fail("A saved plan must not be redrawn")
    )
    assert restarted.schedule_info(900) == before
    restarted.schedule()
    assert draws == [121]
    with db.transaction() as c:
        assert c.execute("SELECT count(*) FROM hust_jobs").fetchone()[0] == 0


def test_end_minute_is_selectable_and_due_job_has_a_deadline(setup):
    _, db, store, clock, _ = setup
    store.randbelow = lambda n: n - 1
    store.command(900, "自动 on 18:00-20:00")
    assert store.schedule_info(900)["planned_at"] == stamp(hour=20)
    clock[0] = stamp(hour=20, second=4)
    store.schedule()
    store.schedule()
    with db.transaction() as c:
        rows = c.execute("SELECT * FROM hust_jobs").fetchall()
    assert len(rows) == 1 and rows[0]["not_after"] < stamp(hour=20, minute=1)


def test_first_enable_inside_window_uses_remaining_complete_minutes(setup):
    _, _, store, clock, _ = setup
    clock[0] = stamp(hour=19, minute=30, second=15)
    store.command(900, "自动 随机 18:00-20:00")
    assert store.schedule_info(900)["planned_at"] == stamp(hour=19, minute=31)


def test_late_enable_waits_until_next_day_without_immediate_upload(setup):
    _, db, store, clock, draws = setup
    clock[0] = stamp(hour=21)
    assert "明日" in store.command(900, "自动 on 18:00-20:00")
    store.schedule()
    assert draws == [] and store.jobs(900) == []
    clock[0] = stamp(day=9, hour=17)
    store.schedule()
    assert store.schedule_info(900)["planned_at"] == stamp(day=9, hour=18)
    assert draws == [121]


def test_missed_window_is_skipped_once_without_rerandomizing(setup):
    _, db, store, clock, draws = setup
    store.command(900, "自动 on 18:00-20:00")
    clock[0] = stamp(hour=21)
    store.schedule()
    store.schedule()
    assert store.jobs(900) == [] and draws == [121]
    with db.transaction() as c:
        notices = c.execute(
            "SELECT count(*) FROM outbox WHERE dedupe_key LIKE 'hustrun:%schedule:%'"
        ).fetchone()[0]
    assert notices == 1 and store.schedule_info(900)["today_state"] == "handled"


def test_manual_job_and_random_schedule_still_share_the_day_limit(setup):
    _, db, store, clock, _ = setup
    manual = store.enqueue(900)
    store.command(900, "自动 on 18:00-20:00")
    clock[0] = stamp(hour=18)
    store.schedule()
    assert [j["id"] for j in store.jobs(900)] == [manual]


def test_off_cancels_scheduled_queue_but_preserves_manual_jobs(setup):
    _, db, store, clock, _ = setup
    store.command(900, "自动 on 18:00-20:00")
    clock[0] = stamp(hour=18)
    store.schedule()
    scheduled = store.jobs(900)[0]["id"]
    store.command(900, "自动 off")
    assert store.jobs(900, scheduled)[0]["state"] == "cancelled"
    manual = store.enqueue(900)
    store.command(900, "自动 off")
    assert store.jobs(900, manual)[0]["state"] == "queued"


def test_modifying_range_updates_only_an_unhandled_plan(setup):
    _, _, store, clock, draws = setup
    store.command(900, "自动 on 18:00-20:00")
    store.command(900, "自动 on 19:00-21:00")
    assert store.schedule_info(900)["planned_at"] == stamp(hour=19) and len(draws) == 2
    clock[0] = stamp(hour=19)
    store.schedule()
    reply = store.command(900, "自动 on 20:00-21:00")
    assert "明日" in reply and len(draws) == 2


def test_concurrent_pollers_create_one_daily_plan_and_one_job(setup):
    s, db, store, clock, draws = setup
    store.command(900, "自动 on 18:00-20:00")
    clock[0] = stamp(hour=18)

    def poll(_):
        HustStore(s, db, lambda: clock[0], randbelow=lambda n: pytest.fail("Existing plan")).schedule()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(poll, range(2)))
    assert len(store.jobs(900)) == 1


def test_expired_queued_random_job_is_cancelled_before_process_start(setup):
    _, db, store, clock, _ = setup
    job = store.enqueue(900, "scheduled", not_after=clock[0] - 1)
    store.expire_scheduled_jobs()
    store.expire_scheduled_jobs()
    assert store.jobs(900, job)[0]["state"] == "cancelled"
    with db.transaction() as c:
        assert c.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1


async def test_deadline_is_checked_again_immediately_before_spawning(setup, monkeypatch):
    from services.hustrun.server import Worker

    s, db, store, clock, _ = setup
    job_id = store.enqueue(900, "scheduled", not_after=time.time() - 1)
    with db.transaction() as c:
        c.execute("UPDATE hust_jobs SET state='running' WHERE id=?", (job_id,))
        job = dict(c.execute("SELECT * FROM hust_jobs WHERE id=?", (job_id,)).fetchone())

    async def forbidden(*args, **kwargs):
        pytest.fail("An expired job must not start")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)
    await Worker(s, db).execute(job)
    assert store.jobs(900, job_id)[0]["state"] == "cancelled"


def test_old_fixed_schedule_and_handled_day_table_remain_compatible(setup):
    _, db, store, clock, _ = setup
    store.command(900, "自动 on 18:00")
    clock[0] = stamp(hour=18, minute=10)
    store.schedule()
    assert len(store.jobs(900)) == 1
    with db.transaction() as c:
        c.execute("INSERT INTO hust_schedule VALUES(?,?,?)", (800, 900, "2026-11-09"))
        assert c.execute("SELECT not_after FROM hust_jobs").fetchone()[0] is None


def test_additive_migration_preserves_existing_configuration_and_jobs(tmp_path):
    from packages.core.hustrun import SCHEMA

    s = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900)
    db = Database(s.database_path)
    db.execute_script(SCHEMA)
    with db.transaction() as c:
        assert "not_after" not in {r["name"] for r in c.execute("PRAGMA table_info(hust_jobs)")}
        c.execute("INSERT INTO hust_users(bot,qq,auto,clock) VALUES(800,900,1,'10:00')")
        c.execute("INSERT INTO hust_jobs(bot,qq,day,state) VALUES(800,900,'2026-11-07','accepted')")
    store = HustStore(s, db)
    HustStore(s, db)
    assert store.user(900)["clock"] == "10:00" and store.user(900)["auto"] == 1
    with db.transaction() as c:
        row = c.execute("SELECT state,not_after FROM hust_jobs").fetchone()
        assert row["state"] == "accepted" and row["not_after"] is None
        assert len([r for r in c.execute("PRAGMA table_info(hust_jobs)") if r["name"] == "not_after"]) == 1


def test_waiting_job_cannot_upload_after_switching_campus_account(setup, monkeypatch):
    import sys
    from services.hustrun import runner
    import hustrun.pipeline as pipeline

    s, db, store, clock, _ = setup
    job_id = store.enqueue(900, "scheduled")
    with db.transaction() as c:
        c.execute("UPDATE hust_jobs SET state='running' WHERE id=?", (job_id,))
    store.login_saved(900, 1, "other-synthetic-account", "U***02", stamp(day=12))
    monkeypatch.setattr(runner, "Settings", lambda: s)
    monkeypatch.setattr(sys, "argv", ["runner", str(job_id)])
    monkeypatch.setattr(
        pipeline,
        "prepare_route",
        lambda *a, **k: pytest.fail("Account mismatch must stop before campus API calls"),
    )
    runner.main()
    assert store.jobs(900, job_id)[0]["state"] == "cancelled"
