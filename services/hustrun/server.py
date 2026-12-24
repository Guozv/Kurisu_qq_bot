import asyncio
import base64
import fcntl
import hmac
import os
import secrets
import shutil
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.hustrun import HustStore, HustError
from .runtime import save_login
from .records import RecordsService, RecordsError
from .reviews import ReviewService
from .auth_watch import AuthWatch
from .login_errors import classify, details, MESSAGES


class Login:
    def __init__(self, qq, revision, session_token=None):
        self.qq, self.revision = qq, revision
        self.session_token = session_token
        self.status = "running"
        self.image = ""
        self.message = ""
        self.code = ""
        self.phase = "starting"
        self.answer = None
        self.event = threading.Event()
        self.expires = time.time() + 600

    def ask(self, status, image=b""):
        self.answer = None
        self.event.clear()
        self.image = base64.b64encode(image).decode() if image else ""
        self.status = status
        self.phase = status
        if not self.event.wait(180) or not self.answer:
            raise TimeoutError()
        self.status = "running"
        self.image = ""
        return self.answer

    def public(self):
        return {"status": self.status, "image": self.image, "message": self.message, "code": self.code}


class Worker:
    def __init__(self, s, db):
        self.s, self.db = s, db
        self.store = HustStore(s, db)
        self.logins = {}
        self.active = None
        Path("secrets/hustrun").mkdir(parents=True, exist_ok=True, mode=0o700)

    def login(self, entry, username, password):
        try:
            from hustrun.cas_login import cas_login

            result = cas_login(
                "https://petzjk.hust.edu.cn/cgapp-server",
                username,
                password,
                captcha_callback=lambda image, suffix: entry.ask("captcha", image),
                dynamic_code_callback=lambda message: entry.ask("dynamic"),
            )
            if result.success:
                save_login(self.s, self.store, entry.qq, entry.revision, result, username, entry.session_token)
                entry.status = "ok"
                entry.code = "ok"
                entry.message = "登录成功。"
                self.db.set_state(
                    "hustrun_login",
                    f"{self.s.bot_qq}:{entry.qq}",
                    {"at": time.time(), "code": "ok", "phase": "authenticated"},
                )
            else:
                source_host = getattr(result, "source_host", "")
                extra = details(
                    result.error, (username, password, (self.store.user(entry.qq) or {}).get("name", ""))
                )
                if source_host in {"petzjk.hust.edu.cn", "pass.hust.edu.cn"}:
                    extra["source_host"] = source_host
                status = getattr(result, "http_status", 0)
                if type(status) is int and 100 <= status <= 599:
                    extra["http_status"] = status
                self.login_failure(entry, classify(result.error, source_host), extra)
        except TimeoutError:
            self.login_failure(entry, "timeout")
        except HustError:
            self.login_failure(entry, "credential_save")
        except Exception:
            self.login_failure(entry, "internal")
        finally:
            entry.answer = None
            entry.image = ""

    def login_failure(self, entry, code, extra=None):
        entry.status = "error"
        entry.code = code
        entry.message = MESSAGES[code] + f"（错误码：{code}）"
        if (extra or {}).get("school_message"):
            entry.message += "\n学校提示：" + extra["school_message"]
        self.db.set_state(
            "hustrun_login",
            f"{self.s.bot_qq}:{entry.qq}",
            {"at": time.time(), "code": code, "phase": entry.phase, **(extra or {})},
        )

    async def execute(self, job):
        proc = None
        try:
            if job.get("not_after") is not None and time.time() > job["not_after"]:
                self.store.finish(job, "cancelled", "已超过随机计划允许的启动时间，已跳过。")
                return
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "services.hustrun.runner",
                str(job["id"]),
                start_new_session=True,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), 300)
        except (TimeoutError, asyncio.CancelledError):
            if proc and proc.returncode is None:
                import signal

                os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
        except OSError:
            pass
        finally:
            with self.db.transaction() as c:
                row = c.execute("SELECT state,stage FROM hust_jobs WHERE id=?", (job["id"],)).fetchone()
            if row["state"] == "running":
                self.store.finish(
                    job,
                    "invalid"
                    if row["stage"] == "main_invalid"
                    else "sensor_failed"
                    if row["stage"] == "main_accepted"
                    else "uncertain"
                    if row["stage"] == "submitting"
                    else "failed",
                )

    async def loop(self):
        lockpath = self.s.data_dir / "hustrun-worker.lock"
        lockpath.parent.mkdir(parents=True, exist_ok=True)
        with lockpath.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.db.transaction() as c:
                interrupted = [
                    dict(r)
                    for r in c.execute(
                        "SELECT * FROM hust_jobs WHERE bot=? AND state='running'", (self.s.bot_qq,)
                    )
                ]
            for job in interrupted:
                self.store.finish(
                    job,
                    "invalid"
                    if job["stage"] == "main_invalid"
                    else "sensor_failed"
                    if job["stage"] == "main_accepted"
                    else "uncertain"
                    if job["stage"] == "submitting"
                    else "failed",
                )
            try:
                while True:
                    self.db.set_state("health", "hustrun", {"at": time.time(), "status": "ok"})
                    for key, entry in list(self.logins.items()):
                        user = self.store.user(entry.qq)
                        session_valid = True
                        if entry.session_token:
                            try:
                                self.store.session(entry.session_token)
                            except HustError:
                                session_valid = False
                        if entry.expires < time.time() or not user or user["revision"] != entry.revision or not session_valid:
                            entry.answer = ""
                            entry.event.set()
                            self.logins.pop(key, None)
                    root = Path("secrets/hustrun") / str(self.s.bot_qq)
                    if root.exists():
                        for qqdir in root.iterdir():
                            if not qqdir.is_dir() or not qqdir.name.isdigit():
                                continue
                            user = self.store.user(int(qqdir.name))
                            for revdir in qqdir.iterdir():
                                if not user or revdir.name != str(user["revision"]):
                                    shutil.rmtree(revdir)
                    with self.db.transaction() as c:
                        from datetime import datetime
                        from zoneinfo import ZoneInfo

                        day = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
                        c.execute(
                            "UPDATE hust_jobs SET state='cancelled' WHERE bot=? AND state='queued' AND day<>?",
                            (self.s.bot_qq, day),
                        )
                    if self.store.enabled():
                        self.store.schedule()
                        self.store.expire_scheduled_jobs()
                    elif not self.store.maintenance():
                        with self.db.transaction() as c:
                            c.execute(
                                "UPDATE hust_jobs SET state='cancelled' WHERE bot=? AND state='queued'",
                                (self.s.bot_qq,),
                            )
                    if self.active and self.active.done():
                        await self.active
                        self.active = None
                    if not self.active and self.store.enabled():
                        with self.db.transaction() as c:
                            row = c.execute(
                                "SELECT j.* FROM hust_jobs j JOIN hust_users u ON j.bot=u.bot AND j.qq=u.qq AND j.revision=u.revision WHERE j.bot=? AND j.state='queued' AND u.active=1 AND u.token_exp>? AND (j.not_after IS NULL OR j.not_after>=?) ORDER BY j.id LIMIT 1",
                                (self.s.bot_qq, time.time(), time.time()),
                            ).fetchone()
                            if row:
                                job = dict(row)
                                c.execute("UPDATE hust_jobs SET state='running' WHERE id=?", (job["id"],))
                        if row:
                            self.active = asyncio.create_task(self.execute(job))
                    await asyncio.sleep(5)
            finally:
                if self.active:
                    self.active.cancel()
                    await asyncio.gather(self.active, return_exceptions=True)


