import asyncio
import hashlib
import io
import json
import os
import sqlite3
import threading
import time

import httpx
import numpy as np
import pytest
from PIL import Image
from pydantic import SecretStr

from apps.qqbot.router import Request, Router
from packages.core.config import Settings
from packages.core.db import Database, SCHEMA as CORE_SCHEMA
from packages.core.napcat import NapCatClient, SendUncertain
from packages.core.notifications import Dispatcher
from packages.core.pixiv import PixivClient, PixivError, PixivJobs, parse_source
from services.pixiv_downloader.client import PixivAPI, ordinary_metadata, validate_image
from services.pixiv_downloader.server import Worker, create_app
from services.pixiv_downloader.review import Reviewer
from services.pixiv_downloader import tomato


def png_bytes():
    output = io.BytesIO()
    Image.new("RGB", (2, 2), "blue").save(output, format="PNG")
    return output.getvalue()


PNG = png_bytes()


def cookie_file(path, value="test-session", expires=0):
    path.write_text("# Netscape HTTP Cookie File\n"
                    f"#HttpOnly_.pixiv.net\tTRUE\t/\tTRUE\t{expires}\tPHPSESSID\t{value}\n"
                    ".example.com\tTRUE\t/\tTRUE\t0\tother\tunrelated-secret\n")
    path.chmod(0o600)


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / "cookies.txt"
    cookie_file(path)
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
                        allowed_groups="100,200", pixiv_cookie_file=path,
                        onebot_access_token=SecretStr("test-onebot-token"),
                        pixiv_service_token=SecretStr("test-service-secret"))
    db = Database(settings.database_path)
    return settings, db, PixivJobs(settings, db)


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    async def public(*args):
        return True
    monkeypatch.setattr("services.pixiv_downloader.client._resolve_public_host", public)


def request(text="", *, user=900, kind="private", target=None, bot=800, message_id=None, addressed=False):
    return Request(bot, user, kind, target if target is not None else user, text,
                   addressed=addressed, message_id=message_id)


def work_body(pid="1001", count=1):
    return {"id": pid, "xRestrict": 0, "restrict": 0, "illustType": 0, "pageCount": count,
            "tags": {"tags": [{"tag": "ordinary"}]}, "illustTitle": "测试作品 [CQ:at,qq=all]", "userName": "作者",
            "urls": {"original": f"https://i.pximg.net/test/{pid}_p0.png"}}


class PixivTransport:
    def __init__(self, count=1):
        self.body = work_body(count=count)
        self.images = 0
        self.metadata_calls = 0
        self.logged_in = True
        self.requests = []
        self.failure = None

    def __call__(self, req):
        self.requests.append(req)
        if self.failure == "network":
            raise httpx.ConnectError("synthetic")
        if req.url.path == "/ajax/user/extra":
            assert "PHPSESSID=" in req.headers.get("cookie", "")
            return httpx.Response(200 if self.logged_in else 400, json={"error": not self.logged_in, "body": {"following": 1}})
        if req.url.host == "i.pximg.net":
            assert "cookie" not in req.headers and "authorization" not in req.headers
            self.images += 1
            return httpx.Response(200, content=PNG, headers={"Content-Type": "image/png"})
        if req.url.path.endswith("/pages"):
            return httpx.Response(200, json={"error": False, "body": [
                {"urls": {"original": f"https://i.pximg.net/test/1001_p{number}.png"}}
                for number in range(self.body["pageCount"])]})
        self.metadata_calls += 1
        return httpx.Response(200, json={"error": False, "body": self.body})


def worker_for(setup, count=1):
    settings, db, _ = setup
    transport = PixivTransport(count)
    api = PixivAPI(settings, httpx.MockTransport(transport))
    return Worker(settings, db, api=api), transport


def notice(db, key):
    with db.transaction() as conn:
        return dict(conn.execute("SELECT * FROM outbox WHERE dedupe_key=?", (key,)).fetchone())


async def prepared(setup, *, count=1, req=None, argument="1001"):
    _, _, jobs = setup
    worker, transport = worker_for(setup, count)
    identifier = jobs.submit(req or request(), argument)
    await worker.execute(jobs.claim(worker.worker_id))
    return identifier, worker, transport


@pytest.mark.parametrize("argument,expected", [
    ("1001", ("1001", 0)), ("1001 2", ("1001", 2)),
    ("https://www.pixiv.net/artworks/1001", ("1001", 0)),
    ("https://www.pixiv.net/en/artworks/1001?foo=bar 3", ("1001", 3)),
    ("https://pixiv.net/member_illust.php?mode=medium&illust_id=1001", ("1001", 0)),
])
def test_sources_and_one_based_pages(argument, expected):
    assert parse_source(argument) == expected


@pytest.mark.parametrize("argument", [
    "0", "-1", "01", "1001 0", "1001 -1", "1001 1 2", "1001 999999999999",
    "https://www.pixiv.net/artworks/1001 0", "https://www.pixiv.net/artworks/1001 -1",
    "https://www.pixiv.net.evil.test/artworks/1001", "https://127.0.0.1/artworks/1001",
    "https://secret@www.pixiv.net/artworks/1001", "https://www.pixiv.net:bad/artworks/1001",
    "https://www.pixiv.net/users/1001", "https://www.pixiv.net/artworks/1 https://www.pixiv.net/artworks/2",
])
def test_invalid_sources_rejected(argument):
    with pytest.raises(PixivError):
        parse_source(argument)


