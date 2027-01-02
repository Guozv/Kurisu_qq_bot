"""Offline, end-to-end routing through sticker jobs and automatic URL summaries."""
from contextlib import closing
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.router import Request, Router
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.llm import LLMContentBlocked, LLMUnavailable
from packages.core.model_center import changes, pins
from packages.core.sticker_notes import DescriptionWorker
from packages.core.stickers import VISION_INTERVAL
from test_sticker_notes import add, description, image, request
from test_url_auto_summary import _ds_response, _page


@pytest.fixture
def routed(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
                        allowed_groups="101,102", chatgpt_chat_enabled=True, vision_model="",
                        linkreader_enabled=True, url_auto_summary_enabled=True)
    db = Database(settings.database_path)
    ds = SimpleNamespace(configured=False, complete=AsyncMock(side_effect=AssertionError("unexpected legacy call")))
    app = Router(settings, db, llm=ds)
    gpt = SimpleNamespace(configured=True, model="first", complete=AsyncMock())
    app.chat.gpt_llm = gpt
    db.set_state("admin_workspace", "800:models", {"items": {
        "connected": True, "selected": "first", "models": [
            {"id": name, "vision": True} for name in ("first", "second")
        ],
    }})
    service = app.stickers
    service.vision.llm = service.auto.llm = ds
    now = [2_000_000_000.0]
    service.clock = service.notes.clock = lambda: now[0]
    with app.models.activate():
        yield SimpleNamespace(app=app, db=db, ds=ds, gpt=gpt, service=service, notes=service.notes, now=now)
    ds.complete.assert_not_awaited()


def set_route(e, task="sticker.describe", model="first", scope="global", **kwargs):
    with closing(e.db.connect()) as c:
        rev = changes.Snapshot(c, e.app.settings).revision_token()
    return changes.update(e.app.settings, e.db, changes.APPLY, {
        "task": task, "revision": rev, "scopes": [scope],
        "policy": dict(provider="gpt", model=model, **kwargs) if model else None,
    }, rev)["data"]["revision"]


def stored(e, identifier):
    with closing(e.db.connect()) as c:
        return c.execute("SELECT d.* FROM sticker_descriptions d JOIN sticker_assets a USING(digest) "
                         "WHERE a.id=?", (identifier,)).fetchone()


def pin_count(e):
    with closing(e.db.connect()) as c:
        return c.execute("SELECT COUNT(*) FROM model_pins WHERE kind='sticker.describe'").fetchone()[0]


def answer():
    return json.dumps(description(image_kind="sticker"))


async def test_unconfigured_legacy_summary_and_selector_obey_group_scope(routed):
    e = routed
    for gid in (101, 102):
        e.app.url_auto_summary.update(gid, {"enabled": True})
    e.app.link_reader = SimpleNamespace(read=AsyncMock(return_value=_page(text="联系人 foo@example.org。" + _page().text)))
    set_route(e, "link.summary", scope="group:101")
    set_route(e, "sticker.choose", "second", scope="group:101")
    asset = add(e)
    e.gpt.complete.side_effect = [_ds_response(), json.dumps({"asset_id": asset})]
    req = Request(800, 201, "group", 101, "https://example.org/post", addressed=False, message_id=10)
    assert e.app._url_auto_eligible(req)
    assert "PyTorch" in await e.app.handle(req)
    assert "foo@example.org" not in str(e.gpt.complete.await_args)
    req.target_id = 102
    assert not e.app._url_auto_eligible(req)
    choose = e.service.auto.choose
    assert not await choose(request(group=102), "好啊。", "other", {})
    assert (await choose(request(), "成功啦。", "ours", {})).asset_id == asset
    assert [c.kwargs["model"] for c in e.gpt.complete.await_args_list] == ["first", "second"]


async def test_queued_jobs_pin_per_digest_on_retry_restart_and_manual_refresh(routed):
    e = routed
    assert not e.service.vision.configured
    first_rev = set_route(e)
    assert e.service.vision.configured
    old = add(e, ready=False)
    e.gpt.complete.side_effect = TimeoutError()
    await e.service.description_worker.tick()
    assert stored(e, old)["attempts"] == pin_count(e) == 1
    set_route(e, model="second")
    assert e.notes.enqueue([old], retry=True)["queued"] == 0
    fresh = add(e, color="blue", ready=False)
    assert pin_count(e) == 2
    e.now[0] += 61
    e.gpt.complete.side_effect = None
    e.gpt.complete.return_value = answer()
    worker = DescriptionWorker(e.notes, e.service.vision)
    await worker.tick()
    for item, expected in ((old, "first"), (fresh, "second")):
        row = stored(e, item)
        assert (row["provider"], row["model"], row["status"]) == ("gpt", expected, "ready")
    assert pin_count(e) == 0 and pins.current() is None
    with closing(e.db.connect()) as c:
        assert c.execute("SELECT count(*) FROM model_calls WHERE task='sticker.describe' AND revision=?",
                         (first_rev,)).fetchone()[0] == 2
    assert e.notes.enqueue([old], retry=True)["queued"] == 1
    await worker.tick()
    assert stored(e, old)["model"] == "second"
    assert e.gpt.complete.await_count == 4 and pin_count(e) == 0