def create_app(s=None, db=None, *, records=None, reviews=None):
    s = s or Settings()
    db = db or Database(s.database_path)
    worker = Worker(s, db)
    records = records or RecordsService(worker.store)
    reviews = reviews or ReviewService(worker.store, records)

    @asynccontextmanager
    async def lifespan(app):
        tasks = [asyncio.create_task(worker.loop()), asyncio.create_task(AuthWatch(worker.store).run())]
        yield
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def auth(request, call_next):
        from fastapi.responses import JSONResponse

        key = Path("secrets/hustrun/service-token").read_text().strip()
        token = request.headers.get("authorization", "")
        if not hmac.compare_digest(token, "Bearer " + key):
            return JSONResponse({"detail": "Unauthorized"}, 401)
        try:
            return await call_next(request)
        except HustError as exc:
            return JSONResponse({"detail": str(exc)}, 400)

    @app.post("/login")
    async def login(request: Request):
        data = await request.json()
        session = worker.store.session(data.get("session", ""))
        qq = session["qq"]
        user = worker.store.require(qq)
        if not user["configured"]:
            raise HTTPException(400, "请先保存个人参数。")
        username = data.get("username")
        if isinstance(username, str):
            username = username.strip()
        password = data.get("password")
        if (
            not isinstance(username, str)
            or not 1 <= len(username) <= 64
            or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in username)
            or not isinstance(password, str)
            or not 1 <= len(password) <= 256
        ):
            raise HTTPException(400, "账号或密码格式错误。")
        pending = [
            e
            for e in worker.logins.values()
            if e.status in ("running", "captcha", "dynamic") and e.expires > time.time()
        ]
        if any(e.qq == qq for e in pending) or len(pending) >= 3:
            raise HTTPException(429, "已有登录在处理，请稍后。")
        entry = Login(qq, user["revision"], data.get("session"))
        key = secrets.token_urlsafe(24)
        worker.logins[key] = entry
        asyncio.get_running_loop().run_in_executor(None, worker.login, entry, username, password)
        return {"id": key}

    @app.post("/login/state")
    async def state(request: Request):
        data = await request.json()
        session = worker.store.session(data.get("session", ""))
        entry = worker.logins.get(data.get("id"))
        if (not entry or entry.qq != session["qq"] or entry.expires < time.time()
                or entry.session_token and entry.session_token != data.get("session")):
            raise HTTPException(404, "登录流程已过期。")
        if "answer" in data:
            if (
                entry.status not in ("captcha", "dynamic")
                or not isinstance(data["answer"], str)
                or not 1 <= len(data["answer"]) <= 32
            ):
                raise HTTPException(400, "验证码无效。")
            entry.answer = data["answer"]
            entry.event.set()
        return entry.public()

    @app.post("/availability")
    async def availability(request: Request):
        from .availability import check_day
        from fastapi.responses import JSONResponse
        data = await request.json()
        if not isinstance(data, dict) or set(data) != {"session", "record_day"}:
            raise HTTPException(400, "查询参数不正确。")
        try:
            session = worker.store.session(data.get("session", ""))
            result = await check_day(records, session['qq'], data['record_day'])
            worker.store.session(data.get("session", ""))
            return result
        except RecordsError as exc:
            return JSONResponse({'code': 'campus_login_required' if exc.code == 'auth' else exc.code, 'detail': str(exc)}, 409 if exc.code == 'auth' else 502)
        except (ValueError, TypeError):
            raise HTTPException(400, "日期或网页会话无效。") from None

    @app.post("/reviews")
    async def pending_reviews(request: Request):
        from fastapi.responses import JSONResponse

        data = await request.json()
        if not isinstance(data, dict) or set(data) != {"session"}:
            raise HTTPException(400, "查询参数不正确。")
        try:
            session = worker.store.session(data.get("session", ""))
            result = await reviews.refresh(session["qq"])
            worker.store.session(data.get("session", ""))
            return result
        except HustError:
            return JSONResponse({"code": "web_session_expired", "detail": "网页会话已失效，请重新登录。"}, 401)
        except RecordsError as exc:
            status = 409 if exc.code == "auth" else 403 if exc.code in {"access", "scope"} else 502
            return JSONResponse({"ok": False, "code": "campus_login_required" if exc.code == "auth" else exc.code,
                                 "detail": str(exc)}, status_code=status)

    @app.post("/records")
    async def school_records(request: Request):
        from fastapi.responses import JSONResponse

        data = await request.json()
        if not isinstance(data, dict) or set(data) - {"session", "page", "refresh"}:
            raise HTTPException(400, "查询参数不正确。")
        try:
            session = worker.store.session(data.get("session", ""))
            result = await records.query(session["qq"], data.get("page", 1), data.get("refresh", False))
            worker.store.session(data.get("session", ""))
            return result
        except HustError:
            return JSONResponse({"code": "web_session_expired", "detail": "网页会话已失效，请重新登录。"}, 401)
        except RecordsError as exc:
            status = (
                409
                if exc.code == "auth"
                else 403
                if exc.code in {"access", "scope"}
                else 400
                if exc.code == "page"
                else 502
            )
            return JSONResponse({"ok": False, "code": "campus_login_required" if exc.code == "auth" else exc.code, "detail": str(exc)}, status_code=status)

    @app.post("/check")
    async def check(request: Request):
        data = await request.json()
        session = worker.store.session(data.get("session", ""))
        user = worker.store.require(session["qq"])
        if not user["configured"]:
            return {
                "ok": False,
                "code": "profile_required",
                "message": "尚未保存个人参数。请填写姓名、路线和以米为单位的距离，再点击开始登录。",
            }
        from hustrun.config import load_auth_config
        from hustrun.pipeline import check_session
        from .runtime import home

        config_path = str(home(s, user["qq"], user["revision"]) / "config.yaml")
        auth = load_auth_config(config_path)
        if not auth.token or not auth.secret:
            worker.store.invalidate_login(user)
            return {
                "ok": False,
                "code": "login_required",
                "message": "尚未完成校园账号登录。请填写学号和校园密码，点击开始登录并完成验证码。",
            }
        if auth.is_token_expired:
            worker.store.invalidate_login(user)
            return {
                "ok": False,
                "code": "login_expired",
                "message": "校园登录凭据已过期，请重新登录并完成验证码。",
            }

        try:
            async with asyncio.timeout(70):
                report = await asyncio.to_thread(check_session, config_path)
        except Exception:
            return {"ok": False, "message": "自检请求失败，请稍后重试。"}
        worker.store.session(data.get("session", ""))
        result = {
            k: report.get(k)
            for k in ("ok", "token_expired", "in_sport_time", "server_time", "http_status", "api_code")
        }
        if result["ok"]:
            result["message"] = "只读自检通过。"
        elif str(report.get("api_code")) == "2001" or report.get("http_status") == 401:
            result["message"] = "校园接口未接受当前登录凭据，请重新完成校园登录。"
        elif report.get("http_status") == 403:
            result["message"] = "学校接口拒绝了本次访问，请稍后重试。"
        elif report.get("http_status", 0) and report["http_status"] >= 500:
            result["message"] = "校园接口暂时异常，请稍后重试自检。"
        elif not report.get("http_status"):
            result["message"] = "校园接口暂时无法连接，请稍后重试自检。"
        else:
            result["message"] = "校园接口返回异常响应，请稍后重试自检。"

        if (
            str(report.get("api_code")) == "2001"
            or report.get("http_status") == 401
            or report.get("token_expired")
        ):
            worker.store.invalidate_login(user)
        return result

    return app
