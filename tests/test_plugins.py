import asyncio
from types import SimpleNamespace

from apps.qqbot.background import run_plugin_task
from apps.qqbot.registry import BackgroundTaskSpec, PluginSpec, load_plugins
from packages.core.db import Database


async def test_registered_background_task_stops_work_when_feature_disabled(tmp_path):
    db = Database(tmp_path / "bot.db")
    calls = []

    async def callback(app):
        calls.append(1)

    spec = PluginSpec("example", "example", {}, None)
    task = BackgroundTaskSpec("counter", 0.01, callback)
    running = asyncio.create_task(run_plugin_task(SimpleNamespace(db=db), spec, task))
    try:
        for _ in range(50):
            if calls:
                break
            await asyncio.sleep(0.002)
        assert calls
        db.set_state("features", "example", False)
        count = len(calls)
        await asyncio.sleep(0.04)
        assert len(calls) == count
        assert db.get_state("health", "plugin:example:counter")["status"] == "disabled"
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


def test_ping_needs_no_idle_job():
    plugins = {p.name: p for p in load_plugins()}
    assert "ping" in plugins["example"].commands
    assert not plugins["example"].background_tasks
    assert plugins["management"].background_tasks
    assert plugins["ddl"].owner_only and plugins["ddl"].private_only