async def test_job_uses_pinned_backup_after_route_removed_but_never_bypasses_switches(routed):
    e = routed
    set_route(e, fallback="backup", backup_provider="gpt", backup_model="second")
    asset = add(e, ready=False)
    set_route(e, model=None)
    assert not e.service.vision.configured
    worker = e.service.description_worker
    e.app.settings.vision_enabled = False
    await worker.tick()
    e.app.settings.vision_enabled = True
    for switch in ("multimodal", "sticker"):
        e.db.set_state("features", switch, False)
        await worker.tick()
        e.db.set_state("features", switch, True)
    assert stored(e, asset)["attempts"] == 0
    e.gpt.complete.assert_not_awaited()
    e.gpt.complete.side_effect = [LLMUnavailable("offline"), answer()]
    await worker.tick()
    assert [c.kwargs["model"] for c in e.gpt.complete.await_args_list] == ["first", "second"]
    assert stored(e, asset)["model"] == "second"
    assert pin_count(e) == 0


async def test_unconfigured_old_job_cannot_inherit_new_provider_or_starve_available_jobs(routed):
    e = routed
    old = [add(e, color=color, ready=False) for color in ("red", "blue")]
    set_route(e)
    new = add(e, ready=False)
    e.gpt.complete.return_value = answer()
    await e.service.description_worker.tick()
    assert all(stored(e, i)["attempts"] == 0 for i in old)
    assert stored(e, new)["model"] == "first"
    e.gpt.complete.assert_awaited_once()
    with e.db.transaction() as c:
        c.execute("DELETE FROM sticker_assets")
    e.now[0] += 301
    await e.service.description_worker.tick()
    assert pin_count(e) == 0


async def test_collection_binds_at_offer_and_uses_one_description_without_source_metadata(routed):
    e = routed
    set_route(e)
    e.service._download = AsyncMock(return_value=image("blue"))
    e.service.offer(request(), [{"type": "image", "data": {"file": "private_ref", "sub_type": 1}}])
    set_route(e, model="second")
    e.gpt.complete.return_value = answer()
    await e.service.tick()
    await e.service.description_worker.tick()
    e.gpt.complete.assert_awaited_once()
    call = e.gpt.complete.await_args
    assert call.kwargs["model"] == "first" and "private_ref" not in str(call)
    assert "image_kind" in call.args[0][0]["content"]
    row = stored(e, e.notes.list()["items"][0]["id"])
    assert (row["provider"], row["model"], pin_count(e)) == ("gpt", "first", 0)


async def test_revoke_during_blocked_call_never_commits_and_does_not_retry_until_reauthorized(routed):
    e = routed
    set_route(e)
    asset = add(e, scope="800:group:101", ready=False)

    async def revoke(*args, **kwargs):
        e.db.set_state("access", "groups", [102])
        raise LLMContentBlocked("blocked")

    e.gpt.complete.side_effect = revoke
    await e.service.description_worker.tick()
    await e.service.description_worker.tick()
    e.gpt.complete.assert_awaited_once()
    assert stored(e, asset)["status"] == "queued" and pin_count(e) == 1

async def test_vision_cache_distinguishes_models_and_respects_manual_removal(routed):
    e = routed
    set_route(e)
    e.service._download = AsyncMock(return_value=image("green"))
    e.gpt.complete.side_effect = [json.dumps(description(image_kind="photo")), answer()]

    async def collect():
        e.now[0] += VISION_INTERVAL
        e.service.offer(request(), [{"type": "image", "data": {"file": "sample", "sub_type": 1}}])
        await e.service.tick()

    await collect()
    await collect()
    e.gpt.complete.assert_awaited_once()
    set_route(e, model="second")
    await collect()
    asset = e.notes.list()["items"][0]["id"]
    assert stored(e, asset)["model"] == "second"
    owner = Request(800, 900, "private", 900, "管理")
    assert e.service.delete(owner, asset)
    set_route(e)
    await collect()
    assert e.notes.list()["total"] == 0 and e.gpt.complete.await_count == 2


async def test_existing_database_preserves_legacy_model_and_unpinned_queue(routed):
    e = routed
    asset = add(e)
    old = add(e, color="blue", ready=False)
    with e.db.transaction() as c:
        c.execute("ALTER TABLE sticker_descriptions DROP COLUMN provider")
        c.execute("DELETE FROM model_pins WHERE kind='sticker.describe'")
    set_route(e)
    from packages.core.sticker_notes import StickerNotes
    notes = StickerNotes(e.app.settings, e.db)
    await DescriptionWorker(notes, e.service.vision).tick()
    assert stored(e, asset)["provider"] == "" and stored(e, asset)["model"] == "test-vision"
    assert stored(e, old)["status"] == "queued"
    e.gpt.complete.assert_not_awaited()
