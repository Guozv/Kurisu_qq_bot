"""Deployment keeps QQ login intact and coordinates bounded maintenance leases."""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from packages.core.config import Settings
from packages.core.db import Database
from scripts import manage


def test_maintenance_ownership_and_clear_prevent_stale_renewal(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    monkeypatch.setattr(manage, "Settings", lambda: settings)
    db = Database(settings.database_path)
    assert manage.qq_maintenance(300, owner="release-a")
    state = db.get_state("qq_supervisor", "maintenance")
    assert state["until"] > time.time() and state["reason"] == "deployment"
    assert not manage.qq_maintenance(300, owner="release-b")
    assert not manage.qq_maintenance(clear=True, owner="release-b")
    assert manage.qq_maintenance(300, owner="release-a", renew=True)
    assert manage.qq_maintenance(clear=True, owner="release-a")
    assert db.get_state("qq_supervisor", "maintenance")["until"] == 0
    assert not manage.qq_maintenance(300, owner="release-a", renew=True)
    assert manage.qq_maintenance(60)
    assert manage.qq_maintenance(clear=True)


@pytest.mark.parametrize("seconds", [-1, 0, 86401])
def test_maintenance_duration_must_be_bounded(seconds):
    with pytest.raises(ValueError):
        manage.qq_maintenance(seconds)


async def test_host_status_probes_internal_qq_through_container_without_leaking_extra_fields(tmp_path, monkeypatch, capsys):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    monkeypatch.setattr(manage, "Settings", lambda: settings)
    monkeypatch.setattr(manage, "ROOT", tmp_path)
    (tmp_path / "compose.yaml").write_text("services: {}")
    commands = []

    class FakeProcess:
        returncode = 0

        async def communicate(self):
            data = {"ready": True, "status": "online", "reason": "qq_online", "heartbeat_age_seconds": 3,
                    "password": "must-not-print"}
            return json.dumps(data).encode(), b"ignored-private-stderr"

    async def spawn(*args, **kwargs):
        commands.append(args)
        return FakeProcess()

    monkeypatch.setattr(manage.asyncio, "create_subprocess_exec", spawn)
    await manage.qq_status()
    output = capsys.readouterr().out
    assert json.loads(output)["probe"]["ready"] is True
    assert "must-not-print" not in output and "ignored-private-stderr" not in output
    assert commands[0][-6:] == ("exec", "-T", "qqbot", "python", "-m", "packages.core.qq_probe")


def fake_project(tmp_path):
    root = Path(__file__).resolve().parents[1]
    project = tmp_path / "project"
    (project / "deploy").mkdir(parents=True)
    for name in ("release.sh", "rollback.sh"):
        shutil.copyfile(root / "deploy" / name, project / "deploy" / name)
    previous = "20261101T000000Z"
    (project / ".env").write_text(f"RELEASE_TAG={previous}\nNAPCAT_IMAGE=unchanged-image\n", encoding="utf-8")
    archive = project / "data" / "releases" / previous
    archive.mkdir(parents=True)
    (archive / "source.tar.gz").write_bytes(b"snapshot")
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    operations = tmp_path / "operations.jsonl"
    python = fakebin / "python-proxy"
    python.write_text(f"#!{sys.executable}\n" + '''import json,os,sys
from pathlib import Path
args=sys.argv[1:]
with open(os.environ['OPS_LOG'],'a') as out:out.write(json.dumps(['python',*args])+'\\n')
if args[:2]==['-m','scripts.manage']:sys.exit(0)
os.execv(sys.executable,[sys.executable,*args])
''', encoding="utf-8")
    docker = fakebin / "docker"
    docker.write_text(f"#!{sys.executable}\n" + '''import json,os,sys
from pathlib import Path
args=sys.argv[1:]
with open(os.environ['OPS_LOG'],'a') as out:out.write(json.dumps(['docker',*args])+'\\n')
if args[:2]==['compose','build'] and os.environ.get('FAIL_BUILD')=='1':sys.exit(1)
if args[:2]==['image','inspect'] and args[-1].startswith('kurisu-bilibili:') and os.environ.get('MISSING_BILI_IMAGE')=='1':sys.exit(1)
if args[:2]==['image','inspect'] and args[-1].startswith('kurisu-pixiv:') and os.environ.get('MISSING_PIXIV_IMAGE')=='1':sys.exit(1)
if args==['compose','ps','-q','bilibili'] and os.environ.get('PRESERVE_BILIBILI_CONTAINER')=='1':print('existing-bilibili-container')
if args[:2]==['inspect','--format'] and args[-1]=='existing-bilibili-container':print('sha256:retained-bilibili')
if args[:2]==['compose','up'] and os.environ.get('FAIL_UP_ONCE')=='1':
    marker=Path(os.environ['OPS_LOG']+'.failed')
    if not marker.exists():marker.write_text('failed');sys.exit(1)
''', encoding="utf-8")
    for path in (python, docker):
        path.chmod(0o755)
    env = {**os.environ, "PYTHON_BIN": str(python), "PATH": str(fakebin) + os.pathsep + os.environ["PATH"],
           "OPS_LOG": str(operations)}
    return project, env, operations, previous


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_release_targets_only_selected_app_and_always_clears_maintenance(tmp_path):
    project, env, log, previous = fake_project(tmp_path)
    result = subprocess.run(["bash", "deploy/release.sh", "qqbot"], cwd=project, env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    commands = records(log)
    ups = [c for c in commands if c[0:3] == ["docker", "compose", "up"]]
    assert len(ups) == 1 and ups[0][-1] == "qqbot"
    assert all("napcat" not in c for c in commands if c[0] == "docker")
    assert ["docker", "compose", "build", "qqbot", "chatgpt-web"] in commands
    maintenance = [c for c in commands if c[0:4] == ["python", "-m", "scripts.manage", "qq-maintenance"]]
    assert "--seconds" in maintenance[0] and "--clear" in maintenance[-1]
    assert f"RELEASE_TAG={previous}" not in (project / ".env").read_text()
    assert "NAPCAT_IMAGE=unchanged-image" in (project / ".env").read_text()


@pytest.mark.parametrize("failure", ["FAIL_BUILD", "FAIL_UP_ONCE"])
def test_failed_release_restores_tag_and_only_rolls_back_requested_app(tmp_path, failure):
    project, env, log, previous = fake_project(tmp_path)
    result = subprocess.run(["bash", "deploy/release.sh", "qqbot"], cwd=project, env={**env, failure: "1"},
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 1
    assert f"RELEASE_TAG={previous}" in (project / ".env").read_text()
    commands = records(log)
    ups = [c for c in commands if c[:3] == ["docker", "compose", "up"]]
    assert ups and all(c[-1] == "qqbot" for c in ups)
    assert all("napcat" not in c for c in commands if c[0] == "docker")
    assert any(c[:4] == ["python", "-m", "scripts.manage", "qq-maintenance"] and "--clear" in c for c in commands)


def test_rollback_default_explicitly_lists_application_services_without_napcat(tmp_path):
    project, env, log, previous = fake_project(tmp_path)
    result = subprocess.run(["bash", "deploy/rollback.sh", previous], cwd=project, env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    commands = records(log)
    ups = [c for c in commands if c[:3] == ["docker", "compose", "up"]]
    assert len(ups) == 1
    assert ups[0][-9:] == ["qqbot", "gmail", "ddl", "steam", "maintenance", "chatgpt-web", "bilibili", "pixiv", "hustrun"]
    assert "napcat" not in ups[0]
    assert any(c[:4] == ["python", "-m", "scripts.manage", "qq-maintenance"] and "--clear" in c for c in commands)


def test_default_release_rejects_qq_service_recreation_before_any_docker_call(tmp_path):
    project, env, log, _ = fake_project(tmp_path)
    result = subprocess.run(["bash", "deploy/release.sh", "napcat"], cwd=project, env=env,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == 2
    assert not records(log)


def test_bilibili_release_waits_for_bot_migration_before_worker_start(tmp_path):
    project, env, log, _ = fake_project(tmp_path)
    result = subprocess.run(["bash", "deploy/release.sh", "qqbot", "bilibili"], cwd=project, env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    commands = records(log)
    assert ["docker", "compose", "build", "qqbot", "chatgpt-web", "bilibili"] in commands
    ups = [c for c in commands if c[:3] == ["docker", "compose", "up"]]
    assert len(ups) == 2 and ups[0][-1] == "qqbot" and ups[1][-1] == "bilibili"
    assert all("napcat" not in c for c in commands if c[0] == "docker")


def test_explicit_bilibili_rollback_checks_retained_image(tmp_path):
    project, env, log, previous = fake_project(tmp_path)
    result = subprocess.run(["bash", "deploy/rollback.sh", previous, "bilibili"], cwd=project, env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    commands = records(log)
    assert ["docker", "image", "inspect", "kurisu-bilibili:" + previous] in commands
    assert [c for c in commands if c[:3] == ["docker", "compose", "up"]][0][-1] == "bilibili"


def test_rollback_before_media_stops_producer_and_cancels_only_pending_media(tmp_path):
    project, env, log, previous = fake_project(tmp_path)
    directory = project / "data"
    db = Database(directory / "bot.sqlite3")
    db.enqueue("bili:queued", "private", 900, "{}", message_format="video")
    db.enqueue("bili:uncertain", "private", 900, "{}", message_format="file")
    db.enqueue("gmail:keep", "private", 900, "mail")
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='uncertain' WHERE dedupe_key='bili:uncertain'")
    env = {**env, "MISSING_BILI_IMAGE": "1", "DATA_DIR": str(directory),
           "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    result = subprocess.run(["bash", "deploy/rollback.sh", previous], cwd=project, env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    commands = records(log)
    stop = commands.index(["docker", "compose", "stop", "bilibili"])
    assert stop < next(i for i, c in enumerate(commands) if c[:3] == ["docker", "compose", "up"])
    with db.transaction() as conn:
        statuses = dict(conn.execute("SELECT dedupe_key,status FROM outbox"))
    assert statuses == {"bili:queued": "cancelled", "bili:uncertain": "uncertain", "gmail:keep": "pending"}


def test_first_bilibili_release_failure_restores_bot_without_starting_other_services(tmp_path):
    project, env, log, previous = fake_project(tmp_path)
    env = {**env, "MISSING_BILI_IMAGE": "1", "FAIL_UP_ONCE": "1", "DATA_DIR": str(project / "data"),
           "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    result = subprocess.run(["bash", "deploy/release.sh", "qqbot", "bilibili"], cwd=project, env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 1, result.stderr
    assert f"RELEASE_TAG={previous}" in (project / ".env").read_text()
    commands = records(log)
    ups = [c for c in commands if c[:3] == ["docker", "compose", "up"]]
    assert len(ups) == 2 and all(c[-1] == "qqbot" for c in ups)
    assert ["docker", "compose", "stop", "bilibili"] in commands
    assert all("napcat" not in c for c in commands if c[0] == "docker")


def test_pixiv_release_waits_for_bot_before_starting_download_service(tmp_path):
    project, env, log, _ = fake_project(tmp_path)
    result = subprocess.run(["bash", "deploy/release.sh", "qqbot", "pixiv"], cwd=project, env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    commands = records(log)
    assert ["docker", "compose", "build", "qqbot", "chatgpt-web", "pixiv"] in commands
    ups = [c for c in commands if c[:3] == ["docker", "compose", "up"]]
    assert [c[-1] for c in ups] == ["qqbot", "pixiv"]
    assert all("napcat" not in c for c in commands if c[0] == "docker")


def test_rollback_before_pixiv_cancels_only_unsent_images_and_preserves_video(tmp_path):
    project, env, log, previous = fake_project(tmp_path)
    directory = project / "data"
    db = Database(directory / "bot.sqlite3")
    for key, mode in [("pixiv:queued", "image"), ("pixiv:uncertain", "image_forward"), ("bili:keep", "video")]:
        db.enqueue(key, "private", 900, "{}", message_format=mode)
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='uncertain' WHERE dedupe_key='pixiv:uncertain'")
    env = {**env, "MISSING_PIXIV_IMAGE": "1", "DATA_DIR": str(directory),
           "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    result = subprocess.run(["bash", "deploy/rollback.sh", previous], cwd=project, env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    commands = records(log)
    assert ["docker", "compose", "stop", "pixiv"] in commands
    assert ["docker", "compose", "stop", "bilibili"] not in commands
    with db.transaction() as conn:
        states = dict(conn.execute("SELECT dedupe_key,status FROM outbox"))
    assert states == {"pixiv:queued": "cancelled", "pixiv:uncertain": "uncertain", "bili:keep": "pending"}


def test_first_pixiv_release_failure_restores_requested_bot_only(tmp_path):
    project, env, log, previous = fake_project(tmp_path)
    env = {**env, "MISSING_PIXIV_IMAGE": "1", "FAIL_UP_ONCE": "1", "DATA_DIR": str(project / "data"),
           "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    result = subprocess.run(["bash", "deploy/release.sh", "qqbot", "pixiv"], cwd=project, env=env,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 1 and f"RELEASE_TAG={previous}" in (project / ".env").read_text()
    commands = records(log)
    assert ["docker", "compose", "stop", "pixiv"] in commands
    assert all(c[-1] == "qqbot" for c in commands if c[:3] == ["docker", "compose", "up"])


def test_pixiv_release_retains_untouched_bilibili_image_for_default_rollback(tmp_path):
    project, env, log, _ = fake_project(tmp_path)
    result = subprocess.run(["bash", "deploy/release.sh", "qqbot", "pixiv"], cwd=project,
                            env={**env, "PRESERVE_BILIBILI_CONTAINER": "1"}, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    commands = records(log)
    aliases = [c for c in commands if c[:3] == ["docker", "image", "tag"]]
    assert len(aliases) == 1 and aliases[0][3] == "sha256:retained-bilibili"
    assert aliases[0][4].startswith("kurisu-bilibili:")
    assert all(c[-1] != "bilibili" for c in commands if c[:3] == ["docker", "compose", "up"])
