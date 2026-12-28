import sqlite3

import pytest

from packages.core import ai_egress as ai
from packages.core.db import Database
from scripts import ai_egress_supervisor as service


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(ai, "_required", False)
    monkeypatch.setattr(ai, "_db", None)
    database = Database(tmp_path / "test.sqlite3")
    ai.configure(database, tmp_path)
    return database


def activate(db):
    db.set_state(ai.NS, "policy", {"verified": True, "generation": 1, "paused": False})


def test_fail_closed_when_policy_is_lost_or_malformed(db, tmp_path, monkeypatch):
    assert ai.route() == (None, 0)
    assert ai.status(db)["mode"] == "legacy"
    with pytest.raises(ValueError):
        ai.command(db, "resume")
    activate(db)
    assert ai.route() == (ai.PROXY, 1)
    with db.transaction() as c:
        c.execute("DELETE FROM state")
    with pytest.raises(ai.GPTFailure):
        ai.route()
    (tmp_path / ai.MARKER).touch()
    ai.configure(db, tmp_path)
    with pytest.raises(ai.GPTFailure):
        ai.route()
    for policy in ({}, {"verified": 1, "paused": False, "generation": 12}, False):
        db.set_state(ai.NS, "policy", policy)
        with pytest.raises(ai.GPTFailure):
            ai.route()

    def inaccessible(*args):
        raise sqlite3.OperationalError()

    monkeypatch.setattr(db, "get_state", inaccessible)
    with pytest.raises(ai.GPTFailure):
        ai.route()


def test_standalone_clients_cannot_use_grant_without_policy(db, tmp_path, monkeypatch):
    monkeypatch.setattr(ai, "_db", None)
    (tmp_path / ai.MARKER).touch()
    ai.guard_directory(tmp_path)
    with pytest.raises(ai.GPTFailure):
        ai.route()


def test_network_actions_and_late_completions(db):
    activate(db)
    with pytest.raises(ValueError):
        ai.command(db, "activate")
    assert ai.command(db, "test")["pending"] == "test"
    old = db.get_state(ai.NS, "request")
    with pytest.raises(ValueError):
        ai.command(db, "restart")
    assert ai.command(db, "pause")["paused"]
    with pytest.raises(ai.GPTFailure):
        ai.route()
    with pytest.raises(ValueError):
        ai.command(db, "test")
    assert ai.command(db, "resume")["pending"] == "resume"
    service.record(db, old, False, False)
    assert ai.status(db)["pending"] == "resume"
    service.record(db, db.get_state(ai.NS, "request"), True, False)
    assert ai.command(db, "restart")["pending"] == "restart"
    service.record(db, db.get_state(ai.NS, "request"), True, True)
    assert ai.status(db)["healthy"]
    assert ai.route() == (ai.PROXY, 4)


def test_logical_counts_expire_and_do_not_store_details(db, monkeypatch):
    activate(db)
    now = 200000
    monkeypatch.setattr(ai.time, "time", lambda: now)
    ai.observe(ok=False, reused=False, kind="private-test-detail", tls_ms=700)
    ai.observe(ok=True, reused=True, first_ms=400)
    status = ai.status(db)
    assert status["requests"] == 2 and status["successes"] == status["reused"] == 1
    assert status["first_ms"] == 400 and status["tls_ms"] == 700
    assert "private-test-detail" not in str(status)
    now += 86400
    assert ai.status(db)["requests"] == 0
    ai.observe(ok=True, reused=False)
    assert ai.status(db)["requests"] == 1


def test_never_remove_other_services(monkeypatch):
    monkeypatch.setattr(service, "inspect", lambda name: ["id", "started", "true", "image", "foreign"])
    with pytest.raises(RuntimeError):
        service.remove(service.CORE)
