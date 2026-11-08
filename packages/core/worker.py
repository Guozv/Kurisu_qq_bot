import asyncio
import logging
import signal
import time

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
    if endpoint in {"/stats/most-popular/v1", "/games/prices/v3", "/games/storelow/v2", "/games/info/v2", "/games/lookup/v1"}:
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
            details = http_failure_details(exc)
            logging.getLogger(name).error("Tick failed (%s), consecutive=%s, details=%s", code, failures, details)
            db.set_state("health", name, {"at": time.time(), "status": "error", "error": code, **details})
            if failures == 3 and settings.owner_qq:
                db.enqueue(f"health:{name}:{int(time.time() // 86400)}", "private", settings.owner_qq,
                           failure_notice(name, code, details))
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass
