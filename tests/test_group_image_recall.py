"""OneBot recall is authoritative even if QQ, an active turn or cache has older data."""

from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_gpt_chat_backend import _completed_sse
from test_group_history import SCOPE, make, message
from test_group_image_rounds import quote
from test_group_images import GROUP, ask, context, get, images, photo, setup, url
from test_image_context_chat import read_history

from packages.core import group_image_recall as recall
from packages.core.chat import ChatService
from packages.core.db import Database
from packages.core.group_images import GroupImageTool
from packages.core.group_view import GroupView
from packages.core.media import MediaUnavailable


def notice(mid, gid=101, bot=800):
    return SimpleNamespace(
        notice_type="group_recall",
        self_id=bot,
        group_id=gid,
        message_id=mid,
        user_id=201,
        operator_id=202,
        text="not retained",
    )


def tool(chat, page, history=(), scope=GROUP):
    return GroupImageTool(chat, scope, 201, page, GroupView(800, 201), history, None)


async def test_stale_qq_page_respects_scoped_recall_and_ignores_wrong_bot(tmp_path):
    raw = [message(i, message=[{"type": "image", "data": {"file": str(i)}}]) for i in [1, 2, 3]]
    settings, db, _, client = make(tmp_path, [{"messages": raw}])
    for event in (notice(1, 100), notice(1, 100), notice(2, 200), notice(3, 100, 801), notice(3, 999)):
        recall.record(db, settings, event)
    page = await client.fetch(SCOPE, message_id=10)
    assert [r["message_id"] for r in page.recent_images] == ["2", "3"]
    assert [r["message_id"] for r in page.messages] == ["2", "3"]
    with closing(db.connect()) as conn:
        rows = conn.execute("SELECT * FROM state WHERE namespace='group_image_recall'").fetchall()
        assert len(rows) == 2 and all(r["value"] == "true" for r in rows)


@pytest.mark.parametrize("recalled", [False, True])
async def test_recalled_original_cannot_return_through_stale_receipt_or_after_restart(tmp_path, recalled):
    e = setup(tmp_path)
    draft = await e.router._chat_turn(ask("", 7, attachments=photo(7)["refs"]), text="", defer_commit=True)
    draft.assistant["message_ids"] = ["8"]
    await e.router.chat._save(draft)
    stale = read_history(e.db, GROUP)
    ids = stale[0]["image_ids"]
    recall.record(e.db, e.settings, notice(7, 101 if recalled else 102))
    fresh = Database(e.settings.database_path)
    chat = ChatService(e.settings, fresh, e.router.chat.llm, media=e.router.chat.media)
    assert bool(chat.image_history.load(GROUP, ids)) is not recalled
    assert bool(read_history(fresh, GROUP)[0].get("image_ids")) is not recalled
    for page in [context(), context(photo(7)), replace(context(), note="offline")]:
        t = tool(chat, page, stale)
        await t.select("看看", (), (), reply_id=8)
        assert bool(t.catalog) is not recalled
        result = await t.call({"image_ids": ["P1"]}, "view_images")
        assert result["ok"] is not recalled
        assert [img["image_url"]["url"] for img in t.images] == ([] if recalled else [url(7)])
    assert len(e.router.chat.media.calls) == 1


async def test_recall_of_one_cached_source_keeps_others_and_identical_shared_content(tmp_path):
    e = setup(
        tmp_path,
        photo(7),
        photo(8),
        replies=[get("P1", "P2"), _completed_sse("已看"), _completed_sse("相同")],
    )
    await e.router.handle(ask("看看", 90))
    await e.router.handle(ask("这是另一次上传", 91, attachments=photo(7)["refs"]))
    original = read_history(e.db, GROUP)
    ids = original[0]["image_ids"]
    assert len(ids) == 2 and ids[0] == original[2]["image_ids"][0]
    recall.record(e.db, e.settings, notice(7))
    saved = read_history(e.db, GROUP)
    assert saved[0]["image_ids"] == [ids[1]] and saved[2]["image_ids"] == [ids[0]]
    assert saved[0]["image_sources"][0]["message_id"] == "8"
    assert [img["image_url"]["url"] for img in e.router.chat.image_history.load(GROUP, ids)] == [
        url(7),
        url(8),
    ]


