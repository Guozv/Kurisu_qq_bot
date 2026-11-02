import json
import stat

import pytest

from packages.core.db import Database
from services.qq_supervisor.__main__ import acquire_lock, observation_report, prepare_mail
from services.qq_supervisor.controller import SCHEMA


def test_mail_template_is_private_and_existing_authorization_is_preserved(tmp_path):
    prepare_mail(tmp_path)
    path = tmp_path / "secrets" / "qq-alert-mail.env"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    text = path.read_text()
    assert "SMTP_AUTH_CODE=\n" in text and "MAIL_TO=1602427689@qq.com" in text
    path.write_text("SMTP_AUTH_CODE=synthetic-existing-code\n")
    prepare_mail(tmp_path)
    assert path.read_text() == "SMTP_AUTH_CODE=synthetic-existing-code\n"


def test_process_lock_rejects_concurrent_supervisors_and_releases_cleanly(tmp_path):
    first = acquire_lock(tmp_path)
    with pytest.raises(RuntimeError):
        acquire_lock(tmp_path)
    first.close()
    second = acquire_lock(tmp_path)
    second.close()


def test_process_lock_rejects_symlink(tmp_path):
    (tmp_path / "data").mkdir()
    target = tmp_path / "other"
    target.write_text("preserve")
    (tmp_path / "data" / "qq-supervisor.lock").symlink_to(target)
    with pytest.raises(OSError):
        acquire_lock(tmp_path)
    assert target.read_text() == "preserve"


def test_report_does_not_treat_monitor_downtime_as_online(tmp_path):
    db = Database(tmp_path / "db.sqlite3")
    db.execute_script(SCHEMA)
    with db.transaction() as conn:
        for at, kind in ((0, "online"), (15, "online"), (3600, "online"), (3615, "unknown")):
            conn.execute("INSERT INTO qq_observations(at,kind,reason,source_at,details) VALUES(?,?,?,?,?)",
                         (at, kind, "synthetic", None, "{}"))
    report = observation_report(db, hours=2, now=3630)
    assert report["observed_seconds"] == 75
    assert report["online_seconds"] == 60
    assert report["unknown_seconds"] == 7200 - 75
    assert report["observation_window_covered"] is False


def test_empty_report_cannot_claim_48_hour_acceptance(tmp_path):
    db = Database(tmp_path / "db.sqlite3")
    db.execute_script(SCHEMA)
    report = observation_report(db, now=200000)
    assert report["samples"] == 0 and report["online_seconds"] == 0
    assert not report["observation_window_covered"]
    assert json.loads(json.dumps(report))["unknown_seconds"] == 48 * 3600
