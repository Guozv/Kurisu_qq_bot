import asyncio
import logging
import time

HEALTH_WRITE_INTERVAL = 15.0
log = logging.getLogger(__name__)


async def supervise(db, name, factory, *, minimum=2.0):
    """Supervise a permanent loop, never a one-shot job or an individual send."""
    delay = minimum
    while True:
        started = time.monotonic()
        try:
            await factory()
            reason = "UnexpectedExit"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            reason = type(exc).__name__
        if time.monotonic() - started >= 60:
            delay = minimum
        log.warning("Restarting background task %s (%s)", name, reason)
        try:
            db.set_state("supervision", name, {"at": time.time(), "error": reason})
        except Exception as exc:
            log.warning("Task report deferred (%s)", type(exc).__name__)
        await asyncio.sleep(delay)
        delay = min(60.0, 2 * delay)


def permanent(db, name, factory):
    return asyncio.create_task(supervise(db, name, factory), name=name)



async def run_plugin_task(app, plugin, task):
    last_state = None
    last_written = 0.0
    failures = 0
    while True:
        ev = task.wait_event(app) if callable(task.wait_event) else None
        if isinstance(ev, asyncio.Event):
            # Clear before invoking callback so signals raised during execution
            # (or self-requeue when backlog remains) are never lost.
            ev.clear()
        try:
            enabled = app.db.get_state("features", plugin.name, True)
        except Exception as exc:
            # Never assume permission on a failed read, even for a wake event.
            failures = min(failures + 1, 6)
            log.warning("Plugin settings unavailable: %s (%s)", plugin.name, type(exc).__name__)
            await asyncio.sleep(min(60, 2 ** (failures - 1)))
            continue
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
            try:
                app.db.set_state("health", f"plugin:{plugin.name}:{task.name}",
                                 {"at": time.time(), "status": status, "error": error})
            except Exception as exc:
                # Health storage must not trigger an immediate replay of a completed callback.
                log.warning("Plugin health unavailable: %s (%s)", plugin.name, type(exc).__name__)
            else:
                last_state = state
                last_written = now_mono
        failures = min(failures + 1, 6) if error else 0
        if failures:
            backoff = min(60, 2 ** (failures - 1))
            await asyncio.sleep(backoff)
        else:
            backoff = 0
        ev = task.wait_event(app) if callable(task.wait_event) else None
        if isinstance(ev, asyncio.Event):
            if ev.is_set():
                await asyncio.sleep(0)
            else:
                try:
                    await asyncio.wait_for(ev.wait(), timeout=max(0, task.interval_seconds - backoff))
                except TimeoutError:
                    pass
        else:
            await asyncio.sleep(max(0, task.interval_seconds - backoff))
