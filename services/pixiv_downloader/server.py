"""Durable image downloads and authenticated, freshly checked QQ deliveries."""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import logging
import os
import re
import secrets
import shutil
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, JSONResponse

from packages.core.pixiv import PixivError, PixivJobs
from services.bilibili_downloader.runner import digest_file
from .client import PixivAPI, validate_image


class Worker:
    def __init__(self, settings, db, *, api=None):
        self.settings, self.db = settings, db
        self.jobs = PixivJobs(settings, db)
        self.api = api or PixivAPI(settings)
        self.worker_id = secrets.token_hex(16)
        self.running = set()
        self.last_cleanup = 0
        root = self.jobs.root.absolute()
        if any(path.is_symlink() for path in (root, *root.parents)):
            raise ValueError("Pixiv root must be an ordinary directory")
        for name in ("", "cache", "tmp", "locks"):
            path = root / name
            if path.is_symlink():
                raise ValueError("Pixiv directory must be an ordinary directory")
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.chmod(0o700)

    def lock(self, pid):
        if not re.fullmatch(r"[1-9][0-9]{0,19}", pid):
            raise ValueError("Invalid Pixiv PID")
        descriptor = os.open(self.jobs.root / "locks" / pid, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        stream = os.fdopen(descriptor, "w")
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            stream.close()
            return None
        return stream

    async def execute(self, job):
        lock = self.lock(job["pid"])
        if lock is None:
            self.jobs.defer(job)
            return
        directory = self.jobs.root.absolute() / "tmp" / f"job-{job['id']}-{self.worker_id}"
        try:
            directory.mkdir(mode=0o700)
            async with asyncio.timeout(self.settings.pixiv_download_timeout):
                self.jobs.heartbeat(job)
                metadata, originals = await self.api.work(job["pid"], job["page"])
                self.jobs.set_work(job, metadata)
                total = 0
                for entry in originals:
                    self.jobs.heartbeat(job)
                    key = hashlib.sha256(f"{job['pid']}:{entry['page']}:{entry['source_hash']}".encode()).hexdigest()
                    cached = self.jobs.cache(key)
                    valid = False
                    if cached and cached["expires_at"] > time.time():
                        try:
                            path = self.jobs.file_path(cached)
                            valid = await asyncio.to_thread(digest_file, path) == cached["sha256"]
                        except (OSError, PixivError):
                            pass
                    if valid:
                        cached["accessed_at"] = time.time()
                    else:
                        if key in self.jobs.protected_keys():
                            self.jobs.defer(job, "storage")
                            return
                        path = directory / f"page-{entry['page']}"
                        size, digest = await self.api.download(entry, path, lambda: self.jobs.heartbeat(job))
                        extension, mime = await asyncio.to_thread(validate_image, path)
                        total += size
                        if total > self.settings.pixiv_max_job_bytes:
                            raise PixivError("too_large")
                        self.jobs.heartbeat(job)
                        relative = f"cache/{job['pid']}-{key}.{extension}"
                        target = self.jobs.root.absolute() / relative
                        os.replace(path, target)
                        target.chmod(0o600)
                        now = time.time()
                        cached = {"cache_key": key, "pid": job["pid"], "page": entry["page"], "source_hash": entry["source_hash"],
                                  "relative_path": relative, "sha256": digest, "size": size, "mime": mime,
                                  "created_at": now, "accessed_at": now, "expires_at": now + self.settings.pixiv_cache_ttl}
                    if valid:
                        total += cached["size"]
                    if total > self.settings.pixiv_max_job_bytes:
                        raise PixivError("too_large")
                    self.jobs.pin(job, cached)
                self.jobs.finish(job)
        except PixivError as exc:
            self.jobs.fail(job, exc.code)
        except TimeoutError:
            self.jobs.fail(job, "timeout")
        except OSError as exc:
            self.jobs.fail(job, "storage" if exc.errno == 28 else "internal")
        except Exception as exc:
            logging.warning("Pixiv task stopped (%s)", type(exc).__name__)
            self.jobs.fail(job, "internal")
        finally:
            lock.close()
            await asyncio.to_thread(shutil.rmtree, directory, True)

    async def prepare(self, identifier):
        job = self.jobs.delivery(identifier)
        lock = self.lock(job["pid"])
        if lock is None:
            raise PixivError("network")
        try:
            metadata, originals = await self.api.work(job["pid"], job["page"])
            images = self.jobs.files(job["id"])
            expected = {entry["page"]: entry["source_hash"] for entry in originals}
            if len(images) != len(originals) or any(expected.get(image["page"]) != image["source_hash"] for image in images):
                raise PixivError("updated")
            for image in images:
                try:
                    if await asyncio.to_thread(digest_file, self.jobs.file_path(image)) != image["sha256"]:
                        raise PixivError("invalid_image")
                except OSError:
                    raise PixivError("invalid_image") from None
            job = self.jobs.delivery(identifier)
            caption = (f"Pixiv 任务 #{job['id']} {metadata['title']}\n作者 {metadata['author']}\n"
                       f"PID {job['pid']} · {len(images)}张 · {sum(image['size'] for image in images) / 1024 ** 2:.1f} MiB\n"
                       f"https://www.pixiv.net/artworks/{job['pid']}")
            return {"images": self.jobs.tickets(job), "caption": caption}
        finally:
            lock.close()

    def capacity(self):
        conn = self.db.connect()
        try:
            used = conn.execute("SELECT COALESCE(sum(size),0) FROM pixiv_cache").fetchone()[0]
            active = conn.execute("SELECT count(*) FROM pixiv_jobs WHERE state='downloading' AND lease_until>?", (time.time(),)).fetchone()[0]
        finally:
            conn.close()
        reserve = self.settings.pixiv_max_job_bytes
        return used + (active + 1) * reserve <= self.settings.pixiv_cache_max_bytes and shutil.disk_usage(self.jobs.root).free > reserve + 1024 ** 3

    def cleanup(self):
        now = time.time()
        conn = self.db.connect()
        try:
            cached_images = [dict(row) for row in conn.execute("SELECT * FROM pixiv_cache ORDER BY accessed_at")]
            active = conn.execute("SELECT count(*) FROM pixiv_jobs WHERE state='downloading' AND lease_until>?", (now,)).fetchone()[0]
            workers = {row[0] for row in conn.execute("SELECT worker_id FROM pixiv_jobs WHERE state='downloading' AND lease_until>?", (now,))}
        finally:
            conn.close()
        total = sum(image["size"] for image in cached_images)
        budget = max(0, self.settings.pixiv_cache_max_bytes - (active + 1) * self.settings.pixiv_max_job_bytes)
        for candidate in cached_images:
            lock = self.lock(candidate["pid"])
            if lock is None:
                continue
            try:
                with self.db.transaction() as conn:
                    image = self.jobs.cache(candidate["cache_key"], conn)
                    if image is None or image["cache_key"] in self.jobs.protected_keys(conn):
                        continue
                    try:
                        path = self.jobs.file_path(image)
                        invalid = False
                    except (OSError, PixivError):
                        invalid = True
                        path = self.jobs.root / image["relative_path"]
                    if not invalid and image["expires_at"] > now and total <= budget:
                        continue
                    if re.fullmatch(r"cache/[1-9][0-9]{0,19}-[a-f0-9]{64}\.(?:jpg|png|webp|gif)", image["relative_path"]) and not path.is_symlink():
                        path.unlink(missing_ok=True)
                    conn.execute("DELETE FROM pixiv_cache WHERE cache_key=?", (image["cache_key"],))
                    total -= image["size"]
            finally:
                lock.close()
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM pixiv_tickets WHERE expires_at<=?", (now,))
        for path in (self.jobs.root / "tmp").iterdir():
            match = re.fullmatch(r"job-[0-9]+-([a-f0-9]{32})", path.name)
            if match and match[1] not in workers and not path.is_symlink() and path.stat().st_mtime < now - 120:
                shutil.rmtree(path, ignore_errors=True)
        for path in (self.jobs.root / "cache").iterdir():
            match = re.fullmatch(r"([1-9][0-9]{0,19})-([a-f0-9]{64})\.(?:jpg|png|webp|gif)", path.name)
            if not match or path.is_symlink() or path.stat().st_mtime > now - 300:
                continue
            lock = self.lock(match[1])
            if lock:
                try:
                    if self.jobs.cache(match[2]) is None:
                        path.unlink(missing_ok=True)
                finally:
                    lock.close()

    async def run(self):
        try:
            while True:
                try:
                    completed = {task for task in self.running if task.done()}
                    self.running -= completed
                    for task in completed:
                        task.result()
                    self.jobs.reconcile()
                    if time.time() - self.last_cleanup > 30:
                        await asyncio.to_thread(self.cleanup)
                        self.last_cleanup = time.time()
                    status = "ok"
                    try:
                        await self.api.ensure_login()
                    except PixivError as exc:
                        status = "waiting_for_pixiv_login" if exc.code == "auth" else "waiting_for_network"
                        if exc.code == "auth":
                            with self.db.transaction() as conn:
                                conn.execute("UPDATE pixiv_jobs SET error_code='auth' WHERE state='queued'")
                    if status != "waiting_for_pixiv_login" and self.jobs.enabled() and self.capacity() and len(self.running) < self.settings.pixiv_download_concurrency:
                        job = self.jobs.claim(self.worker_id)
                        if job:
                            self.running.add(asyncio.create_task(self.execute(job)))
                    self.db.set_state("health", "pixiv", {"at": time.time(), "status": status, "active": len(self.running)})
                except Exception as exc:
                    logging.warning("Pixiv worker tick failed (%s)", type(exc).__name__)
                    self.db.set_state("health", "pixiv", {"at": time.time(), "status": "error", "error": type(exc).__name__})
                await asyncio.sleep(2)
        finally:
            for task in self.running:
                task.cancel()
            await asyncio.gather(*self.running, return_exceptions=True)


def create_app(settings, db, *, worker=None):
    worker = worker or Worker(settings, db)

    @asynccontextmanager
    async def lifespan(app):
        task = asyncio.create_task(worker.run())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def health():
        state = db.get_state("health", "pixiv", {})
        if time.time() - state.get("at", 0) > 45 or state.get("status") == "error":
            raise HTTPException(503, "Pixiv worker unavailable")
        return {"ok": True, "status": state["status"]}

    @app.post("/deliveries/prepare")
    async def prepare(payload: dict, authorization: str = Header(default="")):
        token = settings.pixiv_service_token.get_secret_value()
        if not token or not secrets.compare_digest(authorization, "Bearer " + token):
            raise HTTPException(401, "Authentication required")
        identifier = payload.get("outbox_id")
        if type(identifier) is not int or identifier <= 0:
            raise HTTPException(400, "Invalid delivery identifier")
        try:
            async with asyncio.timeout(50):
                return await worker.prepare(identifier)
        except PixivError as exc:
            return JSONResponse({"error": exc.code}, status_code=409)
        except TimeoutError:
            return JSONResponse({"error": "network"}, status_code=503)

    @app.api_route("/media/{token}", methods=["GET", "HEAD"])
    async def media(token: str):
        file = worker.jobs.ticket_file(token)
        if file is None:
            raise HTTPException(404, "Image unavailable")
        path, mime = file
        return FileResponse(path, media_type=mime, headers={"Cache-Control": "no-store"})

    return app