@pytest.mark.parametrize("change,code", [
    ({"xRestrict": 1}, "restricted"), ({"xRestrict": 2}, "restricted"),
    ({"xRestrict": None}, "unknown_rating"), ({"xRestrict": False}, "unknown_rating"),
    ({"xRestrict": "0"}, "unknown_rating"), ({"tags": None}, "unknown_rating"),
    ({"tags": {"tags": [{}]}}, "unknown_rating"), ({"restrict": 1}, "nonpublic"),
    ({"restrict": None}, "nonpublic"), ({"illustType": 2}, "unsupported"),
])
async def test_rating_and_access_fail_before_downloading_any_image(setup, change, code):
    _, _, jobs = setup
    worker, transport = worker_for(setup)
    transport.body.update(change)
    identifier = jobs.submit(request(), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(identifier)["error_code"] == code
    assert transport.images == 0 and list((worker.jobs.root / "cache").iterdir()) == []


@pytest.mark.parametrize("tag", ["R-18", "r18", "R-18G", "Ｒ－１８", "R−18G", "R-18作品"])
def test_restricted_tags_override_ordinary_rating(tag):
    body = work_body()
    body["tags"] = {"tags": [{"tag": tag}]}
    with pytest.raises(PixivError) as error:
        ordinary_metadata(body, "1001")
    assert error.value.code == "restricted"


async def test_direct_group_commands_alias_help_and_scope(setup):
    settings, db, jobs = setup
    router = Router(settings, db)
    for command in ("pixiv", "pid"):
        answer = await router.handle(request(f"/{command} 1001", user=901, kind="group", target=100))
        assert "已加入队列" in answer
    assert "/pixiv" in await router.handle(request("/help", kind="group", user=901, target=100, addressed=True))
    assert "未找到" in await router.handle(request("/pixiv 状态 1", kind="group", user=901, target=200))
    assert "发起者" in await router.handle(request("/pixiv 取消 1", kind="group", user=902, target=100))
    for req in [request("/pid 1001", user=901), request("/pid 1001", bot=801),
                request("/pid 1001", kind="group", user=901, target=999),
                request("/pixivx 1001", kind="group", user=901, target=100),
                request("1001", kind="group", user=901, target=100)]:
        assert await router.handle(req) is None
    assert jobs.get(1)["scope"] == "800:group:100"
    assert "关闭" in await router.handle(request("/feature pixiv off"))
    assert "关闭" in await router.handle(request("/pid 1001", kind="group", user=901, target=100))


def test_message_dedup_qq_limit_and_cancel_isolation(setup):
    _, _, jobs = setup
    req = request(message_id=55)
    assert jobs.submit(req, "1001") == jobs.submit(req, "1001")
    jobs.submit(request(kind="group", user=900, target=100), "1002")
    with pytest.raises(PixivError) as error:
        jobs.submit(request(kind="group", user=900, target=200), "1003")
    assert error.value.code == "user_busy"
    assert "未找到" in jobs.cancel(1, "800:group:100", 900)
    assert "已取消" in jobs.cancel(1, "800:private:900", 900)
    assert jobs.get(2)["state"] == "queued"


def test_global_queue_limit(setup):
    settings, db, _ = setup
    jobs = PixivJobs(settings.model_copy(update={"pixiv_max_pending": 1}), db)
    jobs.submit(request(), "1001")
    with pytest.raises(PixivError) as error:
        jobs.submit(request(kind="group", user=901, target=100), "1001")
    assert error.value.code == "busy"


async def test_single_and_multi_page_cache_reuse_and_page_selection(setup):
    _, db, jobs = setup
    first, worker, transport = await prepared(setup, count=2)
    assert jobs.get(first)["state"] == "ready" and transport.images == 2
    assert notice(db, jobs.get(first)["delivery_key"])["message_format"] == "image_forward"
    second = jobs.submit(request(kind="group", user=901, target=100), "1001 2")
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(second)["state"] == "ready" and transport.images == 2
    assert notice(db, jobs.get(second)["delivery_key"])["message_format"] == "image"
    assert [image["page"] for image in jobs.files(second)] == [2]
    assert jobs.get(first)["delivery_key"] != jobs.get(second)["delivery_key"]
    assert jobs.files(first)[1]["cache_key"] == jobs.files(second)[0]["cache_key"]


async def test_many_pages_and_page_out_of_range_fail_before_images(setup):
    _, _, jobs = setup
    worker, transport = worker_for(setup, 21)
    first = jobs.submit(request(), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(first)["error_code"] == "many_pages" and transport.images == 0
    second = jobs.submit(request(), "1001 22")
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(second)["error_code"] == "page"
    third = jobs.submit(request(), "1001 21")
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(third)["state"] == "ready" and transport.images == 1


async def test_cookie_auth_missing_expired_permissions_and_hot_reload(setup):
    settings, _, _ = setup
    transport = PixivTransport()
    api = PixivAPI(settings, httpx.MockTransport(transport))
    jar, _ = api.cookies()
    assert [cookie.name for cookie in jar] == ["PHPSESSID"]
    await api.ensure_login()
    settings.pixiv_cookie_file.chmod(0o644)
    with pytest.raises(PixivError, match="登录"):
        await api.ensure_login()
    cookie_file(settings.pixiv_cookie_file, expires=int(time.time()) - 1)
    with pytest.raises(PixivError, match="登录"):
        await api.ensure_login()
    cookie_file(settings.pixiv_cookie_file, value="updated-test-session")
    await api.ensure_login()
    assert len([req for req in transport.requests if req.url.path.endswith("extra")]) == 2
    settings.pixiv_cookie_file.unlink()
    with pytest.raises(PixivError, match="登录"):
        await api.ensure_login()


async def test_auth_failure_refunds_attempts_and_restart_recovers_lease(setup):
    settings, db, jobs = setup
    worker, transport = worker_for(setup)
    identifier = jobs.submit(request(), "1001")
    transport.logged_in = False
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(identifier)["state"] == "queued" and jobs.get(identifier)["attempts"] == 0
    assert "等待 Pixiv 登录" in jobs.status("800:private:900", 900)
    with db.transaction() as conn:
        conn.execute("UPDATE pixiv_jobs SET next_attempt=0")
    active = jobs.claim("old-worker")
    assert active["attempts"] == 1
    with db.transaction() as conn:
        conn.execute("UPDATE pixiv_jobs SET lease_until=0")
    restarted = PixivJobs(settings, Database(db.path))
    active = restarted.claim(worker.worker_id)
    assert active["attempts"] == 2
    transport.logged_in = True
    await worker.execute(active)
    assert jobs.get(identifier)["state"] == "ready"


async def test_network_retries_are_bounded(setup):
    _, db, jobs = setup
    worker, transport = worker_for(setup)
    transport.failure = "network"
    identifier = jobs.submit(request(), "1001")
    for _ in range(3):
        with db.transaction() as conn:
            conn.execute("UPDATE pixiv_jobs SET next_attempt=0")
        await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(identifier)["attempts"] == 3 and jobs.get(identifier)["state"] == "failed"
    assert jobs.claim(worker.worker_id) is None


async def test_cancel_download_and_cleanup_temporary_files(setup):
    _, _, jobs = setup
    worker, _ = worker_for(setup)
    identifier = jobs.submit(request(), "1001")
    active = jobs.claim(worker.worker_id)
    jobs.cancel(identifier, "800:private:900", 900)
    await worker.execute(active)
    assert jobs.get(identifier)["state"] == "cancelled"
    assert list((worker.jobs.root / "tmp").iterdir()) == []


async def test_expired_lease_and_revoked_group_are_reconciled(setup):
    _, db, jobs = setup
    first = jobs.submit(request(), "1001")
    second = jobs.submit(request(kind="group", user=901, target=100), "1002")
    with db.transaction() as conn:
        conn.execute("UPDATE pixiv_jobs SET deadline=0 WHERE id=?", (first,))
    db.set_state("access", "groups", [])
    jobs.reconcile()
    assert jobs.get(first)["state"] == "expired" and jobs.get(second)["state"] == "cancelled"


async def test_prepare_rechecks_rating_even_for_cached_images(setup):
    _, db, jobs = setup
    identifier, worker, transport = await prepared(setup)
    key = jobs.get(identifier)["delivery_key"]
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='sending' WHERE dedupe_key=?", (key,))
    transport.body["xRestrict"] = 1
    with pytest.raises(PixivError) as error:
        await worker.prepare(notice(db, key)["id"])
    assert error.value.code == "restricted" and transport.images == 1
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM pixiv_tickets").fetchone()[0] == 0


async def test_prepare_rejects_changed_original_and_wrong_target(setup):
    _, db, jobs = setup
    identifier, worker, transport = await prepared(setup)
    key = jobs.get(identifier)["delivery_key"]
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='sending' WHERE dedupe_key=?", (key,))
    transport.body["urls"]["original"] = "https://i.pximg.net/changed.png"
    with pytest.raises(PixivError) as error:
        await worker.prepare(notice(db, key)["id"])
    assert error.value.code == "updated"
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET target_id=901 WHERE dedupe_key=?", (key,))
    with pytest.raises(PixivError) as error:
        await worker.prepare(notice(db, key)["id"])
    assert error.value.code == "cancelled"


class QQTransport:
    def __init__(self, app, failure=None):
        self.app, self.failure = app, failure
        self.sent = []
        self.files = []

    async def __call__(self, req):
        if req.url.path == "/get_login_info":
            return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"user_id": 800}})
        if req.url.path == "/get_status":
            return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"online": True}})
        payload = json.loads(req.content)
        self.sent.append((req.url.path, payload))
        if "file" in payload:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(self.app)) as client:
                response = await client.get(payload["file"])
                assert response.status_code == 200
                self.files.append(response.content)
            return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"file_id": "test-file-id"}})
        contents = [node["data"]["content"] for node in payload["messages"]] if "messages" in payload else [payload["message"]]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(self.app)) as client:
            for content in contents:
                for segment in content:
                    if segment["type"] == "image":
                        response = await client.get(segment["data"]["file"])
                        assert response.status_code == 200
                        if response.headers["content-type"] == "image/png":
                            assert response.content == PNG
                        else:
                            with Image.open(io.BytesIO(response.content)) as image:
                                assert image.format == "JPEG"
        if self.failure == "timeout":
            raise httpx.ReadTimeout("synthetic acknowledgement loss")
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"message_id": 123}})


