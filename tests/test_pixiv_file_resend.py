import hashlib
import io
import json

import httpx
import pytest
from PIL import Image

from apps.qqbot.router import Request, Router
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import NapCatClient, SendUncertain
from packages.core.pixiv import SCHEMA, PixivJobs
from services.pixiv_downloader.server import Worker


class OrdinaryAPI:
    def __init__(self, pages=1):
        output = io.BytesIO()
        Image.new("RGB", (2, 2), "blue").save(output, format="PNG")
        self.data = output.getvalue()
        self.pages = pages
        self.downloads = 0
        self.restricted = False

    async def work(self, pid, page):
        metadata = {"pid": pid, "kind": "illust", "title": "普通测试插画", "author": "测试作者",
                    "requires_obfuscation": self.restricted, "page_count": self.pages}
        return metadata, [{"page": number, "source_hash": f"source-{number}"} for number in range(1, self.pages + 1)]

    async def download(self, entry, path, heartbeat):
        self.downloads += 1
        heartbeat()
        path.write_bytes(self.data)
        return len(self.data), hashlib.sha256(self.data).hexdigest()


@pytest.fixture
def setup(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900, allowed_groups="100")
    db = Database(settings.database_path)
    api = OrdinaryAPI()
    worker = Worker(settings, db, api=api)
    return settings, db, worker, api


async def uncertain_job(setup, *, group=False):
    _, db, worker, _ = setup
    request = Request(800, 900, "group" if group else "private", 100 if group else 900, "")
    identifier = worker.jobs.submit(request, "1001")
    await worker.execute(worker.jobs.claim(worker.worker_id))
    key = worker.jobs.get(identifier)["delivery_key"]
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='uncertain' WHERE dedupe_key=?", (key,))
    return identifier, key, f"800:{request.kind}:{request.target_id}"


@pytest.mark.parametrize("group", [False, True])
async def test_ordinary_original_file_resend_reuses_cache_and_keeps_old_uncertainty(setup, group):
    _, db, worker, api = setup
    identifier, original, scope = await uncertain_job(setup, group=group)
    response = worker.jobs.resend(identifier, scope, 900, as_file=True)
    assert "原图附件" in response and worker.jobs.get(identifier)["delivery_as_file"] == 1
    await worker.execute(worker.jobs.claim(worker.worker_id))
    job = worker.jobs.get(identifier)
    with db.transaction() as conn:
        row = conn.execute("SELECT * FROM outbox WHERE dedupe_key=?", (job["delivery_key"],)).fetchone()
        assert row["message_format"] == "file"
        conn.execute("UPDATE outbox SET status='sending' WHERE id=?", (row["id"],))
        assert conn.execute("SELECT status FROM outbox WHERE dedupe_key=?", (original,)).fetchone()[0] == "uncertain"
    prepared = await worker.prepare(row["id"])
    assert prepared["file"]["name"] == "Pixiv_1001_P1.png"
    token = prepared["file"]["url"].rsplit("/", 1)[-1]
    path, mime = worker.jobs.ticket_file(token)
    assert path.read_bytes() == api.data and mime == "image/png" and api.downloads == 1


async def test_file_delivery_mode_survives_restart(setup):
    settings, db, worker, _ = setup
    identifier, _, scope = await uncertain_job(setup)
    worker.jobs.resend(identifier, scope, 900, as_file=True)
    restarted = Worker(settings, Database(db.path), api=worker.api)
    await restarted.execute(restarted.jobs.claim(restarted.worker_id))
    job = restarted.jobs.get(identifier)
    with db.transaction() as conn:
        assert conn.execute("SELECT message_format FROM outbox WHERE dedupe_key=?", (job["delivery_key"],)).fetchone()[0] == "file"


async def test_multiple_pages_require_a_selected_page_for_file_resend(setup):
    _, _, worker, api = setup
    api.pages = 2
    identifier, _, scope = await uncertain_job(setup)
    assert "普通单页" in worker.jobs.resend(identifier, scope, 900, as_file=True)
    assert worker.jobs.get(identifier)["state"] == "ready"


