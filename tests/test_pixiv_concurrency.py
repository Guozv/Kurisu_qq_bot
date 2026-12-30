import asyncio
import hashlib
import io
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from PIL import Image

from apps.qqbot.router import Request
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import SendUncertain
from packages.core.notifications import Dispatcher
from packages.core.pixiv import PixivError, PixivJobs
from services.pixiv_downloader.server import Worker


@pytest.fixture
def setup(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
                        allowed_groups="100,200", notification_interval=0.5,
                        pixiv_max_pending=1, pixiv_user_max_pending=1)
    db = Database(settings.database_path)
    return settings, db, PixivJobs(settings, db)


def private_request(message_id=None):
    return Request(800, 900, "private", 900, "", message_id=message_id)


def ready_job(db, jobs, status="pending"):
    identifier = jobs.submit(private_request(), "1001")
    key = f"pixiv:{identifier}:result:test"
    with db.transaction() as conn:
        db.enqueue(key, "private", 900, json.dumps({"job_id": identifier, "delivery_key": key}),
                   time.time() + 3600, conn, message_format="image_forward")
        conn.execute("UPDATE pixiv_jobs SET state='ready',delivery_key=? WHERE id=?", (key, identifier))
        conn.execute("UPDATE outbox SET status=? WHERE dedupe_key=?", (status, key))
        conn.execute("INSERT INTO pixiv_job_files VALUES(?,?,?)", (identifier, 1, "a" * 64))
    return identifier, key


@pytest.mark.parametrize("status,counts_toward_limit", [
    ("pending", True), ("sending", True), ("uncertain", False),
    ("sent", False), ("failed", False), ("cancelled", False), ("expired", False),
])
def test_only_active_deliveries_reserve_request_capacity(setup, status, counts_toward_limit):
    settings, db, jobs = setup
    identifier, key = ready_job(db, jobs, status)
    restarted = PixivJobs(settings, Database(db.path))
    if counts_toward_limit:
        with pytest.raises(PixivError) as error:
            restarted.submit(private_request(), "1002")
        assert error.value.code == "busy"
    else:
        assert restarted.submit(private_request(), "1002") != identifier
    assert restarted.get(identifier)["delivery_status"] == status
    assert restarted.get(identifier)["delivery_key"] == key
    if status == "uncertain":
        assert "a" * 64 in restarted.protected_keys()


def test_user_capacity_is_checked_separately_from_global_capacity(setup):
    settings, db, jobs = setup
    settings = settings.model_copy(update={"pixiv_max_pending": 20})
    jobs = PixivJobs(settings, db)
    ready_job(db, jobs, "uncertain")
    jobs.submit(private_request(), "1002")
    with pytest.raises(PixivError) as error:
        jobs.submit(private_request(), "1003")
    assert error.value.code == "user_busy"


def test_concurrent_requests_are_queued_with_atomic_limits(setup):
    settings, db, _ = setup
    jobs = PixivJobs(settings.model_copy(update={"pixiv_max_pending": 20, "pixiv_user_max_pending": 10}), db)

    def submit(number):
        try:
            return jobs.submit(private_request(number), str(1001 + number))
        except PixivError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(submit, range(12)))
    assert len({result for result in results if isinstance(result, int)}) == 10
    assert results.count("user_busy") == 2
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM pixiv_jobs WHERE state='queued'").fetchone()[0] == 10


class DeliveryClient:
    def __init__(self, *, fail=False):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.active = False
        self.fail = fail
        self.calls = []

    async def ready(self):
        return True

    async def send_images(self, kind, target_id, images, caption, *, forward=False):
        self.active = True
        self.calls.append("image")
        self.started.set()
        try:
            await self.release.wait()
            if self.fail:
                raise SendUncertain("synthetic acknowledgement loss")
        finally:
            self.active = False
        return {"message_id": len(self.calls)}

    async def send_forward(self, kind, target_id, title, nodes):
        assert not self.active
        self.calls.append("forward")
        return {"message_id": len(self.calls)}

    async def send_group_forward(self, target_id, title, nodes):
        return await self.send_forward("group", target_id, title, nodes)

    async def send(self, kind, target_id, text):
        self.calls.append("text")
        return {"message_id": len(self.calls)}


