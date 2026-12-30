import asyncio
import hashlib
import json
import os
import signal
import sqlite3
import sys
import time
from types import SimpleNamespace

import httpx
import pytest

from apps.qqbot.router import Request, Router
from packages.core.bilibili import BiliError, BiliJobs, parse_source, safe_name
from packages.core.config import Settings
from packages.core.db import Database, SCHEMA
from packages.core.napcat import NapCatClient, SendRejected, SendUncertain
from packages.core.notifications import Dispatcher
from services.bilibili_downloader.runner import Downloader, choices, error_code
from services.bilibili_downloader.server import Worker, create_app

BV = "BV13x41117TL"
OTHER_BV = "BV1bK411W797"


@pytest.fixture
def setup(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
                        allowed_groups="100,200")
    db = Database(settings.database_path)
    return settings, db, BiliJobs(settings, db)


def request(text="", *, kind="private", user=900, target=None, bot=800, message_id=None, addressed=False):
    return Request(bot, user, kind, target if target is not None else user, text,
                   addressed=addressed, message_id=message_id)


def row(db, key):
    with db.transaction() as conn:
        return dict(conn.execute("SELECT * FROM outbox WHERE dedupe_key=?", (key,)).fetchone())


class FakeDownloader:
    def __init__(self):
        self.downloads = 0

    async def resolve(self, source):
        return parse_source(source)

    async def metadata(self, job, directory):
        return {"title": "标题 / [CQ:at,qq=all]", "formats": []}

    async def download(self, job, directory, metadata):
        self.downloads += 1
        path = directory / "video.mp4"
        path.write_bytes(b"validated-test-video")
        return path

    async def probe(self, job, path):
        return 720, True, 1.5


async def prepared(setup, *, req=None):
    settings, db, jobs = setup
    identifier = jobs.submit(req or request(), BV)
    worker = Worker(settings, db, downloader=FakeDownloader())
    await worker.execute(jobs.claim(worker.worker_id))
    return identifier, worker


@pytest.mark.parametrize("text,expected,part", [
    (BV, BV, 1), ("bv" + BV[2:], BV, 1), ("Bv" + BV[2:], BV, 1),
    (f"分享【视频】 https://www.bilibili.com/video/{BV}/?p=2&share_source=copy 。", BV, 2),
    (f"http://m.bilibili.com/video/{BV}?p=3", BV, 3),
    ("https://b23.tv/Ab123d", "", 1),
    ("https://www.bilibili.com/video/av1074402/?p=2", "", 2),
])
def test_single_video_sources(text, expected, part):
    source, bvid, actual_part = parse_source(text)
    assert bvid == expected and actual_part == part
    assert source.startswith("https://")
    assert "share_source" not in source


@pytest.mark.parametrize("source", [
    "https://127.0.0.1/video/" + BV, "https://www.bilibili.com.evil.test/video/" + BV,
    "https://user:password@www.bilibili.com/video/" + BV,
    "https://www.bilibili.com:invalid/video/" + BV,
    f"https://www.bilibili.com/video/{BV}?p=0", f"https://www.bilibili.com/video/{BV}?p=1&p=2",
    f"{BV} {OTHER_BV}", "https://b23.tv/a1 https://b23.tv/b2",
    "https://www.bilibili.com/bangumi/play/ep1", "https://b23.tv/../../etc/passwd", "--exec rm",
])
def test_invalid_or_ambiguous_sources_rejected(source):
    with pytest.raises(BiliError):
        parse_source(source)


async def test_direct_group_entry_help_switch_and_scope(setup):
    settings, db, jobs = setup
    router = Router(settings, db)
    accepted = await router.handle(request(f"#bili {BV}", kind="group", target=100, user=901))
    assert "任务 #1" in accepted
    assert jobs.get(1)["scope"] == "800:group:100"
    assert "#bili" in await router.handle(request("#help", kind="group", target=100, user=901, addressed=True))
    for req in (request(f"#bili {BV}", user=901), request(f"#bili {BV}", bot=801),
                request(f"#bili {BV}", kind="group", target=999, user=901),
                request(f"/bilibilix {BV}", kind="group", target=100, user=901),
                request(BV, kind="group", target=100, user=901)):
        assert await router.handle(req) is None
    assert "未找到" in await router.handle(request("#bili 状态 1", kind="group", target=200, user=901))
    assert "关闭" in await router.handle(request("#feature bili off"))
    assert "关闭" in await router.handle(request(f"#bili {BV}", kind="group", target=100, user=901))
    assert "开启" in await router.handle(request("#feature bili on"))


