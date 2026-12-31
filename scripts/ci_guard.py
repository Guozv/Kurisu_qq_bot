"""Opt-in pytest gates for the offline CI jobs. Local pytest stays unchanged."""

import os
from pathlib import Path

import pytest

BROWSER = {
    f"tests/test_workspace_shell.py::test_operator_shell[{width}]" for width in (375, 390, 768, 1360, 1920)
}
CONSOLE = {
    f"tests/test_console_ui.py::test_console_shell[{width}]" for width in (375, 390, 768, 1360, 1920)
}
NATIVE = {"tests/test_term_engine.py::test_real_rust_matches_python_for_unicode_and_random_terms"}


def browser_preflight():
    from importlib.util import find_spec

    if os.getenv("RUN_BROWSER_TESTS") != "1":
        raise RuntimeError("RUN_BROWSER_TESTS=1 is required")
    if find_spec("kurisu_terms") is not None:
        raise RuntimeError("The fallback suite needs an environment without kurisu_terms")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        # Many tests check the full browser path but launch the headless shell.
        if not Path(pw.chromium.executable_path).is_file():
            raise RuntimeError("Missing Chromium executable")
        browser = pw.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            page = browser.new_page()
            page.set_content("<main>offline</main>")
            if page.locator("main").text_content() != "offline":
                raise RuntimeError("Chromium failed its offline DOM check")
        finally:
            browser.close()


def native_preflight():
    from importlib.machinery import EXTENSION_SUFFIXES

    import kurisu_terms
    from packages.core import term_engine

    module = getattr(kurisu_terms, "kurisu_terms", kurisu_terms)
    if not module.__file__.endswith(tuple(EXTENSION_SUFFIXES)):
        raise RuntimeError("Expected a native kurisu_terms extension")
    if term_engine.overlaps(["GPU"], "GPU", "", mode="rust") != [(1, 0)] or term_engine.engine() != "Rust":
        raise RuntimeError("kurisu_terms fell back to Python")


class RequiredTests:
    def __init__(self, required):
        self.required = required
        self.passed = set()
        self.skipped = set()

    def pytest_runtest_logreport(self, report):
        if report.nodeid not in self.required:
            return
        if report.skipped or hasattr(report, "wasxfail"):
            self.skipped.add(report.nodeid)
        elif report.when == "call" and report.passed:
            self.passed.add(report.nodeid)

    def pytest_sessionfinish(self, session, exitstatus):
        missing = (self.required - self.passed) | self.skipped
        if missing:
            reporter = session.config.pluginmanager.get_plugin("terminalreporter")
            if reporter:
                reporter.write_line(
                    "Required tests missing or skipped: " + ", ".join(sorted(missing)), red=True
                )
            if exitstatus == pytest.ExitCode.OK:
                session.exitstatus = pytest.ExitCode.TESTS_FAILED


def pytest_addoption(parser):
    parser.addoption("--require-suite", choices=("browser", "native"))


def pytest_configure(config):
    suite = config.getoption("--require-suite")
    if not suite:
        return
    try:
        if suite == "browser":
            browser_preflight()
        else:
            native_preflight()
    except Exception as exc:
        raise pytest.UsageError(f"{suite} preflight failed: {exc}") from exc
    config.pluginmanager.register(RequiredTests(BROWSER | CONSOLE if suite == "browser" else NATIVE))