@pytest.mark.parametrize("timing", ["before", "during"])
async def test_direct_and_automatic_quote_cannot_reuse_a_withdrawn_original(tmp_path, timing):
    e = setup(tmp_path)
    quote(e, uid=202, refs=photo(7)["refs"])
    original = e.router.chat.media.prepare
    req = ask("这张", reply_message_id=7)

    async def delayed(scope, refs):
        prepared = await original(scope, refs)
        recall.record(e.db, e.settings, notice(7))
        return prepared

    e.router.chat.media.prepare = delayed
    if timing == "before":
        recall.record(e.db, e.settings, notice(7))
    await e.router.handle(req)
    assert not e.gpt_requests
    assert len(e.router.chat.media.calls) == int(timing == "during")
    assert await e.router._prepare_auto_reply_media(req, GROUP) == (None, "", ())
    assert len(e.router.chat.media.calls) == int(timing == "during")


@pytest.mark.parametrize(
    "mid,gid,allowed", [(7, 101, False), (8, 101, True), (7, 102, True), (999, 101, True)]
)
async def test_recall_while_downloading_blocks_only_the_selected_original(tmp_path, mid, gid, allowed):
    e = setup(tmp_path, photo(7), photo(8), replies=[get("P1"), _completed_sse("看过了")])
    original = e.router.chat.media.prepare

    async def delayed(scope, refs):
        prepared = await original(scope, refs)
        recall.record(e.db, e.settings, notice(mid, gid))
        return prepared

    e.router.chat.media.prepare = delayed
    await e.router.handle(ask("看上一张"))
    assert [images(r) for r in e.gpt_requests] == ([[], [url(7)]] if allowed else [[]])
    assert bool(read_history(e.db, GROUP)) is allowed


async def test_recall_between_tool_rounds_never_reassigns_numbers(tmp_path):
    e = setup(tmp_path)
    t = tool(e.router.chat, context(photo(7), photo(8)))
    await t.select("", (), ())
    recall.record(e.db, e.settings, notice(7))
    assert [r["image_id"] for r in (await t.call({}, "list_images"))["images"]] == ["P2"]
    assert not (await t.call({"image_ids": ["P1"]}))["ok"]
    t.begin_round()
    assert (await t.call({"image_ids": ["P2"]}))["ok"]
    assert [img["image_url"]["url"] for img in t.images] == [url(8)]
    recall.record(e.db, e.settings, notice(8))
    with pytest.raises(MediaUnavailable):
        t.supplement()


@pytest.mark.parametrize("enabled", [True, False])
async def test_current_quote_is_rechecked_even_when_history_disabled(tmp_path, enabled):
    e = setup(tmp_path)
    e.settings.group_context_enabled = enabled
    t = tool(e.router.chat, context())
    await t.select("", (), (), message_id=90, reply_id=7, current_images=({"type": "image_url"},))
    t.check()
    recall.record(e.db, e.settings, notice(7))
    with pytest.raises(MediaUnavailable):
        t.check()


async def test_recall_during_cache_save_cannot_restore_an_image(tmp_path, monkeypatch):
    e = setup(tmp_path, photo(7), replies=[get("P1"), _completed_sse("已看")])
    draft = await e.router._chat_turn(ask("看看"), text="看看", defer_commit=True)
    assert draft.images
    save = e.router.chat.image_history.save

    def delayed(scope, values):
        ids = save(scope, values)
        recall.record(e.db, e.settings, notice(7))
        return ids

    monkeypatch.setattr(e.router.chat.image_history, "save", delayed)
    await e.router.chat._save(draft)
    row = read_history(e.db, GROUP)[0]
    assert not row.get("image_sources") and not row.get("image_ids")
    with closing(e.db.connect()) as conn:
        assert not conn.execute("SELECT 1 FROM chat_images WHERE scope=?", (GROUP.key,)).fetchone()


@pytest.mark.parametrize("reuploaded", [False, True])
async def test_physical_cleanup_only_unlinks_detached_files_in_this_group(tmp_path, reuploaded):
    e = setup(tmp_path)
    await e.router.handle(ask("", 7, attachments=photo(7)["refs"]))
    cache = e.router.chat.image_history
    (key,) = read_history(e.db, GROUP)[0]["image_ids"]
    other = replace(GROUP, target_id=102)
    data = cache.load(GROUP, [key])
    cache.save(other, data)
    assert not recall.record(e.db, e.settings, notice(999))
    removed = recall.record(e.db, e.settings, notice(7))
    assert removed == {key}
    if reuploaded:
        cache.save(GROUP, data)
    cache.unlink_detached(GROUP, removed)
    assert (cache._directory(GROUP.key) / key).exists() is reuploaded
    assert (cache._directory(other.key) / key).exists() and cache.load(other, [key]) == data