def test_job_dedup_limits_and_cancel_permissions(setup):
    _, db, jobs = setup
    req = request(kind="group", target=100, user=901, message_id=11)
    first = jobs.submit(req, BV)
    assert jobs.submit(req, BV) == first
    second = jobs.submit(request(kind="group", target=200, user=901), OTHER_BV)
    with pytest.raises(BiliError, match="未完成"):
        jobs.submit(request(kind="group", target=100, user=901), BV)
    assert "发起者" in jobs.cancel(first, "800:group:100", 902)
    assert "未找到" in jobs.cancel(first, "800:private:900", 900)
    assert "已取消" in jobs.cancel(first, "800:group:100", 900)
    assert jobs.get(second)["state"] == "queued"
    db.set_state("access", "groups", [])
    jobs.reconcile()
    assert jobs.get(second)["state"] == "cancelled"


def test_global_limit_counts_qq_across_groups(setup):
    settings, db, _ = setup
    jobs = BiliJobs(settings.model_copy(update={"bili_max_pending": 2}), db)
    for user in (901, 902):
        jobs.submit(request(kind="group", target=100, user=user), BV)
    with pytest.raises(BiliError, match="队列已满"):
        jobs.submit(request(kind="group", target=100, user=903), BV)


def test_restart_leases_same_video_serialization_network_retry_bound(setup):
    settings, db, _ = setup
    clock = [time.time()]
    jobs = BiliJobs(settings, db, clock=lambda: clock[0])
    identifier = jobs.submit(request(), BV)
    jobs.submit(request(kind="group", target=100, user=901), BV)
    active = jobs.claim("first")
    assert jobs.claim("second") is None
    clock[0] += 121
    jobs = BiliJobs(settings, Database(db.path), clock=lambda: clock[0])
    active = jobs.claim("restarted")
    assert active["id"] == identifier and active["attempts"] == 2
    jobs.fail(active, "network")
    clock[0] += 61
    active = jobs.claim("third")
    assert active["attempts"] == 3
    jobs.fail(active, "network")
    assert jobs.get(identifier)["state"] == "failed"
    assert row(db, f"bili:{identifier}:error")["status"] == "pending"
    assert jobs.claim("other")["id"] != identifier


def test_cancel_download_and_exhausted_lease_reconcile(setup):
    _, db, jobs = setup
    identifier = jobs.submit(request(), BV)
    active = jobs.claim("first")
    assert "取消请求" in jobs.cancel(identifier, active["scope"], 900)
    with pytest.raises(BiliError, match="取消"):
        jobs.heartbeat(identifier, "first")
    jobs.reconcile()
    assert jobs.get(identifier)["state"] == "cancelled"
    second = jobs.submit(request(), OTHER_BV)
    jobs.claim("second")
    with db.transaction() as conn:
        conn.execute("UPDATE bili_jobs SET attempts=3,lease_until=0 WHERE id=?", (second,))
    jobs.reconcile()
    assert jobs.get(second)["state"] == "failed"
    assert row(db, f"bili:{second}:error")["status"] == "pending"


async def test_cache_reused_with_separate_delivery_and_file_resend(setup):
    settings, db, jobs = setup
    identifier, worker = await prepared(setup)
    first = jobs.get(identifier)
    assert first["state"] == "ready" and row(db, first["delivery_key"])["message_format"] == "video"
    other = jobs.submit(request(kind="group", target=100, user=901), BV)
    await worker.execute(jobs.claim(worker.worker_id))
    assert worker.downloader.downloads == 1
    assert jobs.get(other)["delivery_key"] != first["delivery_key"]
    assert row(db, jobs.get(other)["delivery_key"])["target_id"] == 100
    assert "等待" in jobs.resend(identifier, first["scope"], 900)
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='uncertain' WHERE dedupe_key=?", (first["delivery_key"],))
    assert "发送待确认" in jobs.status(first["scope"], 900, identifier)
    assert "加入队列" in jobs.resend(identifier, first["scope"], 900, True)
    assert row(db, jobs.get(identifier)["delivery_key"])["message_format"] == "file"
    cached = jobs.cached(first["cache_key"])
    assert cached["sha256"] == hashlib.sha256(b"validated-test-video").hexdigest()
    assert len(safe_name("文" * 300, BV, 1).encode()) < 240