def delivery(setup, worker, failure=None):
    settings, db, _ = setup
    settings = settings.model_copy(update={"notification_interval": 0})
    app = create_app(settings, db, worker=worker)
    qq = QQTransport(app, failure)
    dispatcher = Dispatcher(settings, db, NapCatClient(settings, httpx.MockTransport(qq)))
    dispatcher.pixiv_client = PixivClient(settings, httpx.ASGITransport(app))
    return dispatcher, qq


@pytest.mark.parametrize("kind,count", [("private", 1), ("private", 2), ("group", 1), ("group", 2)])
async def test_complete_private_and_group_image_delivery_and_forward_nodes(setup, kind, count):
    _, db, jobs = setup
    req = request() if kind == "private" else request(kind="group", user=901, target=100)
    identifier, worker, transport = await prepared(setup, count=count, req=req)
    dispatcher, qq = delivery(setup, worker)
    key = jobs.get(identifier)["delivery_key"]
    assert await dispatcher.tick() == "media_uploading"
    await dispatcher.media_task
    assert notice(db, key)["status"] == "sent"
    assert transport.metadata_calls == 2
    action, payload = qq.sent[0]
    assert payload["user_id" if kind == "private" else "group_id"] == (900 if kind == "private" else 100)
    if count == 2:
        assert action == f"/send_{kind}_forward_msg"
        assert len(payload["messages"]) == 2
        assert all(node["data"]["uin"] == "800" for node in payload["messages"])
        assert payload["messages"][1]["data"]["content"][0]["data"]["text"].endswith("P2")
    else:
        assert action == f"/send_{kind}_msg" and payload["message"][0]["type"] == "image"
        await dispatcher.tick()
        assert notice(db, key + ":caption")["status"] == "sent"
        assert "PID 1001" in qq.sent[1][1]["message"][0]["data"]["text"]
    await dispatcher.close()


