"""Durable Pixiv image, ugoira and novel downloads with authenticated QQ deliveries."""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import time
import zipfile
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, JSONResponse

from packages.core.pixiv import NOVEL_VARIANT, SOURCE_ORIGINAL_VARIANT, PixivError, PixivJobs
from services.bilibili_downloader.runner import digest_file
from .client import PixivAPI, validate_image
from . import animation, tomato
from .review import Reviewer


class Worker:
    def __init__(self, settings, db, *, api=None, reviewer=None):
        self.settings, self.db = settings, db
        self.jobs = PixivJobs(settings, db)
        self.api = api or PixivAPI(settings)
        self.reviewer = reviewer or Reviewer(settings)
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
                if job["kind"] == "novel":
                    metadata, text = await self.api.novel(job["pid"])
                    self.jobs.set_work(job, metadata)
                    cached = await asyncio.to_thread(self.save_novel, job, text)
                    self.jobs.pin(job, cached)
                    self.jobs.finish(job)
                else:
                    metadata, originals = await self.api.work(job["pid"], job["page"])
                    if job.get("delivery_as_file") and (metadata.get("requires_obfuscation") or metadata.get("requires_review")
                            or metadata.get("kind", "illust") != "illust" or len(originals) != 1):
                        raise PixivError("updated")
                    self.jobs.set_work(job, metadata)
                    if metadata.get("kind") == "ugoira":
                        if job.get("original_requested"):
                            raise PixivError("original_static")
                        cached = await self.render_animation(job, originals[0], directory)
                        self.jobs.pin(job, cached)
                        self.jobs.finish(job)
                    else:
                        total, input_total = 0, 0
                        for entry in originals:
                            self.jobs.heartbeat(job)
                            cached = await self.image(job, entry, metadata, directory)
                            total += cached["size"]
                            input_total += cached.get("input_size") or cached["size"]
                            if max(total, input_total) > self.settings.pixiv_max_job_bytes:
                                raise PixivError("too_large")
                            self.jobs.pin(job, cached)
                        self.jobs.finish(job)
        except PixivError as exc:
            if exc.code == "storage":
                self.jobs.defer(job, "storage", 30)
            else:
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

    async def cached(self, key):
        image = self.jobs.cache(key)
        if image and image["expires_at"] > time.time():
            try:
                if await asyncio.to_thread(digest_file, self.jobs.file_path(image)) == image["sha256"]:
                    return image
            except (OSError, PixivError):
                pass
        return None

    async def image(self, job, entry, metadata, directory):
        stem = f"{job['pid']}:{entry['page']}:{entry['source_hash']}"
        key = hashlib.sha256(stem.encode()).hexdigest()
        needs_review = metadata.get("requires_review", False)
        if not needs_review:
            image = await self.cached(key)
            if image:
                image["accessed_at"] = time.time()
                return image
        elif not self.reviewer.configured:
            raise PixivError("review_unavailable")
        original = directory / f"page-{entry['page']}-original"
        normalized = directory / f"page-{entry['page']}-normalized.png"
        processed = directory / f"page-{entry['page']}-tomato.jpg"
        try:
            size, digest = await self.api.download(entry, original, lambda: self.jobs.heartbeat(job))
            extension, mime = await asyncio.to_thread(validate_image, original)
            proof = {"variant": "ordinary", "original_sha256": "", "review_policy": "", "reviewed_at": 0, "input_size": size}
            path = original
            if needs_review:
                await asyncio.to_thread(tomato.normalize, original, normalized)
                await self.reviewer.check(normalized)
                self.jobs.heartbeat(job)
                original_digest = await asyncio.to_thread(digest_file, normalized)
                key = hashlib.sha256(f"{stem}:{tomato.VERSION}:{self.reviewer.policy}:{original_digest}".encode()).hexdigest()
                proof.update(variant=tomato.VERSION, original_sha256=original_digest,
                             review_policy=self.reviewer.policy, reviewed_at=time.time())
                if self.jobs.original_allowed(job):
                    key = hashlib.sha256(f"{stem}:{SOURCE_ORIGINAL_VARIANT}:{job['id']}:{digest}".encode()).hexdigest()
                    proof.update(variant=SOURCE_ORIGINAL_VARIANT, original_sha256=digest)
                    image = await self.cached(key)
                    if image and image["variant"] == SOURCE_ORIGINAL_VARIANT and image["sha256"] == digest:
                        image.update(proof, accessed_at=time.time())
                        return image
                else:
                    image = await self.cached(key)
                    if image:
                        image.update(proof, accessed_at=time.time())
                        return image
                    await asyncio.to_thread(tomato.obfuscate, normalized, processed)
                    path = processed
                    extension, mime = await asyncio.to_thread(validate_image, path)
                    size = path.stat().st_size
                    digest = await asyncio.to_thread(digest_file, path)
            if key in self.jobs.protected_keys():
                raise PixivError("storage")
            if not 0 < size <= self.settings.pixiv_max_image_bytes:
                raise PixivError("too_large")
            self.jobs.heartbeat(job)
            relative = f"cache/{job['pid']}-{key}.{extension}"
            target = self.jobs.root.absolute() / relative
            os.replace(path, target)
            target.chmod(0o600)
            now = time.time()
            return {"cache_key": key, "pid": job["pid"], "page": entry["page"], "source_hash": entry["source_hash"],
                    "relative_path": relative, "sha256": digest, "size": size, "mime": mime,
                    "created_at": now, "accessed_at": now, "expires_at": now + self.settings.pixiv_cache_ttl, **proof}
        finally:
            for path in (original, normalized, processed):
                path.unlink(missing_ok=True)

    async def render_animation(self, job, entry, directory):
        key = hashlib.sha256(f"ugoira:{job['pid']}:{entry['source_hash']}:{animation.VERSION}".encode()).hexdigest()
        cached = await self.cached(key)
        if cached:
            cached["accessed_at"] = time.time()
            return cached
        archive = directory / "ugoira.zip"
        gif = directory / "ugoira.gif"
        input_size, _ = await self.api.download(entry, archive, lambda: self.jobs.heartbeat(job),
                                                limit=self.settings.pixiv_ugoira_max_bytes)
        await asyncio.to_thread(animation.build_gif, archive, entry["frames"], gif,
                                max_side=self.settings.pixiv_ugoira_max_side,
                                max_bytes=self.settings.pixiv_max_image_bytes)
        extension, mime = await asyncio.to_thread(validate_image, gif, allow_animated=True)
        if extension != "gif":
            raise PixivError("invalid_image")
        size = gif.stat().st_size
        digest = await asyncio.to_thread(digest_file, gif)
        if key in self.jobs.protected_keys():
            raise PixivError("storage")
        relative = f"cache/{job['pid']}-{key}.{extension}"
        target = self.jobs.root.absolute() / relative
        os.replace(gif, target)
        target.chmod(0o600)
        now = time.time()
        return {"cache_key": key, "pid": job["pid"], "page": 1, "source_hash": entry["source_hash"],
                "relative_path": relative, "sha256": digest, "size": size, "mime": mime,
                "created_at": now, "accessed_at": now, "expires_at": now + self.settings.pixiv_cache_ttl,
                "variant": animation.VERSION, "original_sha256": "", "input_size": input_size}

    def save_novel(self, job, text):
        data = text.encode("utf-8")
        source_hash = hashlib.sha256(data).hexdigest()
        key = hashlib.sha256(f"novel:{job['pid']}:{source_hash}:{NOVEL_VARIANT}".encode()).hexdigest()
        cached = self.jobs.cache(key)
        if cached:
            try:
                if digest_file(self.jobs.file_path(cached)) == cached["sha256"]:
                    cached.update(accessed_at=time.time())
                    return cached
            except (OSError, PixivError):
                pass
        if len(data) > self.settings.pixiv_novel_max_bytes:
            raise PixivError("novel_too_long")
        if key in self.jobs.protected_keys() or shutil.disk_usage(self.jobs.root).free < len(data) + 64 * 1024 ** 2:
            raise PixivError("storage")
        relative = f"cache/{job['pid']}-{key}.txt"
        target = self.jobs.root.absolute() / relative
        temporary = self.jobs.root.absolute() / "tmp" / f"novel-{secrets.token_hex(16)}.txt"
        now = time.time()
        try:
            temporary.write_bytes(data)
            temporary.chmod(0o600)
            os.replace(temporary, target)
            target.chmod(0o600)
        finally:
            temporary.unlink(missing_ok=True)
        return {"cache_key": key, "pid": job["pid"], "page": 0, "source_hash": source_hash,
                "relative_path": relative, "sha256": source_hash, "size": len(data), "mime": "text/plain",
                "created_at": now, "accessed_at": now, "expires_at": now + self.settings.pixiv_cache_ttl,
                "variant": NOVEL_VARIANT, "original_sha256": "", "input_size": len(data)}

    async def prepare(self, identifier):
        job = self.jobs.delivery(identifier)
        lock = self.lock(job["pid"])
        if lock is None:
            raise PixivError("network")
        try:
            previous = json.loads(job["metadata"])
            if job["kind"] == "novel":
                return await self.prepare_novel(job, previous, identifier)
            metadata, originals = await self.api.work(job["pid"], job["page"])
            if metadata.get("kind") != previous.get("kind", "illust"):
                raise PixivError("updated")
            images = self.jobs.files(job["id"])
            if metadata.get("kind") == "ugoira":
                return await self.prepare_ugoira(job, metadata, originals, images, identifier)
            return await self.prepare_images(job, metadata, originals, images, identifier)
        finally:
            lock.close()

    async def verified(self, image):
        try:
            if await asyncio.to_thread(digest_file, self.jobs.file_path(image)) != image["sha256"]:
                raise PixivError("invalid_image")
        except OSError:
            raise PixivError("invalid_image") from None

    async def prepare_images(self, job, metadata, originals, images, identifier):
        previous = json.loads(job["metadata"])
        needs_review = metadata.get("requires_review", False)
        if needs_review != previous.get("requires_review", False):
            raise PixivError("updated")
        unmodified_source = needs_review and self.jobs.original_allowed(job)
        variant = SOURCE_ORIGINAL_VARIANT if unmodified_source else tomato.VERSION
        if needs_review and any(image["variant"] != variant or image["review_policy"] != self.reviewer.policy
                                or not re.fullmatch(r"[a-f0-9]{64}", image["original_sha256"])
                                or image["reviewed_at"] + self.settings.pixiv_job_ttl <= time.time() for image in images):
            raise PixivError("review_expired")
        if not needs_review and any(image["variant"] != "ordinary" for image in images):
            raise PixivError("updated")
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
        if unmodified_source and job["message_format"] == "file":
            raise PixivError("updated")
        heading = "已审核的成人体态参考" if needs_review else f"{metadata['title']}\n作者 {metadata['author']}"
        caption = (f"Pixiv 任务 #{job['id']} {heading}\n"
                   f"PID {job['pid']} · {len(images)}张 · {sum(image['size'] for image in images) / 1024 ** 2:.1f} MiB\n"
                   + ("原图 · 未混淆" if unmodified_source else "小番茄混淆 · 按原尺寸保存后解混淆\nhttps://xiaofanqiehunxiao.com/" if needs_review else f"https://www.pixiv.net/artworks/{job['pid']}"))
        if job["message_format"] == "file":
            if not needs_review:
                if not job.get("delivery_as_file") or len(images) != 1 or images[0]["variant"] != "ordinary":
                    raise PixivError("invalid_image")
                asset = images[0]
                extension = self.jobs.file_path(asset).suffix
                file = self.jobs.tickets(job, [asset])[0]
                return {"file": {"url": file["url"], "name": f"Pixiv_{job['pid']}_P{asset['page']}{extension}"},
                        "caption": caption}
            asset = images[0]
            name = f"Pixiv_{job['pid']}_P{asset['page']}_tomato.jpg"
            if len(images) > 1:
                build = asyncio.create_task(asyncio.to_thread(self.archive, job, images))
                try:
                    asset = await asyncio.shield(build)
                except asyncio.CancelledError:
                    await asyncio.gather(build, return_exceptions=True)
                    raise
                name = f"Pixiv_{job['pid']}_tomato.zip"
            file = self.jobs.tickets(job, [asset])[0]
            return {"file": {"url": file["url"], "name": name}, "caption": caption}
        return {"images": self.jobs.tickets(job), "caption": caption}
    async def prepare_ugoira(self, job, metadata, originals, images, identifier):
        if (job["message_format"] != "image_forward" or len(images) != 1 or len(originals) != 1
                or images[0]["variant"] != animation.VERSION
                or images[0]["source_hash"] != originals[0]["source_hash"]):
            raise PixivError("updated")
        await self.verified(images[0])
        caption = (f"Pixiv 任务 #{job['id']} 动图\n{metadata['title']}\n作者 {metadata['author']}\n"
                   f"PID {job['pid']} · {metadata.get('frame_count', 0)}帧 · "
                   f"{images[0]['size'] / 1024 ** 2:.1f} MiB\nhttps://www.pixiv.net/artworks/{job['pid']}")
        return {"images": self.jobs.tickets(job), "caption": caption}

    async def prepare_novel(self, job, previous, identifier):
        if job["message_format"] != "file" or previous.get("kind") != "novel":
            raise PixivError("updated")
        metadata, text = await self.api.novel(job["pid"])
        images = self.jobs.files(job["id"])
        source_hash = hashlib.sha256(text.encode()).hexdigest()
        if (len(images) != 1 or images[0]["variant"] != NOVEL_VARIANT
                or images[0]["source_hash"] != source_hash):
            raise PixivError("updated")
        await self.verified(images[0])
        job = self.jobs.delivery(identifier)
        caption = (f"Pixiv 任务 #{job['id']} 小说\n{metadata['title']}\n作者 {metadata['author']}\n"
                   f"PID {job['pid']} · {metadata.get('chars', 0)}字 · "
                   f"{images[0]['size'] / 1024 ** 2:.1f} MiB\nhttps://www.pixiv.net/novel/show.php?id={job['pid']}")
        file = self.jobs.tickets(job, [images[0]])[0]
        return {"file": {"url": file["url"], "name": f"Pixiv_Novel_{job['pid']}.txt"}, "caption": caption}

    def archive(self, job, images):
        source = ":".join(image["sha256"] for image in images)
        key = hashlib.sha256(f"archive:{job['pid']}:{self.reviewer.policy}:{source}".encode()).hexdigest()
        cached = self.jobs.cache(key)
        if cached:
            try:
                if digest_file(self.jobs.file_path(cached)) == cached["sha256"]:
                    cached.update(expires_at=time.time() + 900, accessed_at=time.time(),
                                  reviewed_at=min(image["reviewed_at"] for image in images))
                    with self.db.transaction() as conn:
                        self.jobs.store_cache(conn, cached)
                    return cached
            except (OSError, PixivError):
                pass
        size = sum(image["size"] for image in images) + 65536
        if key in self.jobs.protected_keys() or shutil.disk_usage(self.jobs.root).free < size + 1024 ** 3:
            raise PixivError("storage")
        relative = f"cache/{job['pid']}-{key}.zip"
        target = self.jobs.root.absolute() / relative
        temporary = self.jobs.root.absolute() / "tmp" / f"bundle-{secrets.token_hex(16)}.zip"
        now = time.time()
        reservation = {"cache_key": key, "pid": job["pid"], "page": 0, "source_hash": hashlib.sha256(source.encode()).hexdigest(),
                       "relative_path": relative, "sha256": "", "size": size, "mime": "application/zip",
                       "created_at": now, "accessed_at": now, "expires_at": now + 900, "variant": "tomato-archive-v1",
                       "original_sha256": hashlib.sha256(":".join(image["original_sha256"] for image in images).encode()).hexdigest(),
                       "review_policy": self.reviewer.policy, "reviewed_at": min(image["reviewed_at"] for image in images), "input_size": 0}
        with self.db.transaction() as conn:
            used = conn.execute("SELECT COALESCE(sum(size),0) FROM pixiv_cache").fetchone()[0]
            active = conn.execute("SELECT count(*) FROM pixiv_jobs WHERE state='downloading' AND lease_until>?", (now,)).fetchone()[0]
            previous = self.jobs.cache(key, conn)
            retained = used - (previous["size"] if previous else 0)
            if retained + size + active * self.settings.pixiv_max_job_bytes > self.settings.pixiv_cache_max_bytes:
                raise PixivError("storage")
            self.jobs.store_cache(conn, reservation)
        try:
            with zipfile.ZipFile(temporary, "x", compression=zipfile.ZIP_STORED) as archive:
                for image in images:
                    archive.write(self.jobs.file_path(image), f"{job['pid']}_P{image['page']}_tomato.jpg")
            os.replace(temporary, target)
            target.chmod(0o600)
            cached = {**reservation, "sha256": digest_file(target), "size": target.stat().st_size}
            with self.db.transaction() as conn:
                self.jobs.store_cache(conn, cached)
            return cached
        except BaseException:
            with self.db.transaction() as conn:
                conn.execute("DELETE FROM pixiv_cache WHERE cache_key=? AND sha256=''", (key,))
            raise
        finally:
            temporary.unlink(missing_ok=True)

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
                    if re.fullmatch(r"cache/[1-9][0-9]{0,19}-[a-f0-9]{64}\.(?:jpg|png|webp|gif|zip|txt)", image["relative_path"]) and not path.is_symlink():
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
            elif re.fullmatch(r"bundle-[a-f0-9]{32}\.zip", path.name) and not path.is_symlink() and path.stat().st_mtime < now - 300:
                path.unlink(missing_ok=True)
            elif re.fullmatch(r"novel-[a-f0-9]{32}\.txt", path.name) and not path.is_symlink() and path.stat().st_mtime < now - 300:
                path.unlink(missing_ok=True)
        for path in (self.jobs.root / "cache").iterdir():
            match = re.fullmatch(r"([1-9][0-9]{0,19})-([a-f0-9]{64})\.(?:jpg|png|webp|gif|zip|txt)", path.name)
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