async def test_cache_corruption_redownloads_and_pending_reference_survives_pressure(setup):
    settings, db, jobs = setup
    identifier, worker = await prepared(setup)
    cached = jobs.cached(jobs.get(identifier)["cache_key"])
    path = jobs.file_path(cached)
    with db.transaction() as conn:
        conn.execute("UPDATE bili_cache SET expires_at=0")
    worker.settings = settings.model_copy(update={"bili_cache_max_bytes": 1})
    worker.cleanup()
    assert path.exists()
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='sent'")
        conn.execute("UPDATE bili_cache SET expires_at=?", (time.time() + 86400,))
    path.write_bytes(b"x" * cached["size"])
    second = jobs.submit(request(), BV)
    await worker.execute(jobs.claim(worker.worker_id))
    assert worker.downloader.downloads == 2 and jobs.get(second)["state"] == "ready"
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='sent'")
    worker.cleanup()
    assert not path.exists()


async def test_ticket_scope_expiry_revoke_and_http_range(setup):
    settings, db, jobs = setup
    identifier, worker = await prepared(setup, req=request(kind="group", target=100, user=901))
    notice = row(db, jobs.get(identifier)["delivery_key"])
    url, _, caption = jobs.media_ticket(notice)
    token = url.rsplit("/", 1)[1]
    assert BV in caption and "720p" in caption
    assert jobs.ticket_file(token) is not None
    with db.transaction() as conn:
        assert conn.execute("SELECT token_hash FROM bili_tickets").fetchone()[0] != token
    app = create_app(settings, db, worker=worker)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://bilibili") as client:
        response = await client.get("/media/" + token, headers={"Range": "bytes=0-8"})
        assert response.status_code == 206 and response.content == b"validated"
        assert (await client.head("/media/" + token)).status_code == 200
        assert (await client.get("/media/not-a-ticket")).status_code == 404
        db.set_state("access", "groups", [])
        assert (await client.get("/media/" + token)).status_code == 404
    db.set_state("access", "groups", [100])
    with db.transaction() as conn:
        conn.execute("UPDATE bili_tickets SET expires_at=0")
    assert jobs.ticket_file(token) is None


def test_format_selection_prefers_h264_aac_and_size_downgrade(setup):
    settings, _, _ = setup
    formats = [
        {"format_id": "audio", "vcodec": "none", "acodec": "mp4a.40.2", "filesize": 10},
        {"format_id": "audio2", "vcodec": "none", "acodec": "flac", "filesize": 10},
        {"format_id": "1080", "height": 1080, "vcodec": "avc1", "acodec": "none", "filesize": 20},
        {"format_id": "720", "height": 720, "vcodec": "avc1", "acodec": "none", "filesize": settings.bili_max_file_bytes},
        {"format_id": "480", "height": 480, "vcodec": "avc1", "acodec": "none", "filesize": 30},
        {"format_id": "hevc", "height": 720, "vcodec": "hev1", "acodec": "none", "filesize": 30},
    ]
    selected = choices({"formats": formats}, settings)
    assert [expression for expression, _ in selected] == ["480+audio", "hevc+audio"]


def test_legacy_muxed_format_with_unknown_codec_is_validated_after_download(setup):
    settings, _, _ = setup
    formats = [{"format_id": "16", "height": 360, "protocol": "http_dash_segments", "filesize": 1000}]
    assert choices({"formats": formats}, settings) == [("16", formats)]


async def test_download_falls_back_when_actual_size_exceeds_estimate(setup, monkeypatch, tmp_path):
    settings, _, jobs = setup
    downloader = Downloader(settings, jobs)
    formats = [{"format_id": str(height), "height": height, "vcodec": "avc1", "acodec": "mp4a",
                "url": "https://cdn.example/video"} for height in (720, 480)]
    calls = []

    async def public(*args):
        return True

    async def process(arguments, job, directory, **kwargs):
        expression = arguments[arguments.index("--format") + 1]
        calls.append(expression)
        if expression == "720":
            (directory / "partial").write_bytes(b"partial")
            raise BiliError("too_large")
        assert not (directory / "partial").exists()
        (directory / "video.mp4").write_bytes(b"valid")

    monkeypatch.setattr("services.bilibili_downloader.runner._resolve_public_host", public)
    monkeypatch.setattr(downloader, "_process", process)
    path = await downloader.download({"source": parse_source(BV)[0]}, tmp_path, {"formats": formats})
    assert path.read_bytes() == b"valid" and calls == ["720", "480"]