async def test_rating_changed_before_dispatch_blocks_send_and_reports_reason(setup):
    _, db, jobs = setup
    identifier, worker, transport = await prepared(setup)
    transport.body["tags"] = {"tags": [{"tag": "R-18"}]}
    dispatcher, qq = delivery(setup, worker)
    await dispatcher.tick()
    await dispatcher.media_task
    assert qq.sent == []
    assert notice(db, jobs.get(identifier)["delivery_key"])["status"] == "failed"
    assert jobs.get(identifier)["error_code"] == "restricted"


async def test_lost_upload_ack_requires_explicit_resend(setup):
    _, db, jobs = setup
    identifier, worker, _ = await prepared(setup)
    dispatcher, qq = delivery(setup, worker, "timeout")
    await dispatcher.tick()
    await dispatcher.media_task
    old_key = jobs.get(identifier)["delivery_key"]
    assert notice(db, old_key)["status"] == "uncertain"
    restarted, _ = delivery(setup, worker)
    await restarted.tick()
    assert len(qq.sent) == 1
    assert "加入队列" in jobs.resend(identifier, "800:private:900", 900)
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(identifier)["delivery_key"] != old_key
    assert notice(db, old_key)["status"] == "uncertain"


async def test_preparation_wait_does_not_block_plain_notifications(setup):
    _, db, jobs = setup
    _, worker, _ = await prepared(setup)
    dispatcher, qq = delivery(setup, worker)
    entered, release = asyncio.Event(), asyncio.Event()
    original = dispatcher.pixiv_client.prepare

    async def blocked(identifier):
        entered.set()
        await release.wait()
        return await original(identifier)

    dispatcher.pixiv_client.prepare = blocked
    await dispatcher.tick()
    await asyncio.wait_for(entered.wait(), .5)
    db.enqueue("gmail:during-image", "private", 900, "普通通知")
    await asyncio.wait_for(dispatcher.tick(), .5)
    assert qq.sent[0][1]["message"] == [{"type": "text", "data": {"text": "普通通知"}}]
    release.set()
    await dispatcher.media_task
    await dispatcher.close()


async def test_preparation_auth_failure_retains_delivery_without_spending_retries(setup):
    _, db, jobs = setup
    identifier, worker, _ = await prepared(setup)
    dispatcher, qq = delivery(setup, worker)

    async def auth_missing(identifier):
        raise PixivError("auth")

    dispatcher.pixiv_client.prepare = auth_missing
    await dispatcher.tick()
    await dispatcher.media_task
    row = notice(db, jobs.get(identifier)["delivery_key"])
    assert row["status"] == "pending" and row["attempts"] == 0 and qq.sent == []


async def test_internal_prepare_auth_tickets_range_expiry_and_revocation(setup):
    settings, db, jobs = setup
    identifier, worker, _ = await prepared(setup, req=request(kind="group", user=901, target=100))
    key = jobs.get(identifier)["delivery_key"]
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='sending'")
    app = create_app(settings, db, worker=worker)
    payload = {"outbox_id": notice(db, key)["id"]}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=settings.pixiv_internal_url) as client:
        assert (await client.post("/deliveries/prepare", json=payload)).status_code == 401
        response = await client.post("/deliveries/prepare", json=payload, headers={"Authorization": "Bearer test-service-secret"})
        assert response.status_code == 200
        url = response.json()["images"][0]["url"]
        token = url.rsplit("/", 1)[-1]
        response = await client.get(url, headers={"Range": "bytes=0-7"})
        assert response.status_code == 206 and response.content == PNG[:8]
        assert (await client.head(url)).headers["content-type"] == "image/png"
        with db.transaction() as conn:
            assert conn.execute("SELECT token_hash FROM pixiv_tickets").fetchone()[0] == hashlib.sha256(token.encode()).hexdigest()
        db.set_state("access", "groups", [])
        assert (await client.get(url)).status_code == 404
        db.set_state("access", "groups", [100])
        with db.transaction() as conn:
            conn.execute("UPDATE pixiv_tickets SET expires_at=0")
        assert (await client.get(url)).status_code == 404


