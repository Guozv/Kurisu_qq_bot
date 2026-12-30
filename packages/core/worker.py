import asyncio
import fcntl
import logging
import signal
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Thread

import httpx


def http_failure_details(error):
    status = getattr(error, "http_status", None)
    endpoint = getattr(error, "endpoint", None)
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        endpoint = error.request.url.path if error.request.url.host == "api.isthereanydeal.com" else None
    details = {}
    if type(status) is int and 400 <= status <= 599:
        details["http_status"] = status
    if isinstance(endpoint, str) and endpoint in {
        "/stats/most-popular/v1", "/games/prices/v3", "/games/storelow/v2", "/games/info/v2", "/games/lookup/v1",
    }:
        details["endpoint"] = endpoint
    return details


def failure_notice(name, code, details):
    status = details.get("http_status")
    if status is None:
        return f"服务 {name} 连续运行失败，请检查配置或授权。错误类型：{code}"
    if status == 401:
        reason = "数据源认证失败，请检查 API 配置"
    elif status == 403:
        reason = "数据源拒绝访问，请检查接口权限和访问限制"
    elif status == 429:
        reason = "数据源限流，正在等待重试"
    elif status >= 500:
        reason = "上游服务暂时异常"
    else:
        reason = "接口请求失败，请检查参数和接口版本"
    endpoint = "\n接口 " + details["endpoint"] if "endpoint" in details else ""
    return f"服务 {name} 连续运行失败。{reason}（HTTP {status}）。{endpoint}\n错误类型：{code}"


def configure_logging():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for name in ("httpx", "httpcore", "google.auth", "oauthlib", "requests"):
        logging.getLogger(name).setLevel(logging.WARNING)


@contextmanager
def ownership(directory, name):
    directory = Path(directory)
    directory.mkdir(exist_ok=True, parents=True)
    with (directory / (name + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"{name} already has a worker") from exc
        yield


async def run_worker(name, tick, interval, settings, db, *, stop=None, timeout=None):
    configure_logging()
    loop = asyncio.get_running_loop()
    if stop is None:
        stop = asyncio.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
    log = logging.getLogger(name)
    failures = 0
    while not stop.is_set():
        try:
            started = loop.time()
            async with asyncio.timeout(timeout):
                result = await tick()
            if timeout is not None and loop.time() - started > timeout:
                # A synchronous SQLite call cannot be interrupted safely in flight.
                raise TimeoutError
        except Exception as exc:
            failures += 1
            code = type(exc).__name__
            details = http_failure_details(exc)
            log.error("Tick failed (%s), consecutive=%s, details=%s", code, failures, details)
            health = {"status": "error", "error": code, **details}
        else:
            failures = 0
            health = {"status": result if isinstance(result, str) else "ok"}

        # These writes are independent of each other and of the completed tick.
        # Never restart the role or change business backoff on a reporting fault.
        try:
            db.set_state("health", name, {"at": time.time(), **health})
        except Exception as exc:
            log.warning("Heartbeat write failed (%s)", type(exc).__name__)
        if failures == 3 and settings.owner_qq:
            try:
                db.enqueue(f"health:{name}:{int(time.time() // 86400)}", "private", settings.owner_qq,
                           failure_notice(name, health["error"], health))
            except Exception as exc:
                log.warning("Health alert enqueue failed (%s)", type(exc).__name__)
        try:
            if failures:
                delay = min(interval * 2 ** min(failures, 4), max(interval, 900))
            else:
                delay = interval - (loop.time() - started) % interval if interval else 0
            await asyncio.wait_for(stop.wait(), timeout=delay)
        except TimeoutError:
            pass


async def serve(factories, settings, stop=None, *, started_file=None):
    """One signal owner and one independent event loop/SQLite client per role."""
    from packages.core.db import Database

    configure_logging()
    main = asyncio.get_running_loop()
    signals = stop is None
    stop = stop or asyncio.Event()
    done = {}
    threads = []
    controls = {}

    def run(name, factory):
        async def role():
            loop = asyncio.get_running_loop()
            task = asyncio.current_task()
            main.call_soon_threadsafe(controls.__setitem__, name, (loop, task))
            while True:
                try:
                    db = Database(settings.database_path)
                    tick, interval, timeout = factory(settings, db)
                    await run_worker(name, tick, interval, settings, db,
                                     stop=asyncio.Event(), timeout=timeout)
                    return
                except Exception as exc:
                    logging.getLogger(name).error("Role restarting (%s)", type(exc).__name__)
                    await asyncio.sleep(5)
        try:
            asyncio.run(role())
        except asyncio.CancelledError:
            pass
        finally:
            main.call_soon_threadsafe(done[name].set)

    with ExitStack() as locks:
        for name in sorted(factories):
            locks.enter_context(ownership(settings.data_dir / "worker-locks", name))
        if started_file:
            Path(started_file).write_text(str(time.time()))
        if signals:
            for sig in (signal.SIGTERM, signal.SIGINT):
                main.add_signal_handler(sig, stop.set)
        try:
            for name, factory in factories.items():
                done[name] = asyncio.Event()
                thread = Thread(target=run, args=(name, factory), name=name)
                try:
                    thread.start()
                except RuntimeError:
                    done.pop(name)
                    raise
                threads.append(thread)
            await stop.wait()
        finally:
            # The thread may still be publishing its loop when SIGTERM arrives.
            while any(name not in controls and not ev.is_set() for name, ev in done.items()):
                await asyncio.sleep(0.01)
            for name, (loop, task) in controls.items():
                if not done[name].is_set() and not loop.is_closed():
                    loop.call_soon_threadsafe(task.cancel)
            await asyncio.gather(*(ev.wait() for ev in done.values()))
            for thread in threads:
                thread.join()
            if signals:
                for sig in (signal.SIGTERM, signal.SIGINT):
                    main.remove_signal_handler(sig)