@pytest.mark.parametrize("redirect,valid", [
    (f"https://www.bilibili.com/video/{BV}/?p=2", True),
    ("http://127.0.0.1/secret", False), ("https://127.0.0.1/secret", False),
])
async def test_shortlink_resolves_only_official_video_host(setup, monkeypatch, redirect, valid):
    settings, _, jobs = setup
    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda req: httpx.Response(302, headers={"location": redirect}))

    async def public(*args):
        return True

    monkeypatch.setattr("services.bilibili_downloader.runner._resolve_public_host", public)
    monkeypatch.setattr("services.bilibili_downloader.runner.httpx.AsyncClient",
                        lambda **kwargs: real_client(transport=transport, **kwargs))
    if valid:
        assert (await Downloader(settings, jobs).resolve("https://b23.tv/ab12"))[1:] == (BV, 2)
    else:
        with pytest.raises(BiliError):
            await Downloader(settings, jobs).resolve("https://b23.tv/ab12")


@pytest.mark.parametrize("reason,code", [("login required", "login"), ("geo restricted", "region"),
                                         ("404 deleted", "unavailable"), ("connection timed out", "network")])
def test_distinct_failure_messages(reason, code):
    assert error_code(reason) == code


async def test_process_cancellation_terminates_group_and_cleans_output(setup, tmp_path):
    settings, _, _ = setup
    cancelled = [False]

    def heartbeat(*args):
        if cancelled[0]:
            raise BiliError("cancelled")

    downloader = Downloader(settings, SimpleNamespace(heartbeat=heartbeat))
    arguments = [sys.executable, "-c", "import os,time;open('pid','w').write(str(os.getpid()));time.sleep(30)"]
    task = asyncio.create_task(downloader._process(arguments, {"id": 1, "worker_id": "test"}, tmp_path, timeout=30))
    for _ in range(100):
        if (tmp_path / "pid").exists():
            break
        await asyncio.sleep(.01)
    pid = int((tmp_path / "pid").read_text())
    assert os.getpgid(pid) == pid
    cancelled[0] = True
    with pytest.raises(BiliError, match="取消"):
        await asyncio.wait_for(task, 4)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, signal.SIGCONT)


@pytest.mark.parametrize("legacy_format", [False, True])
async def test_transactional_outbox_migration_preserves_rows_ids_and_index(tmp_path, legacy_format):
    path = tmp_path / "legacy.db"
    schema = SCHEMA.replace(",'video','file'", "")
    if not legacy_format:
        schema = schema.replace(",\n message_format TEXT NOT NULL DEFAULT 'text' CHECK(message_format IN ('text','forward'))", "")
    with sqlite3.connect(path) as conn:
        conn.executescript(schema)
        for identifier, status in ((7, "sent"), (19, "uncertain")):
            conn.execute("INSERT INTO outbox(id,dedupe_key,target_kind,target_id,body,status,created_at,attempts,last_error) "
                         "VALUES(?,?,?,?,?,?,?,?,?)", (identifier, f"gmail:{identifier}", "private", 900, "body", status, 123, 2, "retained"))
        if legacy_format:
            conn.execute("UPDATE outbox SET message_format='forward',target_kind='group',target_id=100 WHERE id=19")
    await asyncio.gather(*(asyncio.to_thread(Database, path) for _ in range(5)))
    db = Database(path)
    assert row(db, "gmail:7")["id"] == 7 and row(db, "gmail:7")["status"] == "sent"
    retained = row(db, "gmail:19")
    assert retained["id"] == 19 and retained["status"] == "uncertain" and retained["attempts"] == 2
    assert retained["last_error"] == "retained"
    assert retained["message_format"] == ("forward" if legacy_format else "text")
    db.enqueue("bili:new", "private", 900, "{}", message_format="video")
    with db.transaction() as conn:
        assert conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND name='outbox_ready'").fetchone()


