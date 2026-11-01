import json
import subprocess
from types import SimpleNamespace

import pytest

from scripts.manage import runtime_ids


@pytest.mark.parametrize("options,expected", [
    (["name=seccomp,profile=builtin", "name=rootless"], (0, 0)),
    (["name=seccomp,profile=builtin"], (1001, 100)),
])
def test_runtime_ids_follow_daemon_user_namespace(monkeypatch, options, expected):
    monkeypatch.setattr("scripts.manage.subprocess.run", lambda *a, **k: SimpleNamespace(stdout=json.dumps(options)))
    monkeypatch.setattr("scripts.manage.os.getuid", lambda: 1001)
    monkeypatch.setattr("scripts.manage.os.getgid", lambda: 100)
    assert runtime_ids() == expected


def test_preparation_without_docker_uses_native_user_ids(monkeypatch):
    def unavailable(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "docker")
    monkeypatch.setattr("scripts.manage.subprocess.run", unavailable)
    monkeypatch.setattr("scripts.manage.os.getuid", lambda: 1001)
    monkeypatch.setattr("scripts.manage.os.getgid", lambda: 100)
    assert runtime_ids() == (1001, 100)
