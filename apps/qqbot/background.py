import asyncio
import time


async def run_plugin_task(app, plugin, task):
    while True:
        enabled = app.db.get_state("features", plugin.name, True)
        status = "disabled"
        error = None
        if enabled or task.run_when_disabled:
            try:
                await task.callback(app)
                if enabled:
                    status = "ok"
            except Exception as exc:
                status, error = "error", type(exc).__name__
        app.db.set_state("health", f"plugin:{plugin.name}:{task.name}",
                         {"at": time.time(), "status": status, "error": error})
        await asyncio.sleep(task.interval_seconds)