async def test_media_upload_does_not_block_text_or_start_second_upload(setup):
    settings, db, jobs = setup
    first, worker = await prepared(setup)
    second = jobs.submit(request(), OTHER_BV)
    await worker.execute(jobs.claim(worker.worker_id))
    started, release = asyncio.Event(), asyncio.Event()

    class Client:
        def __init__(self):
            self.uploads = 0
            self.texts = []

        async def ready(self):
            return True

        async def send_media(self, *args, **kwargs):
            self.uploads += 1
            started.set()
            await release.wait()
            return {"message_id": self.uploads}

        async def send(self, kind, target, text):
            self.texts.append(text)
            return {"message_id": len(self.texts)}

    client = Client()
    dispatcher = Dispatcher(settings.model_copy(update={"notification_interval": 0}), db, client)
    assert await dispatcher.tick() == "media_uploading"
    await asyncio.wait_for(started.wait(), .5)
    db.enqueue("gmail:unrelated", "private", 900, "邮件通知")
    await asyncio.wait_for(dispatcher.tick(), .5)
    assert client.uploads == 1 and client.texts == ["邮件通知"]
    assert row(db, jobs.get(first)["delivery_key"])["status"] == "sending"
    assert row(db, jobs.get(second)["delivery_key"])["status"] == "pending"
    release.set()
    await dispatcher.media_task
    assert row(db, jobs.get(first)["delivery_key"])["status"] == "sent"
    assert row(db, jobs.get(first)["delivery_key"] + ":caption")["message_format"] == "text"
    await dispatcher.close()


async def test_shutdown_upload_is_uncertain_and_requires_explicit_resend(setup):
    settings, db, jobs = setup
    identifier, _ = await prepared(setup)
    started = asyncio.Event()

    class Client:
        uploads = 0

        async def ready(self):
            return True

        async def send_media(self, *args, **kwargs):
            self.uploads += 1
            started.set()
            await asyncio.Event().wait()

    client = Client()
    dispatcher = Dispatcher(settings, db, client)
    await dispatcher.tick()
    await asyncio.wait_for(started.wait(), .5)
    await dispatcher.close()
    assert row(db, jobs.get(identifier)["delivery_key"])["status"] == "uncertain"
    restarted = Dispatcher(settings, Database(db.path), client)
    await restarted.tick()
    assert client.uploads == 1
    assert "待确认" in jobs.status("800:private:900", 900, identifier)


@pytest.mark.parametrize("kind,as_file,action", [
    ("private", False, "send_private_msg"), ("group", False, "send_group_msg"),
    ("private", True, "upload_private_file"), ("group", True, "upload_group_file"),
])
async def test_napcat_media_parameters_timeout_and_ack(setup, kind, as_file, action):
    settings, _, _ = setup
    observed = []

    def transport(req):
        observed.append(req)
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"message_id": 77, "file_id": "file-receipt"}})

    client = NapCatClient(settings, httpx.MockTransport(transport))
    await client.send_media(kind, 900, settings.bili_internal_url + "/media/" + "a" * 43, "测试.mp4", as_file=as_file)
    req = observed[0]
    payload = json.loads(req.content)
    assert req.url.path == "/" + action and req.extensions["timeout"]["read"] == 600
    assert payload["user_id" if kind == "private" else "group_id"] == 900
    assert (payload["file"] if as_file else payload["message"][0]["data"]["file"]).startswith(settings.bili_internal_url)
    with pytest.raises(ValueError):
        await client.send_media(kind, 900, "http://127.0.0.1/secret", "test.mp4")
    assert len(observed) == 1


@pytest.mark.parametrize("failure,exception", [
    ("timeout", SendUncertain), ("rejected", SendUncertain), ("connect", SendRejected),
    ("gateway", SendUncertain), ("http400", SendRejected),
])
async def test_media_unclear_result_is_never_assumed_rejected(setup, failure, exception):
    settings, _, _ = setup

    def transport(req):
        if failure == "timeout":
            raise httpx.ReadTimeout("synthetic")
        if failure == "connect":
            raise httpx.ConnectError("synthetic")
        if failure in {"gateway", "http400"}:
            return httpx.Response(502 if failure == "gateway" else 400)
        return httpx.Response(200, json={"status": "failed", "retcode": 100})

    client = NapCatClient(settings, httpx.MockTransport(transport))
    with pytest.raises(exception):
        await client.send_media("private", 900, settings.bili_internal_url + "/media/" + "a" * 43, "test.mp4")


