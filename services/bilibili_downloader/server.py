"""Two bounded download slots and a ticket-authenticated Docker-internal relay."""
from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import re
import secrets
import shutil
import time
from contextlib import asynccontextmanager

import httpx

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from packages.core.bilibili import BiliError, BiliJobs
from .runner import Downloader, digest_file


class Worker:
    def __init__(self, settings, db, *, downloader=None):
        self.settings, self.db = settings, db
        self.jobs = BiliJobs(settings, db)
        self.downloader = downloader or Downloader(settings, self.jobs)
        self.worker_id = secrets.token_hex(16)
        self.running = set()
        self.last_cleanup = 0
        root = self.jobs.root.absolute()
        if any(path.is_symlink() for path in (root, *root.parents)):
            raise ValueError("Download root must be an ordinary directory")
        for name in ("", "cache", "tmp", "locks"):
            path = root / name
            if path.is_symlink():
                raise ValueError("Download directory must be an ordinary directory")
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.chmod(0o700)

    def _lock(self, key):
        if not re.fullmatch(r"[a-f0-9]{64}", key):
            raise ValueError("Invalid cache key")
        descriptor = os.open(self.jobs.root / "locks" / key, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        stream = os.fdopen(descriptor, "w")
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            stream.close()
            return None
        return stream

    async def execute(self, job):
        directory = self.jobs.root.absolute() / "tmp" / f"job-{job['id']}-{self.worker_id}"
        lock = None
        directory.mkdir(mode=0o700, exist_ok=True)
        try:
            async with asyncio.timeout(self.settings.bili_download_timeout):
                source, bvid, part = await self.downloader.resolve(job["source"])
                if bvid:
                    self.jobs.resolved(job, source, bvid, part)
                else:
                    job["source"] = source
                metadata = None
                if not bvid:
                    metadata = await self.downloader.metadata(job, directory)
                lock = self._lock(job["cache_key"])
                if lock is None:
                    self.jobs.wait(job)
                    return
                cached = self.jobs.cached(job["cache_key"])
                if cached and await asyncio.to_thread(digest_file, self.jobs.file_path(cached)) != cached["sha256"]:
                    cached = None
                if cached:
                    cached["accessed_at"] = time.time()
                    self.jobs.finish(job, cached)
                    return
                if job["cache_key"] in self.jobs.protected_cache_keys(exclude_job=job["id"]):
                    self.jobs.wait(job)
                    return
                metadata = metadata or await self.downloader.metadata(job, directory)
                path = await self.downloader.download(job, directory, metadata)
                height, playable, duration = await self.downloader.probe(job, path)
                digest = await asyncio.to_thread(digest_file, path)
                self.jobs.heartbeat(job["id"], self.worker_id)
                relative = f"cache/{job['cache_key']}.mp4"
                target = self.jobs.root.absolute() / relative
                os.replace(path, target)
                target.chmod(0o600)
                now = time.time()
                title = re.sub(r"[\x00-\x1f\x7f]", " ", str(metadata.get("title") or job["bvid"]))[:200]
                cached = {"cache_key": job["cache_key"], "bvid": job["bvid"], "part": job["part"], "title": title,
                          "height": height, "size": target.stat().st_size, "sha256": digest, "playable": int(playable),
                          "duration": duration, "relative_path": relative, "created_at": now,
                          "accessed_at": now, "expires_at": now + self.settings.bili_cache_ttl}
                self.jobs.finish(job, cached)
        except BiliError as exc:
            self.jobs.fail(job, exc.code)
        except TimeoutError:
            self.jobs.fail(job, "timeout")
        except httpx.HTTPError:
            self.jobs.fail(job, "network")
        except (ConnectionError, OSError) as exc:
            self.jobs.fail(job, "storage" if getattr(exc, "errno", None) == 28 else "network")
        except Exception:
            self.jobs.fail(job, "internal")
        finally:
            if lock:
                lock.close()
            await asyncio.to_thread(shutil.rmtree, directory, True)

    def cleanup(self):
        now = time.time()
        conn = self.db.connect()
        try:
            caches = [dict(row) for row in conn.execute("SELECT * FROM bili_cache ORDER BY accessed_at")]
            active = conn.execute("SELECT count(*) FROM bili_jobs WHERE state='downloading' AND lease_until>?", (now,)).fetchone()[0]
            workers = {row[0] for row in conn.execute("SELECT worker_id FROM bili_jobs WHERE state='downloading' AND lease_until>?", (now,))}
        finally:
            conn.close()
        total = sum(row["size"] for row in caches)
        budget = max(0, self.settings.bili_cache_max_bytes - (active + 1) * 2 * self.settings.bili_max_file_bytes)
        for cached in caches:
            try:
                path = self.jobs.file_path(cached)
                invalid = False
            except (OSError, BiliError):
                path = self.jobs.root / cached["relative_path"]
                invalid = True
            if not invalid and cached["expires_at"] > now and total <= budget:
                continue
            lock = self._lock(cached["cache_key"])
            if lock is None:
                continue
            try:
                with self.db.transaction() as write:
                    current = self.jobs._cache(cached["cache_key"], write)
                    if not current or cached["cache_key"] in self.jobs.protected_cache_keys(conn=write):
                        continue
                    try:
                        path = self.jobs.file_path(current)
                        invalid = False
                    except (OSError, BiliError):
                        path = self.jobs.root / current["relative_path"]
                        invalid = True
                    if not invalid and current["expires_at"] > now and total <= budget:
                        continue
                    write.execute("DELETE FROM bili_cache WHERE cache_key=?", (cached["cache_key"],))
                    if re.fullmatch(r"cache/[a-f0-9]{64}\.mp4", current["relative_path"]) and not path.is_symlink():
                        path.unlink(missing_ok=True)
                    total -= current["size"]
            finally:
                lock.close()
        with self.db.transaction() as write:
            write.execute("DELETE FROM bili_tickets WHERE expires_at<=?", (now,))
        for path in (self.jobs.root / "tmp").iterdir():
            match = re.fullmatch(r"job-[0-9]+-([a-f0-9]{32})", path.name)
            if match and match[1] not in workers and not path.is_symlink() and path.stat().st_mtime < now - 120:
                shutil.rmtree(path, ignore_errors=True)
        for path in (self.jobs.root / "cache").iterdir():
            if not re.fullmatch(r"[a-f0-9]{64}\.mp4", path.name) or path.is_symlink() or path.stat().st_mtime >= now - 300:
                continue
            if self.jobs._cache(path.stem) is not None:
                continue
            lock = self._lock(path.stem)
            if lock:
                try:
                    if self.jobs._cache(path.stem) is None:
                        path.unlink(missing_ok=True)
                finally:
                    lock.close()

    def capacity(self):
        conn = self.db.connect()
        try:
            used = conn.execute("SELECT COALESCE(sum(size),0) FROM bili_cache").fetchone()[0]
            active = conn.execute("SELECT count(*) FROM bili_jobs WHERE state='downloading' AND lease_until>?", (time.time(),)).fetchone()[0]
        finally:
            conn.close()
        reserve = 2 * self.settings.bili_max_file_bytes
        return (used + (active + 1) * reserve <= self.settings.bili_cache_max_bytes
                and shutil.disk_usage(self.jobs.root).free >= reserve + 1024 ** 3)

    async def run(self):
        try:
            while True:
                try:
                    completed = {task for task in self.running if task.done()}
                    self.running -= completed
                    for task in completed:
                        try:
                            task.result()
                        except Exception as exc:
                            logging.warning("Download task stopped (%s)", type(exc).__name__)
                    self.jobs.reconcile()
                    if time.time() - self.last_cleanup >= 30:
                        await asyncio.to_thread(self.cleanup)
                        self.last_cleanup = time.time()
                    if self.jobs.enabled() and self.capacity() and len(self.running) < self.settings.bili_download_concurrency:
                        job = self.jobs.claim(self.worker_id)
                        if job:
                            self.running.add(asyncio.create_task(self.execute(job)))
                    self.db.set_state("health", "bilibili", {"at": time.time(), "status": "ok", "active": len(self.running)})
                except Exception as exc:
                    logging.warning("Bilibili worker tick failed (%s)", type(exc).__name__)
                    self.db.set_state("health", "bilibili", {"at": time.time(), "status": "error", "error": type(exc).__name__})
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
        status = db.get_state("health", "bilibili", {})
        if time.time() - status.get("at", 0) > 30 or status.get("status") != "ok":
            raise HTTPException(503, "Worker is starting or unavailable")
        return {"ok": True, "active": status.get("active", 0)}

    @app.api_route("/media/{token}", methods=["GET", "HEAD"])
    async def media(token: str):
        path = worker.jobs.ticket_file(token)
        if path is None:
            raise HTTPException(404, "File unavailable")
        return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "no-store"})

    return app
