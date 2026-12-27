import asyncio
import time

HEALTH_WRITE_INTERVAL = 15.0


async def run_plugin_task(app, plugin, task):
    last_state = None
    last_written = 0.0
    while True:
        ev = task.wait_event(app) if callable(task.wait_event) else None
        if isinstance(ev, asyncio.Event):
            # Clear before invoking callback so signals raised during execution
            # (or self-requeue when backlog remains) are never lost.
            ev.clear()
        enabled = app.db.get_state("features", plugin.name, True)
        status = "disabled"
        error = None
        if enabled or task.run_when_disabled:
            try:
                agent = getattr(app, "personal", None)
                if agent and plugin.name in {"cs", "tibo"}:
                    with agent.metrics.track("monitor"):
                        await task.callback(app)
                else:
                    await task.callback(app)
                if enabled:
                    status = "ok"
            except Exception as exc:
                status, error = "error", type(exc).__name__
        state = (status, error)
        now_mono = time.monotonic()
        if state != last_state or now_mono - last_written >= HEALTH_WRITE_INTERVAL:
            app.db.set_state("health", f"plugin:{plugin.name}:{task.name}",
                             {"at": time.time(), "status": status, "error": error})
            last_state = state
            last_written = now_mono
        ev = task.wait_event(app) if callable(task.wait_event) else None
        if isinstance(ev, asyncio.Event):
            if ev.is_set():
                await asyncio.sleep(0)
            else:
                try:
                    await asyncio.wait_for(ev.wait(), timeout=task.interval_seconds)
                except TimeoutError:
                    pass
        else:
            await asyncio.sleep(task.interval_seconds)
