"""Exercise original-image delivery without a live Pixiv or QQ account."""

import pytest

from packages.core.pixiv import SOURCE_ORIGINAL_VARIANT, PixivError
from services.pixiv_downloader import tomato
import test_pixiv as pixiv_cases

setup = pixiv_cases.setup
public_dns = pixiv_cases.public_dns


def restricted_setup(base, count=1):
    # The committed worker uses a reviewer, while the deployed/local worker
    # has a different fixture name and retains its own rating checks.
    build = getattr(pixiv_cases, "obfuscated_setup", None) or pixiv_cases.reviewed_setup
    return build(base, count=count)


@pytest.mark.parametrize(("argument", "page"), [
    ("1001 -n", 0),
    ("1001 2 -n", 2),
    ("1001 2 --原图", 2),
    ("https://www.pixiv.net/artworks/1001 2 -n", 2),
    ("https://www.pixiv.net/artworks/1001 2 --original", 2),
])
def test_original_option_is_retained_with_pid_link_and_page(setup, argument, page):
    _, _, jobs = setup
    identifier = jobs.submit(pixiv_cases.request(), argument)
    job = jobs.get(identifier)
    assert (job["pid"], job["page"], job["original_requested"]) == ("1001", page, 1)


@pytest.mark.parametrize("user", [900, 901])
def test_original_option_is_rejected_in_unavailable_group(setup, user):
    _, db, jobs = setup
    with pytest.raises(PixivError) as error:
        jobs.submit(pixiv_cases.request(kind="group", target=999, user=user), "1001 -n")
    assert error.value.code == "cancelled"
    with db.transaction() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pixiv_jobs").fetchone()[0] == 0


async def test_ordinary_original_uses_existing_image_cache(setup):
    identifier, worker, _ = await pixiv_cases.prepared(setup, argument="1001 -n")
    image, = worker.jobs.files(identifier)
    assert worker.jobs.get(identifier)["state"] == "ready"
    assert image["variant"] == "ordinary"
    assert worker.jobs.file_path(image).read_bytes() == pixiv_cases.PNG


@pytest.mark.parametrize(("kind", "user", "target"), [("private", 900, 900), ("group", 901, 100)])
async def test_explicit_original_is_forwarded_in_its_own_scope_and_preserved_on_resend(setup, kind, user, target):
    active, worker, transport = restricted_setup(setup, count=2)
    _, db, jobs = active
    identifier = jobs.submit(pixiv_cases.request(kind=kind, user=user, target=target), "1001 -n")
    await worker.execute(jobs.claim(worker.worker_id))
    key = jobs.get(identifier)["delivery_key"]
    assert pixiv_cases.notice(db, key)["message_format"] == "image_forward"
    images = jobs.files(identifier)
    assert [image["page"] for image in images] == [1, 2]
    assert all(image["variant"] == SOURCE_ORIGINAL_VARIANT for image in images)
    assert all(jobs.file_path(image).read_bytes() == pixiv_cases.PNG for image in images)
    reviewer = getattr(worker, "reviewer", None)
    if reviewer is not None:
        assert reviewer.calls == 2

    dispatcher, qq = pixiv_cases.delivery(active, worker)
    try:
        await dispatcher.tick()
        await dispatcher.media_task
        assert pixiv_cases.notice(db, key)["status"] == "sent"
        action, payload = qq.sent[0]
        assert action == f"/send_{kind}_forward_msg"
        assert payload["user_id" if kind == "private" else "group_id"] == target
        assert len(payload["messages"]) == 2 and not qq.files
        contents = [node["data"]["content"] for node in payload["messages"]]
        assert all(message[0]["data"]["text"].endswith(f"P{page}") for page, message in enumerate(contents, 1))
        token = contents[0][1]["data"]["file"].rsplit("/", 1)[-1]
        assert transport.metadata_calls >= 2
        assert "未找到" in jobs.resend(identifier, "800:group:200", user)
        assert "加入队列" in jobs.resend(identifier, f"800:{kind}:{target}", user)
        assert jobs.get(identifier)["original_requested"] == 1
        assert jobs.ticket_file(token) is None
    finally:
        await dispatcher.close()

    # A default request for the same pages must not reuse untouched originals.
    group_id = jobs.submit(pixiv_cases.request(kind="group", target=100, user=901), "1001")
    await worker.execute(jobs.claim(worker.worker_id))
    resent = jobs.get(identifier)
    assert resent["state"] == "ready" and resent["delivery_key"] != key
    assert pixiv_cases.notice(db, resent["delivery_key"])["message_format"] == "image_forward"
    await worker.execute(jobs.claim(worker.worker_id))
    group_images = jobs.files(group_id)
    assert jobs.get(group_id)["state"] == "ready"
    assert len(group_images) == 2 and all(image["variant"] == tomato.VERSION for image in group_images)
    assert {image["cache_key"] for image in group_images}.isdisjoint(image["cache_key"] for image in images)
    if reviewer is not None:
        assert reviewer.calls >= 6


async def test_removing_group_permission_revokes_original_media_tickets(setup):
    active, worker, _ = restricted_setup(setup, count=2)
    _, db, jobs = active
    identifier = jobs.submit(pixiv_cases.request(kind="group", user=901, target=100), "1001 -n")
    await worker.execute(jobs.claim(worker.worker_id))
    key = jobs.get(identifier)["delivery_key"]
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='sending' WHERE dedupe_key=?", (key,))
    outbox_id = pixiv_cases.notice(db, key)["id"]
    prepared = await worker.prepare(outbox_id)
    token = prepared["images"][0]["url"].rsplit("/", 1)[-1]
    assert jobs.ticket_file(token) is not None
    db.set_state("access", "groups", [200])
    assert jobs.ticket_file(token) is None
    with pytest.raises(PixivError) as error:
        await worker.prepare(outbox_id)
    assert error.value.code == "cancelled"


@pytest.mark.parametrize(("rating", "code"), [(2, "restricted"), (None, "unknown_rating")])
async def test_original_does_not_override_rating_checks(setup, rating, code):
    active, worker, transport = restricted_setup(setup)
    _, _, jobs = active
    transport.body["xRestrict"] = rating
    identifier = jobs.submit(pixiv_cases.request(), "1001 -n")
    await worker.execute(jobs.claim(worker.worker_id))
    assert jobs.get(identifier)["error_code"] == code
    assert transport.images == 0 and not jobs.files(identifier)


async def test_original_delivery_revalidates_rating_before_sending(setup):
    active, worker, transport = restricted_setup(setup)
    _, db, jobs = active
    identifier = jobs.submit(pixiv_cases.request(), "1001 -n")
    await worker.execute(jobs.claim(worker.worker_id))
    key = jobs.get(identifier)["delivery_key"]
    with db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='sending' WHERE dedupe_key=?", (key,))
    transport.body["xRestrict"] = 2
    with pytest.raises(PixivError) as error:
        await worker.prepare(pixiv_cases.notice(db, key)["id"])
    assert error.value.code == "restricted"
    with db.transaction() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pixiv_tickets").fetchone()[0] == 0