async def test_media_has_total_wallclock_timeout(setup):
    settings, _, _ = setup

    async def slow(req):
        await asyncio.sleep(30)

    client = NapCatClient(settings.model_copy(update={"bili_media_timeout": .02}), httpx.MockTransport(slow))
    with pytest.raises(SendUncertain):
        await asyncio.wait_for(client.send_media("private", 900, settings.bili_internal_url + "/media/" + "a" * 43, "test.mp4"), .5)


async def test_media_success_without_delivery_receipt_is_uncertain(setup):
    settings, _, _ = setup
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"file_id": None}}))
    client = NapCatClient(settings, transport)
    with pytest.raises(SendUncertain):
        await client.send_media("private", 900, settings.bili_internal_url + "/media/" + "a" * 43, "test.mp4", as_file=True)


def test_migration_failure_rolls_back_original_table_and_data(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA.replace(",'video','file'", ""))
        conn.execute("INSERT INTO outbox(dedupe_key,target_kind,target_id,body,created_at) VALUES(?,?,?,?,?)",
                     ("gmail:original", "private", 900, "keep", 123))

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql.startswith("INSERT INTO outbox(") and "SELECT" in sql:
                raise sqlite3.OperationalError("simulated interruption during copying")
            return super().execute(sql, *args, **kwargs)

    original = sqlite3.connect
    with monkeypatch.context() as patch:
        patch.setattr("packages.core.db.sqlite3.connect", lambda *args, **kwargs: original(*args, factory=FailingConnection, **kwargs))
        with pytest.raises(sqlite3.OperationalError):
            Database(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT body FROM outbox").fetchone()[0] == "keep"
        assert conn.execute("SELECT name FROM sqlite_master WHERE name='outbox_before_media'").fetchone() is None
    assert row(Database(path), "gmail:original")["message_format"] == "text"


async def test_expired_job_does_not_remove_file_during_upload(setup):
    settings, db, jobs = setup
    identifier, worker = await prepared(setup)
    path = jobs.file_path(jobs.cached(jobs.get(identifier)["cache_key"]))
    with db.transaction() as conn:
        conn.execute("UPDATE bili_jobs SET deadline=0 WHERE id=?", (identifier,))
        conn.execute("UPDATE outbox SET status='sending'")
        conn.execute("UPDATE bili_cache SET expires_at=0")
    worker.cleanup()
    assert path.exists()
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='uncertain'")
    worker.cleanup()
    assert not path.exists()


async def test_timeout_cleans_temporary_files_and_reports_terminal_failure(setup):
    settings, db, jobs = setup

    class TimedOut(FakeDownloader):
        async def download(self, job, directory, metadata):
            (directory / "partial").write_bytes(b"partial")
            raise BiliError("timeout")

    identifier = jobs.submit(request(), BV)
    worker = Worker(settings, db, downloader=TimedOut())
    await worker.execute(jobs.claim(worker.worker_id))
    assert list((worker.jobs.root / "tmp").iterdir()) == []
    assert jobs.get(identifier)["state"] == "failed" and jobs.get(identifier)["error_code"] == "timeout"
    assert "时间上限" in row(db, f"bili:{identifier}:error")["body"]


async def test_metadata_refuses_a_different_part(setup, monkeypatch, tmp_path):
    settings, _, jobs = setup
    downloader = Downloader(settings, jobs)

    async def metadata(*args, **kwargs):
        return json.dumps({"id": BV + "_p1", "formats": []}).encode()

    monkeypatch.setattr(downloader, "_process", metadata)
    with pytest.raises(BiliError):
        await downloader.metadata({"bvid": BV, "part": 2, "source": parse_source(BV)[0]}, tmp_path)


@pytest.mark.parametrize("change,expected", [
    ("cancel", "cancelled"), ("disable", "cancelled"), ("remove_group", "cancelled"),
    ("blacklist", "cancelled"), ("outbox_expiry", "expired"), ("job_expiry", "expired"),
    ("replace_key", "cancelled"), ("bad_ack", "pending"),
])
async def test_neronet_rechecks_job_between_chunks(setup, monkeypatch, change, expected):
    from unittest.mock import AsyncMock
    from packages.core import napcat

    settings, db, jobs = setup
    identifier, _ = await prepared(setup, req=request(kind="group", target=100, user=901))
    key = jobs.get(identifier)["delivery_key"]
    raw = b"validated-test-video"
    stages = []
    monkeypatch.setattr(napcat, "_NERONET_JSON_BUDGET", 1)
    monkeypatch.setattr(napcat, "_NERONET_STREAM_CHUNK", 10)

    def handle(req):
        if req.url.path in {"/get_login_info", "/get_status"}:
            data = {"user_id": 800, "online": True}
        elif req.method == "GET":
            return httpx.Response(200, content=raw, headers={"Content-Type": "video/mp4"})
        else:
            assert req.url.path == "/upload_file_stream"
            p = json.loads(req.content)
            if p.get("reset"):
                stages.append("reset")
                data = {}
            else:
                assert p["chunk_index"] == 0
                stages.append("chunk")
                if change == "cancel":
                    assert "已取消" in jobs.cancel(identifier, "800:group:100", 901)
                elif change == "disable":
                    db.set_state("features", "bili", False)
                elif change == "remove_group":
                    db.set_state("access", "groups", [])
                elif change == "blacklist":
                    dispatcher.blacklist.add(901, 100)
                elif change != "bad_ack":
                    with db.transaction() as conn:
                        if change == "outbox_expiry":
                            conn.execute("UPDATE outbox SET expires_at=0 WHERE dedupe_key=?", (key,))
                        elif change == "job_expiry":
                            conn.execute("UPDATE bili_jobs SET deadline=0 WHERE id=?", (identifier,))
                        else:
                            conn.execute("UPDATE bili_jobs SET delivery_key='replacement' WHERE id=?", (identifier,))
                data = dict(type="stream", status="chunk_received", stream_id=p["stream_id"],
                            total_chunks=p["total_chunks"], received_chunks=0 if change == "bad_ack" else 1)
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": data})

    settings = settings.model_copy(update={"qq_protocol_backend": "neronet", "napcat_http_url": "http://qq.test"})
    bot = NapCatClient(settings, httpx.MockTransport(handle))
    monkeypatch.setattr(bot, "ready", AsyncMock(return_value=True))
    dispatcher = Dispatcher(settings, db, bot)
    assert await dispatcher.tick() == "media_uploading"
    await dispatcher.media_task
    assert stages == ["chunk", "reset"]
    assert row(db, key)["status"] == expected


@pytest.mark.parametrize("phase,attempts,expected", [
    ("bili_staging", 1, "pending"), ("bili_staging", 3, "failed"), (None, 1, "uncertain"),
])
async def test_neronet_recovers_only_unsubmitted_media(setup, phase, attempts, expected):
    settings, db, jobs = setup
    identifier, _ = await prepared(setup)
    key = jobs.get(identifier)["delivery_key"]
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='sending',attempts=?,last_error=? WHERE dedupe_key=?", (attempts, phase, key))
    Dispatcher(settings, db, object())
    assert row(db, key)["status"] == expected
    Dispatcher(settings, db, object())
    assert row(db, key)["status"] == expected and row(db, key)["attempts"] == attempts


@pytest.mark.parametrize("mib,delta,playable,force,mode", [
    (100, -1, True, False, "video"), (100, 0, True, False, "video"), (100, 1, True, False, "file"),
    (300, -1, True, False, "file"), (300, 0, True, False, "file"), (300, 1, True, False, None),
    (1, 0, False, False, "file"), (1, 0, True, True, "file"),
])
async def test_cached_result_delivery_boundaries(setup, mib, delta, playable, force, mode):
    _, db, jobs = setup
    identifier, _ = await prepared(setup)
    job = jobs.get(identifier)
    cached = jobs.cached(job["cache_key"])
    n = mib * 1024 * 1024 + delta
    with jobs.file_path(cached).open("r+b") as file:
        file.truncate(n)
    with db.transaction() as conn:
        conn.execute("UPDATE bili_cache SET size=?,playable=? WHERE cache_key=?", (n, int(playable), job["cache_key"]))
        conn.execute("UPDATE outbox SET status='sent' WHERE dedupe_key=?", (job["delivery_key"],))
    jobs.resend(identifier, job["scope"], job["user_id"], force_file=force)
    latest = jobs.get(identifier)
    if mode is None:
        assert latest["delivery_key"] == job["delivery_key"]
    else:
        assert latest["delivery_key"] != job["delivery_key"]
        assert row(db, latest["delivery_key"])["message_format"] == mode