async def prepare_delivery(identifier):
    return {"images": [{"page": 1, "url": "http://pixiv:8093/media/" + "a" * 43}],
            "caption": "synthetic ordinary illustration"}


async def test_forwards_wait_for_media_while_plain_notifications_continue(setup):
    settings, db, jobs = setup
    ready_job(db, jobs)
    db.enqueue("pixiv:status:test", "private", 900, json.dumps({"title": "status", "nodes": ["ready"]}),
               message_format="forward")
    db.enqueue("steam:legacy:test", "group", 100, "Steam notification")
    db.enqueue("gmail:test", "private", 900, "ordinary notification")
    client = DeliveryClient()
    dispatcher = Dispatcher(settings.model_copy(update={"notification_interval": 0}), db, client)
    dispatcher.pixiv_client.prepare = prepare_delivery
    try:
        assert await dispatcher.tick() == "media_uploading"
        await asyncio.wait_for(client.started.wait(), 1)
        await asyncio.wait_for(dispatcher.tick(), 1)
        assert client.calls == ["image", "text"]
        assert await dispatcher.tick() == "media_uploading"
        client.release.set()
        await dispatcher.media_task
        await dispatcher.tick()
        await dispatcher.tick()
        assert client.calls == ["image", "text", "forward", "forward"]
    finally:
        client.release.set()
        await dispatcher.close()


async def test_unknown_delivery_releases_capacity_and_reports_the_job_once(setup):
    settings, db, jobs = setup
    identifier, key = ready_job(db, jobs)
    client = DeliveryClient(fail=True)
    client.release.set()
    dispatcher = Dispatcher(settings.model_copy(update={"notification_interval": 0}), db, client)
    dispatcher.pixiv_client.prepare = prepare_delivery
    await dispatcher.tick()
    await dispatcher.media_task
    assert jobs.get(identifier)["delivery_status"] == "uncertain"
    jobs.submit(private_request(), "1002")
    assert "a" * 64 in jobs.protected_keys()
    with db.transaction() as conn:
        notice = conn.execute("SELECT * FROM outbox WHERE dedupe_key=?", (f"pixiv:{identifier}:delivery-status",)).fetchone()
        text = json.loads(notice["body"])["nodes"][0]
        assert f"#{identifier}" in text and f"#pixiv 重发 {identifier}" in text
    await dispatcher.tick()
    await dispatcher.close()
    restarted = Dispatcher(settings, Database(db.path), client)
    await restarted.tick()
    assert client.calls == ["image", "forward"]
    await restarted.close()


@pytest.mark.parametrize("legacy", [False, True])
async def test_resending_a_job_does_not_repeat_its_uncertain_notice(setup, legacy):
    settings, db, jobs = setup
    identifier, original_key = ready_job(db, jobs)
    client = DeliveryClient(fail=True)
    client.release.set()
    dispatcher = Dispatcher(settings.model_copy(update={"notification_interval": 0}), db, client)
    dispatcher.pixiv_client.prepare = prepare_delivery
    if legacy:
        old_key = f"pixiv:{identifier}:result:legacy:delivery-status"
        db.enqueue(old_key, "private", 900, json.dumps({"title": "status", "nodes": ["old notice"]}),
                   message_format="forward")
        with db.transaction() as conn:
            conn.execute("UPDATE outbox SET status='sent' WHERE dedupe_key=?", (old_key,))
    await dispatcher.tick()
    await dispatcher.media_task
    await dispatcher.tick()
    key = original_key + "-second"
    with db.transaction() as conn:
        conn.execute("UPDATE pixiv_jobs SET delivery_key=? WHERE id=?", (key, identifier))
        db.enqueue(key, "private", 900, json.dumps({"job_id": identifier, "delivery_key": key}),
                   time.time() + 3600, conn, message_format="image_forward")
    await dispatcher.tick()
    await dispatcher.media_task
    with db.transaction() as conn:
        notices = conn.execute("SELECT * FROM outbox WHERE dedupe_key LIKE ?", (f"pixiv:{identifier}:%delivery-status",)).fetchall()
        assert len(notices) == 1
        assert conn.execute("SELECT count(*) FROM outbox WHERE status='uncertain' AND message_format='image_forward'").fetchone()[0] == 2
    await dispatcher.close()