async def test_updated_rating_is_rejected_before_a_file_resend_downloads_images(setup):
    _, _, worker, api = setup
    identifier, _, scope = await uncertain_job(setup)
    worker.jobs.resend(identifier, scope, 900, as_file=True)
    api.restricted = True
    await worker.execute(worker.jobs.claim(worker.worker_id))
    job = worker.jobs.get(identifier)
    assert job["state"] == "failed" and job["error_code"] == "updated" and api.downloads == 1


@pytest.mark.parametrize("field", ["requires_obfuscation", "requires_review"])
async def test_restricted_cached_metadata_cannot_enable_ordinary_file_resend(setup, field):
    _, db, worker, _ = setup
    identifier, _, scope = await uncertain_job(setup)
    with db.transaction() as conn:
        conn.execute("UPDATE pixiv_jobs SET metadata=? WHERE id=?", (json.dumps({field: True}), identifier))
    assert "普通单页" in worker.jobs.resend(identifier, scope, 900, as_file=True)
    assert worker.jobs.get(identifier)["state"] == "ready"


async def test_file_resend_command_keeps_scope_and_requester_permissions(setup):
    settings, db, worker, _ = setup
    identifier, _, scope = await uncertain_job(setup, group=True)
    router = Router(settings, db)
    router.pixiv = worker.jobs
    denied = await router.handle(Request(800, 901, "group", 100, f"/pixiv 重发 {identifier} 文件"))
    assert "发起者" in denied and worker.jobs.get(identifier)["state"] == "ready"
    wrong_scope = await router.handle(Request(800, 900, "private", 900, f"/pixiv 重发 {identifier} 文件"))
    assert "未找到" in wrong_scope
    answer = await router.handle(Request(800, 900, "group", 100, f"/pixiv 重发 {identifier} 文件", addressed=False))
    assert "原图附件" in answer and worker.jobs.get(identifier)["state"] == "queued"
    assert worker.jobs.get(identifier, scope)["delivery_as_file"] == 1


def test_existing_job_schema_migrates_without_rewriting_records(setup):
    settings, _, _, _ = setup
    path = settings.data_dir / "legacy.sqlite3"
    db = Database(path)
    db.execute_script(SCHEMA.replace(" delivery_as_file INTEGER NOT NULL DEFAULT 0,\n", ""))
    with db.transaction() as conn:
        conn.execute("INSERT INTO pixiv_jobs(id,request_key,scope,bot_id,user_id,target_kind,target_id,pid,created_at,updated_at,deadline) "
                     "VALUES(42,'legacy','800:private:900',800,900,'private',900,'1001',1,2,300)")
    jobs = PixivJobs(settings, db)
    job = jobs.get(42)
    assert job["delivery_as_file"] == 0 and job["created_at"] == 1 and job["updated_at"] == 2
    assert job["request_key"] == "legacy"
    PixivJobs(settings, db)


@pytest.mark.parametrize("kind,target,action", [("private", 900, "upload_private_file"), ("group", 100, "upload_group_file")])
async def test_pixiv_files_use_the_native_qq_upload_cache(setup, kind, target, action):
    settings, _, _, _ = setup

    def respond(request):
        assert request.url.path == "/" + action
        assert json.loads(request.content)["upload_file"] is True
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"file_id": "verified-file-id"}})

    client = NapCatClient(settings, httpx.MockTransport(respond))
    receipt = await client.send_media(kind, target, settings.pixiv_internal_url + "/media/" + "a" * 43,
                                      "Pixiv_1001_P1.png", as_file=True, provider="pixiv")
    assert receipt["file_id"] == "verified-file-id"


async def test_native_media_failure_has_a_fixed_reason_without_response_details(setup):
    settings, _, _, _ = setup

    def respond(request):
        return httpx.Response(200, json={"status": "failed", "retcode": 1200,
                                        "message": 'EventChecker Failed: {"result":-1,"errMsg":"rich media transfer failed"} private-response-marker'})

    client = NapCatClient(settings, httpx.MockTransport(respond))
    with pytest.raises(SendUncertain) as error:
        await client.send_media("group", 100, settings.pixiv_internal_url + "/media/" + "a" * 43,
                                "Pixiv_1001_P1.png", as_file=True, provider="pixiv")
    assert error.value.reason == "qq_media_transfer_failed"
    assert "private-response-marker" not in str(error.value)