@pytest.mark.parametrize("limit", ["pixiv_max_image_bytes", "pixiv_max_job_bytes"])
async def test_size_limits_never_deliver_partial_work(setup, limit):
    settings, db, _ = setup
    settings = settings.model_copy(update={limit: len(PNG) - 1})
    jobs = PixivJobs(settings, db)
    worker, _ = worker_for((settings, db, jobs), count=2)
    identifier = jobs.submit(request(), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(identifier)["error_code"] == "too_large"
    assert list((worker.jobs.root / "tmp").iterdir()) == []
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM outbox WHERE message_format IN ('image','image_forward')").fetchone()[0] == 0


async def test_download_timeout_cleans_partial_file(setup):
    settings, db, jobs = setup
    worker, _ = worker_for(setup)
    worker.settings = settings.model_copy(update={"pixiv_download_timeout": .03})

    async def blocked(entry, path, heartbeat):
        path.write_bytes(b"partial")
        await asyncio.sleep(30)

    worker.api.download = blocked
    identifier = jobs.submit(request(), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(identifier)["error_code"] == "timeout"
    assert list((worker.jobs.root / "tmp").iterdir()) == []


def test_validation_rejects_invalid_and_animated_images(tmp_path):
    path = tmp_path / "image"
    path.write_bytes(b"not-an-image")
    with pytest.raises(PixivError, match="校验"):
        validate_image(path)
    frames = [Image.new("RGB", (2, 2), color) for color in ("red", "blue")]
    frames[0].save(path, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    with pytest.raises(PixivError) as error:
        validate_image(path)
    assert error.value.code == "unsupported"


@pytest.mark.parametrize("url", ["http://i.pximg.net/a.png", "https://127.0.0.1/a.png", "file:///etc/passwd", "https://pximg.net.evil.test/a.png"])
async def test_untrusted_original_hosts_fail_before_fetch(setup, url):
    _, _, jobs = setup
    worker, transport = worker_for(setup)
    transport.body["urls"]["original"] = url
    identifier = jobs.submit(request(), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(identifier)["state"] == "failed" and transport.images == 0


async def test_cache_pressure_preserves_pending_images_then_collects_expired_files(setup):
    settings, db, jobs = setup
    identifier, worker, _ = await prepared(setup)
    cached = jobs.files(identifier)[0]
    path = jobs.file_path(cached)
    with db.transaction() as conn:
        conn.execute("UPDATE pixiv_cache SET expires_at=0")
    worker.settings = settings.model_copy(update={"pixiv_cache_max_bytes": 1})
    worker.cleanup()
    assert path.exists()
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='sent'")
    worker.cleanup()
    assert not path.exists()


async def test_corrupted_cache_is_replaced_after_prior_delivery(setup):
    _, db, jobs = setup
    identifier, worker, transport = await prepared(setup)
    cached = jobs.files(identifier)[0]
    path = jobs.file_path(cached)
    path.write_bytes(b"x" * cached["size"])
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='sent'")
    second = jobs.submit(request(), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(second)["state"] == "ready" and transport.images == 2
    assert path.read_bytes() == PNG


def test_orphaned_temp_directories_removed_after_restart(setup):
    _, _, _ = setup
    worker, _ = worker_for(setup)
    directory = worker.jobs.root / "tmp" / ("job-999-" + "f" * 32)
    directory.mkdir()
    (directory / "partial").write_bytes(b"old")
    os.utime(directory, (time.time() - 1000, time.time() - 1000))
    worker.cleanup()
    assert not directory.exists()


async def test_existing_video_queue_transactional_migration_preserves_records(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(CORE_SCHEMA.replace(",'image','image_forward'", ""))
        conn.execute("INSERT INTO outbox(id,dedupe_key,target_kind,target_id,body,status,created_at,message_format) VALUES(?,?,?,?,?,?,?,?)",
                     (51, "bili:old", "private", 900, "{}", "uncertain", 123, "video"))
    await asyncio.gather(*(asyncio.to_thread(Database, path) for _ in range(4)))
    db = Database(path)
    assert notice(db, "bili:old")["id"] == 51 and notice(db, "bili:old")["status"] == "uncertain"
    db.enqueue("pixiv:new", "private", 900, "{}", message_format="image_forward")
    with db.transaction() as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='outbox_ready'").fetchone()


async def test_native_image_timeout_keeps_uncertain_result(setup):
    settings, _, _ = setup

    async def timeout(req):
        raise httpx.ReadTimeout("synthetic")

    client = NapCatClient(settings, httpx.MockTransport(timeout))
    image = {"page": 1, "url": settings.pixiv_internal_url + "/media/" + "a" * 43}
    with pytest.raises(SendUncertain):
        await client.send_images("private", 900, [image], "caption")


async def test_recovered_credentials_clear_old_delivery_error(setup):
    _, db, jobs = setup
    identifier, worker, _ = await prepared(setup)
    key = jobs.get(identifier)["delivery_key"]
    with db.transaction() as conn:
        conn.execute("UPDATE pixiv_jobs SET error_code='auth' WHERE id=?", (identifier,))
    dispatcher, _ = delivery(setup, worker)
    await dispatcher.tick()
    await dispatcher.media_task
    assert notice(db, key)["status"] == "sent" and jobs.get(identifier)["error_code"] == ""


async def test_explicit_resends_each_report_their_own_terminal_failure(setup):
    _, db, jobs = setup
    identifier, worker, transport = await prepared(setup)
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='sent'")
    transport.body["xRestrict"] = 1
    for _ in range(2):
        assert "加入队列" in jobs.resend(identifier, "800:private:900", 900)
        await worker.execute(jobs.claim(worker.worker_id))
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM outbox WHERE dedupe_key LIKE ?", (f"pixiv:{identifier}:error:%",)).fetchone()[0] == 2
    assert transport.images == 1


def review_answer(**overrides):
    return json.dumps({"nonsexual_adult_anatomy": True, "explicit_sexual_content": False,
                       "sexualized_presentation": False, "minor_or_ambiguous_age": False,
                       "graphic_violence": False, "uncertain": False, "confidence": .99, **overrides})


class FakeReviewer:
    configured = True
    policy = "a" * 64

    def __init__(self, error=None):
        self.calls = 0
        self.error = error

    async def check(self, path):
        self.calls += 1
        with Image.open(path) as image:
            assert image.mode == "RGB"
        if self.error:
            raise PixivError(self.error)


def reviewed_setup(base, *, count=1, mode="file", reviewer=None):
    settings, db, _ = base
    settings = settings.model_copy(update={"pixiv_r18_review_enabled": True, "pixiv_review_delivery": mode})
    jobs = PixivJobs(settings, db)
    worker, transport = worker_for((settings, db, jobs), count)
    worker.reviewer = reviewer or FakeReviewer()
    transport.body["xRestrict"] = 1
    return (settings, db, jobs), worker, transport


@pytest.mark.parametrize("override,code", [
    ({"explicit_sexual_content": True}, "review_denied"),
    ({"sexualized_presentation": True}, "review_denied"),
    ({"minor_or_ambiguous_age": True}, "review_denied"),
    ({"graphic_violence": True}, "review_denied"),
    ({"nonsexual_adult_anatomy": False}, "review_denied"),
    ({"uncertain": True}, "review_uncertain"), ({"confidence": .94}, "review_uncertain"),
    ({"confidence": True}, "review_uncertain"), ({"confidence": float("nan")}, "review_uncertain"),
    ({"explicit_sexual_content": "false"}, "review_uncertain"),
])
def test_review_rejects_negative_ambiguous_or_malformed_classification(override, code):
    with pytest.raises(PixivError) as error:
        Reviewer.validate(review_answer(**override))
    assert error.value.code == code


@pytest.mark.parametrize("result", ["yes", "```json\n{}\n```", "{}", "[]", "null", '{"confidence":1}'])
def test_review_requires_complete_strict_json(result):
    with pytest.raises(PixivError) as error:
        Reviewer.validate(result)
    assert error.value.code == "review_uncertain"


def test_review_accepts_only_unambiguous_adult_nonsexual_reference():
    Reviewer.validate(review_answer())


async def test_review_sends_only_isolated_image_to_selected_model(setup, tmp_path):
    settings, _, _ = setup
    settings = settings.model_copy(update={"llm_base_url": "https://model.test", "llm_model": "chat-model", "pixiv_review_model": "review-model"})

    class LLM:
        configured = True
        calls = []

        async def complete(self, messages, **kwargs):
            self.calls.append((messages, kwargs))
            return review_answer()

    path = tmp_path / "normalized.png"
    path.write_bytes(PNG)
    llm = LLM()
    reviewer = Reviewer(settings, llm)
    await reviewer.check(path)
    messages, kwargs = llm.calls[0]
    assert len(messages) == 2 and messages[1]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert kwargs["model"] == "review-model" and kwargs["temperature"] == 0
    assert "cookie" not in json.dumps(messages).lower() and "history" not in kwargs


@pytest.mark.parametrize("count,kind", [(1, "private"), (2, "private"), (1, "group"), (2, "group")])
async def test_approved_reference_delivery_keeps_single_file_and_forwards_multiple_pages(setup, count, kind):
    active, worker, transport = reviewed_setup(setup, count=count)
    _, db, jobs = active
    req = request() if kind == "private" else request(kind="group", user=901, target=100)
    identifier = jobs.submit(req, "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    job = jobs.get(identifier)
    assert job["state"] == "ready" and worker.reviewer.calls == count
    images = jobs.files(identifier)
    assert all(image["variant"] == tomato.VERSION and image["review_policy"] == worker.reviewer.policy for image in images)
    assert all(image["relative_path"].endswith(".jpg") for image in images)
    assert list((worker.jobs.root / "tmp").iterdir()) == []
    assert notice(db, job["delivery_key"])["message_format"] == ("file" if count == 1 else "image_forward")
    dispatcher, qq = delivery(active, worker)
    await dispatcher.tick()
    await dispatcher.media_task
    assert notice(db, job["delivery_key"])["status"] == "sent"
    if count > 1:
        action, payload = qq.sent[0]
        assert action == f"/send_{kind}_forward_msg" and not qq.files
        nodes = payload["messages"]
        assert len(nodes) == count
        for page, node in enumerate(nodes, start=1):
            caption, image = node["data"]["content"]
            assert caption["data"]["text"].endswith(f"P{page}")
            assert "小番茄混淆" in caption["data"]["text"]
            assert image["type"] == "image"
        assert transport.images == count
        await dispatcher.close()
        return
    assert qq.sent[0][0] == f"/upload_{kind}_file"
    with Image.open(io.BytesIO(qq.files[0])) as image:
        assert image.format == "JPEG"
    caption = notice(db, job["delivery_key"] + ":caption")["body"]
    assert "小番茄混淆" in caption and "pixiv.net/artworks/" not in caption
    assert transport.images == count


@pytest.mark.parametrize("code", ["review_denied", "review_uncertain", "review_unavailable"])
async def test_failed_review_never_persists_or_delivers_original(setup, code):
    active, worker, _ = reviewed_setup(setup, reviewer=FakeReviewer(code))
    _, db, jobs = active
    identifier = jobs.submit(request(), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(identifier)["state"] == "failed" and jobs.get(identifier)["error_code"] == code
    assert list((worker.jobs.root / "cache").iterdir()) == []
    assert list((worker.jobs.root / "tmp").iterdir()) == []
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM outbox WHERE message_format!='text'").fetchone()[0] == 0


async def test_cached_reference_is_reviewed_again_for_each_request(setup):
    active, worker, transport = reviewed_setup(setup)
    _, _, jobs = active
    first = jobs.submit(request(), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    key = jobs.files(first)[0]["cache_key"]
    second = jobs.submit(request(kind="group", user=901, target=100), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.files(second)[0]["cache_key"] == key
    assert worker.reviewer.calls == 2 and transport.images == 2
    worker.reviewer.error = "review_denied"
    third = jobs.submit(request(kind="group", user=902, target=100), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(third)["state"] == "failed" and jobs.files(third) == []


async def test_all_selected_pages_must_pass_before_a_gallery_is_deliverable(setup):
    class SecondPageFails(FakeReviewer):
        async def check(self, path):
            await super().check(path)
            if self.calls == 2:
                raise PixivError("review_denied")

    active, worker, _ = reviewed_setup(setup, count=2, reviewer=SecondPageFails())
    _, db, jobs = active
    identifier = jobs.submit(request(), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(identifier)["state"] == "failed"
    assert len(jobs.files(identifier)) == 1
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM outbox WHERE message_format!='text'").fetchone()[0] == 0


async def test_missing_review_model_blocks_before_fetching_rated_image(setup):
    active, worker, transport = reviewed_setup(setup)
    settings, _, jobs = active
    worker.reviewer = Reviewer(settings)
    identifier = jobs.submit(request(), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(identifier)["error_code"] == "review_unavailable" and transport.images == 0


async def test_review_policy_change_and_rating_change_invalidate_queued_derivative(setup):
    active, worker, transport = reviewed_setup(setup)
    _, db, jobs = active
    identifier = jobs.submit(request(), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    key = jobs.get(identifier)["delivery_key"]
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='sending' WHERE dedupe_key=?", (key,))
    worker.reviewer.policy = "b" * 64
    with pytest.raises(PixivError) as error:
        await worker.prepare(notice(db, key)["id"])
    assert error.value.code == "review_expired"
    transport.body["xRestrict"] = 0
    with pytest.raises(PixivError) as error:
        await worker.prepare(notice(db, key)["id"])
    assert error.value.code == "updated"


@pytest.mark.parametrize("size", [(1, 1), (1, 9), (9, 1), (3, 2), (2, 3), (7, 5), (5, 7), (33, 32)])
def test_tomato_permutation_is_bijective_and_reversible(size):
    width, height = size
    points = list(tomato.curve(width, height))
    assert len(points) == len(set(points)) == width * height
    assert all(0 <= x < width and 0 <= y < height for x, y in points)
    pixels = np.arange(width * height * 3, dtype=np.uint32).reshape(height, width, 3)
    assert np.array_equal(tomato.permute(tomato.permute(pixels), reverse=True), pixels)


def test_tomato_uses_web_tool_golden_shift_for_small_rectangle():
    pixels = np.repeat(np.arange(6, dtype=np.uint8)[:, None], 3, axis=1).reshape(2, 3, 3)
    # Curve (0,0),(0,1),(1,1),(2,1),(2,0),(1,0), offset round(phi*6)=4.
    assert tomato.permute(pixels)[:, :, 0].tolist() == [[4, 3, 0], [5, 2, 1]]


@pytest.mark.parametrize("width,height,digest", [
    (3, 2, "9af755ff32b586c3d889b707fc44eb4123f7498641fa7847b907aa484b38239a"),
    (5, 7, "6dcfd650241ae052a8b36d7637b8496bd1222f0794854009ab6cd90f7c3fcd50"),
    (8, 8, "568d4b4aee37f1723fab7c980d25dad44e31bfabf0a0453bf4c8149011ab5802"),
    (17, 4, "706f8c25772014594e6f18384fb88faf161d33f70445e2b3670a666b7a52d5e2"),
])
def test_tomato_matches_pixel_vectors_generated_by_original_website(width, height, digest):
    pixels = np.arange(width * height * 3, dtype=np.uint8).reshape(height, width, 3)
    assert hashlib.sha256(tomato.permute(pixels).tobytes()).hexdigest() == digest


def test_normalization_preserves_visible_content_and_web_upload_limits(tmp_path):
    original, output = tmp_path / "transparent.png", tmp_path / "normalized.png"
    Image.new("RGBA", (4500, 2200), (255, 0, 0, 0)).save(original)
    tomato.normalize(original, output)
    with Image.open(output) as image:
        assert image.mode == "RGB" and image.getpixel((0, 0)) == (255, 255, 255)
        assert max(image.size) <= 4000 and image.width * image.height <= 8_000_000


async def test_legacy_cache_migration_retains_normal_images_without_review_proof(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    db = Database(settings.database_path)
    with db.transaction() as conn:
        conn.execute("CREATE TABLE pixiv_cache(cache_key TEXT PRIMARY KEY,pid TEXT NOT NULL,page INTEGER NOT NULL,source_hash TEXT NOT NULL,"
                     "relative_path TEXT NOT NULL,sha256 TEXT NOT NULL,size INTEGER NOT NULL,mime TEXT NOT NULL,created_at REAL NOT NULL,"
                     "accessed_at REAL NOT NULL,expires_at REAL NOT NULL)")
        conn.execute("INSERT INTO pixiv_cache VALUES(?,?,?,?,?,?,?,?,?,?,?)", ("a" * 64, "1001", 1, "b" * 64,
                     "cache/1001-" + "a" * 64 + ".png", hashlib.sha256(PNG).hexdigest(), len(PNG), "image/png", 1, 1, time.time() + 1000))
    await asyncio.gather(*(asyncio.to_thread(PixivJobs, settings, Database(settings.database_path)) for _ in range(3)))
    cached = PixivJobs(settings, db).cache("a" * 64)
    assert cached["sha256"] == hashlib.sha256(PNG).hexdigest() and cached["variant"] == "ordinary"
    assert cached["review_policy"] == "" and cached["reviewed_at"] == 0


async def test_restricted_request_cannot_reuse_unreviewed_ordinary_cache(setup):
    _, _, base_jobs = setup
    identifier, _, _ = await prepared(setup)
    active, worker, _ = reviewed_setup(setup, reviewer=FakeReviewer("review_denied"))
    _, db, jobs = active
    second = jobs.submit(request(kind="group", user=901, target=100), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(second)["error_code"] == "review_denied" and jobs.files(second) == []
    assert jobs.files(identifier)[0]["variant"] == "ordinary"
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='sending' WHERE dedupe_key=?", (base_jobs.get(identifier)["delivery_key"],))
    worker.reviewer.error = None
    with pytest.raises(PixivError) as error:
        await worker.prepare(notice(db, jobs.get(identifier)["delivery_key"])["id"])
    assert error.value.code == "updated"


async def test_approved_reference_can_use_explicit_chat_image_mode(setup):
    active, worker, _ = reviewed_setup(setup, mode="image")
    _, db, jobs = active
    identifier = jobs.submit(request(), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    assert notice(db, jobs.get(identifier)["delivery_key"])["message_format"] == "image"
    dispatcher, qq = delivery(active, worker)
    await dispatcher.tick()
    await dispatcher.media_task
    assert notice(db, jobs.get(identifier)["delivery_key"])["status"] == "sent"
    assert qq.sent[0][1]["message"][0]["type"] == "image"


async def test_zip_reserves_capacity_atomically_and_releases_failed_reservation(setup, monkeypatch):
    active, worker, _ = reviewed_setup(setup, count=2)
    _, db, jobs = active
    identifier = jobs.submit(request(), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    job = jobs.get(identifier)
    files = jobs.files(identifier)

    def failed_zip(*args, **kwargs):
        with db.transaction() as conn:
            reservation = conn.execute("SELECT * FROM pixiv_cache WHERE page=0").fetchone()
            assert reservation and reservation["sha256"] == ""
        raise OSError("simulated disk failure")

    monkeypatch.setattr("services.pixiv_downloader.server.zipfile.ZipFile", failed_zip)
    with pytest.raises(OSError):
        worker.archive(job, files)
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM pixiv_cache WHERE page=0").fetchone()[0] == 0
    assert list((worker.jobs.root / "tmp").iterdir()) == []


async def test_cancelled_prepare_retains_pid_lock_until_archive_thread_finishes(setup, monkeypatch):
    active, worker, _ = reviewed_setup(setup, count=2)
    _, db, jobs = active
    identifier = jobs.submit(request(), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    key = jobs.get(identifier)["delivery_key"]
    with db.transaction() as conn:
        # An existing outbox entry may still use the legacy ZIP delivery format.
        conn.execute("UPDATE outbox SET status='sending',message_format='file' WHERE dedupe_key=?", (key,))
    entered, release = threading.Event(), threading.Event()
    original = worker.archive

    def slow_archive(job, images):
        entered.set()
        release.wait(timeout=5)
        return original(job, images)

    monkeypatch.setattr(worker, "archive", slow_archive)
    task = asyncio.create_task(worker.prepare(notice(db, key)["id"]))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        await asyncio.sleep(.02)
        assert worker.lock("1001") is None
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    lock = worker.lock("1001")
    assert lock is not None
    lock.close()
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM pixiv_tickets").fetchone()[0] == 0