async def test_native_media_failure_is_visible_in_task_status(setup):
    settings, db, jobs = setup
    identifier, key = ready_job(db, jobs)
    client = DeliveryClient()

    async def failed(*args, **kwargs):
        raise SendUncertain("Native upload failed", reason="qq_media_transfer_failed")

    client.send_images = failed
    dispatcher = Dispatcher(settings, db, client)
    dispatcher.pixiv_client.prepare = prepare_delivery
    await dispatcher.tick()
    await dispatcher.media_task
    assert jobs.get(identifier)["error_code"] == "qq_media"
    assert "QQ媒体传输失败" in jobs.status("800:private:900", 900, identifier)
    with db.transaction() as conn:
        assert conn.execute("SELECT last_error FROM outbox WHERE dedupe_key=?", (key,)).fetchone()[0] == "qq_media_transfer_failed"
    await dispatcher.close()


def test_interrupted_delivery_keeps_its_record_and_releases_capacity(setup):
    settings, db, jobs = setup
    identifier, key = ready_job(db, jobs, "sending")
    Dispatcher(settings, db, DeliveryClient())
    jobs.submit(private_request(), "1002")
    assert jobs.get(identifier)["delivery_status"] == "uncertain"
    assert jobs.get(identifier)["delivery_key"] == key
    assert "a" * 64 in jobs.protected_keys()


class DownloadAPI:
    def __init__(self):
        buffer = io.BytesIO()
        Image.new("RGB", (2, 2), "blue").save(buffer, format="PNG")
        self.data = buffer.getvalue()
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.active = 0
        self.maximum_active = 0

    async def ensure_login(self):
        return True

    async def work(self, pid, page):
        return {"kind": "illust", "title": "ordinary illustration", "author": "test", "pid": pid}, [
            {"page": 1, "source_hash": hashlib.sha256(pid.encode()).hexdigest()},
        ]

    async def download(self, entry, path, heartbeat):
        self.active += 1
        self.maximum_active = max(self.maximum_active, self.active)
        if self.active == 2:
            self.started.set()
        try:
            await self.release.wait()
            heartbeat()
            path.write_bytes(self.data)
            return len(self.data), hashlib.sha256(self.data).hexdigest()
        finally:
            self.active -= 1


async def test_worker_downloads_two_and_keeps_the_next_request_queued(setup):
    settings, db, _ = setup
    settings = settings.model_copy(update={"pixiv_max_pending": 20, "pixiv_user_max_pending": 10})
    jobs = PixivJobs(settings, db)
    identifiers = [jobs.submit(private_request(number), str(1001 + number)) for number in range(3)]
    api = DownloadAPI()
    worker = Worker(settings, db, api=api)
    task = asyncio.create_task(worker.run())
    try:
        await asyncio.wait_for(api.started.wait(), 8)
        assert [jobs.get(identifier)["state"] for identifier in identifiers] == ["downloading", "downloading", "queued"]
        api.release.set()
        async with asyncio.timeout(8):
            while any(jobs.get(identifier)["state"] != "ready" for identifier in identifiers):
                await asyncio.sleep(0.05)
        assert api.maximum_active == 2
        assert all(jobs.get(identifier)["delivery_status"] == "pending" for identifier in identifiers)
    finally:
        api.release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
