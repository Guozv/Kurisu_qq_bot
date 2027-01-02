"""Exercise real SQLite transactions without invoking any model."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from threading import Barrier

import pytest

from packages.core.db import Database
from packages.core.model_center.meter import finish_qoder, qoder_counts, record, reserve_qoder, usage
from packages.core.model_center.qoder import QoderError

DAY = 86400
MIDNIGHT = datetime.fromisoformat("2026-12-31T00:00:00+08:00").timestamp()
NOW = MIDNIGHT + 3600
BOT = 101


@pytest.fixture
def db(tmp_path):
    db = Database(tmp_path / "usage.db")
    for bot in (BOT, 102):
        db.set_state("model_limits", str(bot), {"daily": 80, "hourly": 20})
    return db


def counts(db, now=NOW):
    with closing(db.connect()) as conn:
        return qoder_counts(conn, now=now)


def blocked(db, code, now=NOW, bot=BOT):
    with pytest.raises(QoderError) as caught:
        reserve_qoder(db, bot, now=now)
    assert caught.value.code == code


def sample(db, *, bot=BOT, **overrides):
    options = dict(
        task="chat.direct",
        scope="group:8",
        provider="qoder_cn",
        model="m1",
        outcome="ok",
        elapsed_ms=100,
        now=NOW,
    )
    record(db, bot, **(options | overrides))


def stats(db, scope="global", days=1, *, bot=BOT, now=NOW):
    with closing(db.connect()) as conn:
        return usage(conn, bot, scope, days, now=now)


@pytest.mark.parametrize(
    "limits",
    [
        {},
        [],
        {"daily": 0, "hourly": 10},
        {"daily": 20, "hourly": -1},
        {"daily": 2, "hourly": 0},
        {"daily": "100", "hourly": 1},
        {"daily": True, "hourly": 1},
        {"hourly": 1},
    ],
)
def test_missing_or_malformed_limits_are_closed(db, limits):
    db.set_state("model_limits", str(BOT), limits)
    blocked(db, "qoder_disabled")
    blocked(db, "qoder_disabled", bot=103)
    with db.transaction() as conn:
        conn.execute("UPDATE state SET value='not json' WHERE namespace='model_limits'")
    blocked(db, "qoder_disabled")
    assert counts(db) == dict(daily=0, hourly=0, active=0)


def test_concurrent_admission_shares_two_slots_across_bots(db):
    barrier = Barrier(10)

    def compete(n):
        barrier.wait(timeout=10)
        try:
            return reserve_qoder(db, BOT + n % 2, now=NOW)
        except QoderError as error:
            return error.code

    with ThreadPoolExecutor(10) as pool:
        attempts = list(pool.map(compete, range(10)))
    assert attempts.count("qoder_busy") == 8
    tokens = set(attempts) - {"qoder_busy"}
    assert len(tokens) == 2
    assert counts(db) == dict(daily=2, hourly=2, active=2)
    assert stats(db) == {}  # Reservation alone is not a model call.
    for token in tokens:
        finish_qoder(db, token, now=NOW)
    assert counts(db) == dict(daily=2, hourly=2, active=0)


def test_concurrent_last_quota_slot_cannot_be_double_spent(db):
    db.set_state("model_limits", str(BOT), {"daily": 1, "hourly": 2})

    def attempt(_):
        try:
            token = reserve_qoder(db, BOT, now=NOW)
        except QoderError as error:
            return error.code
        finish_qoder(db, token, now=NOW)
        return "ok"

    with ThreadPoolExecutor(6) as pool:
        attempts = list(pool.map(attempt, range(12)))
    assert attempts.count("ok") == 1 and attempts.count("qoder_daily_limit") == 11
    assert counts(db) == dict(daily=1, hourly=1, active=0)


def test_explicit_pre_dispatch_cancellation_is_the_only_refund(db):
    token = reserve_qoder(db, BOT, now=NOW)
    finish_qoder(db, token, sent=False, now=NOW)
    finish_qoder(db, token, sent=False, now=NOW)
    assert counts(db) == dict(daily=0, hourly=0, active=0)
    for sent in (True, None, "timeout"):
        token = reserve_qoder(db, BOT, now=NOW)
        finish_qoder(db, token, sent=sent, now=NOW)
        finish_qoder(db, token, sent=False, now=NOW)
    assert counts(db) == dict(daily=3, hourly=3, active=0)
    token = reserve_qoder(db, BOT, now=NOW)
    assert counts(db, NOW + 200) == dict(daily=4, hourly=4, active=0)
    finish_qoder(db, token, sent=False, now=NOW + 201)
    assert counts(db, NOW + 201) == dict(daily=4, hourly=4, active=0)


def test_beijing_boundaries_live_limits_and_cross_bot_consumption(db):
    db.set_state("model_limits", str(BOT), {"daily": 2, "hourly": 1})
    token = reserve_qoder(db, 102, now=NOW - 0.1)
    finish_qoder(db, token, now=NOW - 0.1)
    blocked(db, "qoder_hourly_limit", NOW - 0.01)
    assert counts(db) == dict(daily=1, hourly=0, active=0)
    finish_qoder(db, reserve_qoder(db, BOT, now=NOW), now=NOW)
    blocked(db, "qoder_daily_limit", MIDNIGHT + DAY - 0.1)
    db.set_state("model_limits", str(BOT), {"daily": 3, "hourly": 1})
    token = reserve_qoder(db, BOT, now=MIDNIGHT + DAY - 0.01)
    assert counts(db, MIDNIGHT + DAY) == dict(daily=0, hourly=0, active=1)
    finish_qoder(db, token, now=MIDNIGHT + DAY)
    reserve_qoder(db, BOT, now=MIDNIGHT + DAY)
    with closing(db.connect()) as conn:
        assert conn.execute("SELECT count(*) FROM model_reservations").fetchone()[0] == 1


def test_crash_lease_expires_even_across_midnight_and_cleanup_preserves_other_providers(db):
    with db.transaction() as conn:
        conn.execute("INSERT INTO model_reservations VALUES('other','qwen',?,?)", (MIDNIGHT - DAY, 0))
    for _ in range(2):
        reserve_qoder(db, BOT, now=MIDNIGHT - 1)
    blocked(db, "qoder_busy", MIDNIGHT)
    assert counts(db, MIDNIGHT + 198) == dict(daily=0, hourly=0, active=2)
    reserve_qoder(db, BOT, now=MIDNIGHT + 199)
    assert counts(db, MIDNIGHT + 199) == dict(daily=1, hourly=1, active=1)
    with closing(db.connect()) as conn:
        assert sorted(row[0] for row in conn.execute("SELECT provider FROM model_reservations")) == [
            "qoder_cn",
            "qwen",
        ]


def test_counts_and_latency_distribution_by_scope_task_and_model(db):
    for n in range(1, 21):
        sample(
            db,
            elapsed_ms=n,
            first_ms=0 if n == 1 else n if n < 4 else None,
            input_tokens=n,
            output_tokens=0,
            outcome="ok" if n != 1 else "timeout",
            revision=17,
        )
    sample(db, model="m2", elapsed_ms=100, scope="group:9", fallback=True)
    sample(db, provider="gpt", model="g1", elapsed_ms=50, scope="group:9", outcome="success")
    sample(db, task="private.agent", scope="private", outcome="cancelled")
    sample(db, bot=102, elapsed_ms=101)
    assert counts(db) == dict(daily=0, hourly=0, active=0)
    first_group = dict(
        calls=20,
        failures=1,
        fallbacks=0,
        input=210,
        output=0,
        p50_ms=10,
        p95_ms=19,
        first_ms=3,
        first_p50_ms=2,
    )
    expected = dict(first_group, provider="qoder_cn", model="m1")
    assert stats(db, "group:8") == {"chat.direct": dict(first_group, providers=[expected])}
    assert stats(db, "source:8") == {}
    assert stats(db, "group:9")["chat.direct"]["input"] is None
    assert stats(db, "private")["private.agent"]["failures"] == 1
    assert stats(db, bot=102)["chat.direct"]["calls"] == 1
    all_calls = stats(db)["chat.direct"]
    providers = all_calls.pop("providers")
    assert all_calls == dict(first_group, calls=22, fallbacks=1, p50_ms=11, p95_ms=50)
    assert [(p["provider"], p["model"]) for p in providers] == [
        ("gpt", "g1"),
        ("qoder_cn", "m1"),
        ("qoder_cn", "m2"),
    ]
    assert providers[1] == expected
    assert providers[2]["fallbacks"] == 1 and providers[2]["first_ms"] is None
    with closing(db.connect()) as conn:
        assert conn.execute("SELECT count(*) FROM model_calls WHERE revision=17").fetchone()[0] == 20


def test_calendar_windows_and_pruning_are_bot_local(db):
    old = MIDNIGHT - 29 * DAY - 0.01
    sample(db, bot=102, now=old)
    for at in (
        old,
        MIDNIGHT - 29 * DAY,
        MIDNIGHT - 6 * DAY - 0.01,
        MIDNIGHT - 6 * DAY,
        MIDNIGHT - 0.01,
        MIDNIGHT,
        NOW,
        NOW + 1,
    ):
        sample(db, now=at)
    for days, expected in ((1, 2), (7, 4), (30, 6)):
        assert stats(db, days=days)["chat.direct"]["calls"] == expected
    with closing(db.connect()) as conn:
        assert conn.execute("SELECT count(*) FROM model_calls WHERE bot=?", (BOT,)).fetchone()[0] == 7
        assert conn.execute("SELECT count(*) FROM model_calls WHERE bot=102").fetchone()[0] == 1
    for days in (0, True, 31):
        with pytest.raises(ValueError):
            stats(db, days=days)


def test_metadata_is_content_free_and_invalid_measurements_stay_unknown(db):
    sample(
        db,
        model="sk-fake-secret",
        outcome="exception body private",
        input_tokens=True,
        output_tokens=-1,
        first_ms=float("nan"),
        revision=2**63,
        provider="unknown secret",
    )
    sample(db, task="raw user text")
    sample(db, scope="private:owner-secret")
    with closing(db.connect()) as conn:
        records = [dict(row) for row in conn.execute("SELECT * FROM model_calls")]
    assert len(records) == 1
    row = records[0]
    assert "secret" not in repr(row) and "private" not in repr(row)
    assert row["outcome"] == "error" and row["provider"] == "unknown" and row["model"] == ""
    assert row["first_ms"] is row["input"] is row["output"] is None
    assert row["revision"] == 0


def test_diagnostics_never_interrupt_delivery_and_admission_fails_closed(db):
    with db.transaction() as conn:
        conn.execute("DROP TABLE model_calls")
        conn.execute("DROP TABLE model_reservations")
    sample(db)
    blocked(db, "qoder_unavailable")


def test_settlement_write_failure_keeps_charge_and_does_not_prompt_retry(db):
    token = reserve_qoder(db, BOT, now=NOW)
    with db.transaction() as conn:
        conn.execute("""CREATE TRIGGER fail_settlement BEFORE UPDATE ON model_reservations
                        BEGIN SELECT RAISE(ABORT, 'write failed'); END""")
    finish_qoder(db, token, now=NOW)
    assert counts(db) == dict(daily=1, hourly=1, active=1)
    assert counts(db, NOW + 200) == dict(daily=1, hourly=1, active=0)


def test_parallel_records_never_overwrite_counts(db):
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda n: sample(db, input_tokens=n, output_tokens=2, fallback=n % 2 == 0), range(64)))
    row = stats(db)["chat.direct"]
    assert (row["calls"], row["input"], row["output"], row["fallbacks"]) == (64, 2016, 128, 32)
