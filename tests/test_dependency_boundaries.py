from pathlib import Path

import pytest

from scripts.check_dependency_boundaries import BASELINE, check, scan


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / BASELINE).parent.mkdir()
    (tmp_path / BASELINE).touch()
    (tmp_path / "packages/core").mkdir(parents=True)
    return tmp_path


@pytest.mark.parametrize(
    ("statement", "target"),
    [
        ("import os, apps.qqbot as bot", "apps.qqbot"),
        ("from apps import qqbot as bot", "apps.qqbot"),
        ("from services import admin_web", "services.admin_web"),
        ("from ...apps.qqbot.router import Request as R", "apps.qqbot.router.Request"),
        ("from ...services import admin_web as admin", "services.admin_web"),
        ("from services.admin_web.api import *", "services.admin_web.api.*"),
        ("importlib.import_module('apps.qqbot.router')", "apps.qqbot.router"),
        ("__import__('services.admin_web')", "services.admin_web"),
    ],
)
def test_local_imports_report_file_and_line(project, statement, target, capsys):
    (project / "packages/core/util.py").write_text(f"def work():\n    {statement}\n")
    assert check(project) == 1
    output = capsys.readouterr().out
    assert f"packages/core/util.py -> {target} (lines 2)" in output


def test_ignores_siblings_and_text_without_executing_modules(project):
    (project / "packages/core/util.py").write_text(
        "import apps.qqbot_tools, services.admin_webhooks\n"
        "from . import helper\n"
        "from services.ddl_reminder import ReminderService\n"
        "# import apps.qqbot\n"
        "raise AssertionError('import services.admin_web')\n"
    )
    assert check(project) == 0


def test_nested_packages_and_stubs(project):
    directory = project / "packages/core/nested"
    directory.mkdir()
    (directory / "__init__.pyi").write_text("from apps.qqbot.router import Context, Request\n")
    assert scan(project) == {
        "packages/core/nested/__init__.pyi -> apps.qqbot.router.Context": [1],
        "packages/core/nested/__init__.pyi -> apps.qqbot.router.Request": [1],
    }


def test_baseline_tracks_each_import_and_can_only_shrink(project):
    path = project / "packages/core/util.py"
    baseline = project / BASELINE
    entry = "packages/core/util.py -> apps.qqbot.router.Request\n"
    baseline.write_text(entry)
    source = "from apps.qqbot.router import Request\n"
    path.write_text("\n" + source)
    assert check(project) == 0
    for added in (source, "from apps.qqbot.router import Context\n"):
        path.write_text(source + added)
        assert check(project, prune=True) == 1
        assert baseline.read_text() == entry
    path.write_text("")
    assert check(project) == 1
    assert check(project, prune=True) == 0
    assert baseline.read_text() == ""
    path.write_text(source)
    assert check(project) == 1


def test_renaming_a_file_does_not_transfer_an_allowance(project):
    baseline = project / BASELINE
    baseline.write_text("packages/core/old.py -> services.admin_web\n")
    (project / "packages/core/new.py").write_text("import services.admin_web\n")
    assert check(project, prune=True) == 1
    assert baseline.read_text() == "packages/core/old.py -> services.admin_web\n"
