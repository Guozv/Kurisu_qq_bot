import asyncio
import logging
import signal
import time


def configure_logging():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for name in ("httpx", "httpcore", "google.auth", "oauthlib", "requests"):
        logging.getLogger(name).setLevel(logging.WARNING)


async def run_worker(name, tick, interval, settings, db):
    configure_logging()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    failures = 0
    while not stop.is_set():
        try:
            result = await tick()
            status = result if isinstance(result, str) else "ok"
            failures = 0
            db.set_state("health", name, {"at": time.time(), "status": status})
        except Exception as exc:
            failures += 1
            code = type(exc).__name__
            logging.getLogger(name).error("Tick failed (%s), consecutive=%s", code, failures)
            db.set_state("health", name, {"at": time.time(), "status": "error", "error": code})
            if failures == 3 and settings.owner_qq:
                db.enqueue(f"health:{name}:{int(time.time() // 86400)}", "private", settings.owner_qq,
                           f"服务 {name} 连续运行失败，请检查配置或授权。错误类型：{code}")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass
