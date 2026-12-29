"""Offline OneBot relay intake and cache invariants."""
import asyncio
import hashlib
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from nonebot.adapters.onebot.v11 import GroupMessageEvent

from apps.qqbot.__main__ import _relay_only
from packages.core import relay_cache
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.relay_cache import RelayCache, TTL
from packages.core.relay_capture import RelayCapture
from packages.core.reply_blacklist import GroupReplyBlacklist

NOW = 1_700_000_000


def seg(kind, **data):
    return {"type": kind, "data": data}


def package(*segments):
    return [seg("forward", content=[seg("node", uin="323", content=list(segments))])]


def msg(mid=1, text="测试消息", *, uid=222, gid=100, at=NOW, body=None, **changes):
    return dict(message_type="group", post_type="message", self_id=800, message_id=mid, group_id=gid,
                user_id=uid, time=at, sender=dict(user_id=uid, nickname="小白"),
                message=body if body is not None else package(seg("text", text=text)), **changes)


def picture(fmt="GIF"):
    output = io.BytesIO()
    pic = Image.new("RGB", (12, 15), "red")
    if fmt == "GIF":
        pic.save(output, fmt, save_all=True, append_images=[Image.new("RGB", pic.size, "green")])
    else:
        pic.save(output, fmt)
    return output.getvalue(), f"image/{fmt.lower()}"


@pytest.fixture
def app(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=801)
    db = Database(settings.database_path)
    app = SimpleNamespace(settings=settings, blacklist=GroupReplyBlacklist(db, 800), groups=[200], now=NOW)
    cache = RelayCache(settings, clock=lambda: app.now)
    sources = {gid: dict(gid=str(gid), enabled=True, rev=2) for gid in [100, 200]}
    capture = RelayCapture(app, cache, sources.get)
    capture.media._image_bytes = AsyncMock(return_value=picture())
    capture.napcat.call = AsyncMock(side_effect=AssertionError("unexpected OneBot I/O"))
    app.relay = SimpleNamespace(capture=capture, configured=sources.__contains__, sources=sources, cache=cache)
    return app


def event(gid=100, **options):
    return GroupMessageEvent(**msg(gid=gid, **options), raw_message="raw", font=0, sub_type="normal")


async def test_handler_isolation_and_background_workers(app):
    capture = app.relay.capture
    assert _relay_only(app, event(body=[seg("image", file="picture")]))
    assert not _relay_only(app, event(200))
    assert not _relay_only(app, event(300))
    app.relay.sources[100]["enabled"] = False
    assert _relay_only(app, event(mid=2))
    app.relay.sources[100]["enabled"] = True
    assert capture.queue.qsize() == 2
    capture.media._image_bytes.assert_not_awaited()
    task = asyncio.create_task(capture.run())
    try:
        await asyncio.wait_for(capture.queue.join(), 5)
        assert app.relay.cache.stats()["count"] == 2
        assert app.relay.cache.list(100)[0][0]["kind"] == "image"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await capture.close()


@pytest.mark.parametrize("body", [
    "#status", " /reset", "＃猜题", "验证码 556611", "支\u200b付码", "Authorization: Bearer xyz",
    "token=privatething", "电话 138 1234 5678", "我的QQ是123456789", "wx@example.org",
    "https://127.0.0.1/private", "https://example.org/page?token=x", "https://example.org/#session=abc",
    "https://xhslink.com/code", "https://a.qpic.cn/path?rkey=thing", "file:///tmp/foo",
])
async def test_rejects_sensitive_or_command_before_downloading(app, body):
    cap = app.relay.capture
    row = msg(body=package(seg("at", qq="800"), seg("text", text=body), seg("image", file="picture")))
    assert await cap.capture(100, 2, row) == "skipped"
    cap.media._image_bytes.assert_not_awaited()
    assert not app.relay.cache.list()[1]


async def test_permissions_identity_and_blacklist(app):
    cap = app.relay.capture
    app.blacklist.add(303, 100)
    app.blacklist.add(304)
    app.blacklist.db.set_state("features", "blacklist", False)
    for row in [msg(uid=303), msg(uid=304), msg(uid=800), msg(gid=200), msg(at=NOW-TTL),
                msg(at=NOW+300), msg() | {"message_type": "private"}, msg() | {"self_id": 801},
                msg() | {"sender": {"user_id": 304}}, msg(body=[seg("image", type="flash")])]:
        assert await cap.capture(100, 2, row) == "skipped"
    assert await cap.capture(100, 1, msg()) == "skipped"
    assert await cap.capture(300, 2, msg(gid=300)) == "skipped"
    assert not cap.cache.stats()["count"]


async def test_original_media_metadata_query_hashes_and_isolation(app):
    cap = app.relay.capture
    cache = cap.cache
    body = package(seg("at", qq="65432"), seg("text", text="多图材料"), seg("image", file="a.gif"),
                   seg("image", url="https://a.qpic.cn/test?rkey=synthetic-url-token"))
    cap.media._image_bytes.side_effect = [picture(), picture("PNG")]*2
    assert await cap.capture(100, 2, msg(body=body)) == "saved"
    assert await cap.capture(200, 2, msg(gid=200, uid=901, body=body)) == "saved"
    (item,), total = cache.list(100, query="材料", kind="forward")
    assert total == 1 and item["uid"] == "222"
    assert item["nodes"][0]["text"] == "[提及群友]多图材料"
    assert item["fingerprint"] == cache.list(200)[0][0]["fingerprint"]
    assert item["sha256s"] == [hashlib.sha256(picture(f)[0]).hexdigest() for f in ("GIF", "PNG")]
    assert len(item["phashes"]) == 2 and all(len(h) == 16 for h in item["phashes"])
    assert not any(v in json.dumps(item) for v in ["65432", "synthetic-url-token", "qpic.cn"])
    for key, fmt in zip(item["nodes"][0]["images"], ("GIF", "PNG"), strict=True):
        assert cache.image(100, key) == picture(fmt)
        assert cache.image(200, key) is None
    assert cache.list(query="小白", limit=1, offset=1)[1] == 2
    assert cache.list(query="222")[1] == 1
    assert cache.list(since=NOW+1)[1] == 0
    assert cache.stats()["today_collected"] == 2
    assert not RelayCache(app.settings.model_copy(update={"bot_qq": 801})).get(item["id"])
    cache.exclude(item["id"], True)
    assert cache.get(item["id"])["excluded"]
    cache.clear(100)
    assert not cache.image(100, key) and not cache.get(item["id"]) and cache.list()[1] == 1
    assert b"synthetic-url-token" not in cache.path.read_bytes()


async def test_revocation_during_download_and_failed_attachments(app):
    cap = app.relay.capture
    body = package(seg("text", text="资料"), seg("image", file="pic"))

    async def revoke(*args, **kwargs):
        app.relay.sources[100]["rev"] = 3
        cap.cache.clear(100)
        return picture()

    cap.media._image_bytes.side_effect = revoke
    assert await cap.capture(100, 2, msg(body=body)) == "skipped"
    assert not cap.cache.list()[1]
    cap.media._image_bytes.side_effect = ValueError("download failed")
    assert await cap.capture(100, 3, msg(body=body)) == "skipped"
    assert not cap.cache.list()[1]


async def test_same_group_recall_and_removal_win_over_reimport(app):
    cap = app.relay.capture
    reply = msg(-5)
    await cap.capture(100, 2, reply)
    await cap.capture(200, 2, msg(-4, gid=200))
    (item,), _ = cap.cache.list(100)
    assert item["reply"] == ""
    await cap.capture(100, 2, msg(-4), historical=True)
    assert cap.cache.get(item["id"])["reply"] == ""
    await cap.recall(SimpleNamespace(self_id=800, group_id=100, message_id=-4, notice_type="group_recall"))
    assert cap.cache.get(item["id"])["reply"] == ""
    assert await cap.capture(100, 2, msg(-4), historical=True) == "duplicate"
    assert cap.cache.list(200)[1] == 1
    assert cap.cache.delete(item["id"])
    assert await cap.capture(100, 2, reply, historical=True) == "duplicate"
    await cap.recall(SimpleNamespace(self_id=800, group_id=100, message_id=123, notice_type="group_recall"))
    assert await cap.capture(100, 2, msg(123)) == "duplicate"


async def test_expiry_and_global_byte_cap(app, monkeypatch):
    cap = app.relay.capture
    cache = cap.cache
    body = [seg("image", file="picture")]
    await cap.capture(100, 2, msg(body=body, at=NOW-1))
    first = cache.list()[0][0]
    key = first["nodes"][0]["images"][0]
    monkeypatch.setattr(relay_cache, "MAX_BYTES", cache.stats()["bytes"] + 40)
    await cap.capture(200, 2, msg(gid=200, body=body))
    assert cache.stats()["count"] == 1 and not cache.get(first["id"]) and not cache.image(100, key)
    last = cache.list()[0][0]
    app.now += TTL
    assert not cache.get(last["id"]) and not cache.image(200, last["nodes"][0]["images"][0])
    assert not cache.list()[1] and not cache.stats()["bytes"]
    cache.prune()
    app.now -= TTL
    assert not cache.list()[1]


async def test_nested_forward_card_only_public_target_and_no_foreign_speaker(app):
    cap = app.relay.capture
    card = seg("json", data=json.dumps({"config": {"secret": "hidden"}, "meta": {"news": {
        "jumpUrl": "https://example.org/article/12345678", "title": "ignored"}}}))
    inner = seg("node", uin="333", name="匿名", content=[card])
    nodes = [{"sender": {"user_id": 333, "nickname": "敏感昵称"}, "message": [
        seg("text", text="看看"), seg("forward", content=[inner]), seg("text", text="能打开")]}]
    cap.napcat.call = AsyncMock(return_value={"messages": nodes})
    assert await cap.capture(100, 2, msg(body=[seg("forward", id="abc")])) == "saved"
    item = cap.cache.list()[0][0]
    assert item["kind"] == "forward" and not item["incomplete"]
    assert [n["text"] for n in item["nodes"]] == ["看看", "https://example.org/article/12345678", "能打开"]
    assert len({n["speaker"] for n in item["nodes"]}) == 1
    assert "敏感昵称" not in str(item) and "ignored" not in str(item)
    assert await cap.capture(100, 2, msg(2, body=[card])) == "skipped"
    assert cap.cache.list(kind="card")[1] == 0
    assert await cap.capture(100, 2, msg(3, body=[seg("share", url="https://example.org/?token=x")])) == "skipped"
    inner["data"]["content"].append(seg("forward", id="too-deep"))
    assert await cap.capture(100, 2, msg(4, body=[seg("forward", id="abc")])) == "skipped"
    assert cap.napcat.call.await_count == 2


@pytest.mark.parametrize("backend,anchor", [("neronet", "message_id"), ("napcat", "message_seq")])
async def test_paginated_backfill_overlap_gap_dedupe_and_scope(app, backend, anchor):
    cap = app.relay.capture
    app.settings.qq_protocol_backend = backend
    recent = [msg(i, at=NOW-100+i) for i in range(50, 101)]
    older = [msg(i, at=NOW-100+i) for i in range(1, 51)]
    await cap.capture(100, 2, recent[-1])
    cap.napcat.call = AsyncMock(side_effect=[{"messages": [msg(600, gid=200), *recent]},
                                             {"messages": list(reversed(older))}, {"messages": []}])
    report = await cap.backfill(100, 200)
    assert "新增 99" in report and "缺口 100" in report
    assert cap.napcat.call.await_count == 3
    assert str(cap.napcat.call.await_args_list[1].args[1][anchor]) == "50"
    items, total = cap.cache.list(limit=200)
    assert total == 100 and sum(i["historical"] for i in items) == 99
    assert all(i["gid"] == "100" for i in items)
    cap.napcat.call = AsyncMock(return_value={"messages": recent})
    assert "新增 0" in await cap.backfill(100, 100)
    assert cap.napcat.call.await_count == 2
    app.relay.sources[100]["enabled"] = False
    assert "未启用" in await cap.backfill(100, 100)
    assert cap.napcat.call.await_count == 2
    with pytest.raises(ValueError):
        await cap.backfill(100, 501)


def test_cache_private_permissions_and_container_owner_alignment(app, monkeypatch):
    import os
    import stat
    from pathlib import Path
    from unittest.mock import Mock

    path = app.relay.cache.path
    host = app.settings.data_dir
    before = host.stat()
    target = SimpleNamespace(st_uid=before.st_uid + 1000, st_gid=before.st_gid + 1000)
    original = Path.stat
    changes = Mock()

    def stats(obj, **kwargs):
        return target if obj == host else original(obj, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", stats)
        patch.setattr(relay_cache, "os", SimpleNamespace(
            geteuid=lambda: 0, chown=changes, open=os.open, close=os.close,
            O_CREAT=os.O_CREAT, O_WRONLY=os.O_WRONLY, O_EXCL=os.O_EXCL))
        app.relay.cache.prune()
    assert [call.args for call in changes.call_args_list] == [
        (path.parent, target.st_uid, target.st_gid), (path, target.st_uid, target.st_gid)]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert host.stat().st_mode == before.st_mode
    assert list(path.parent.iterdir()) == [path]


def test_cache_does_not_follow_redirected_media_database(app):
    path = app.relay.cache.path
    path.parent.mkdir()
    path.symlink_to(app.settings.database_path)
    with pytest.raises(OSError):
        app.relay.cache.prune()


async def test_rejects_sensitive_split_segments_cards_and_forwarded_authors(app):
    cap = app.relay.capture
    app.blacklist.add(22222, 100)
    for body in [
        package(seg("text", text="验"), seg("image", file="test"), seg("text", text="证码")),
        package(seg("share", url="https://example.org/news#token=something")),
        package(seg("share", url="https://example.org/pay")),
        package(seg("share", url="https://example.org/news?rkey=thing")),
        [seg("node", uin="22222", content=[seg("text", text="不能转发")])],
        [seg("node", uin="800", content=[seg("text", text="机器人")])],
        package(seg("text", text="123456")),
    ]:
        assert await cap.capture(100, 2, msg(body=body)) == "skipped"
    assert not cap.cache.stats()["count"]
    cap.media._image_bytes.assert_not_awaited()


async def test_recall_while_source_is_paused_prevents_later_reimport(app):
    cap = app.relay.capture
    app.relay.sources[100]["enabled"] = False
    notice = SimpleNamespace(self_id=800, group_id=100, message_id=123, notice_type="group_recall")
    await cap.recall(notice, registered=True)
    app.relay.sources[100].update(enabled=True, rev=3)
    assert await cap.capture(100, 3, msg(123), historical=True) == "duplicate"


async def test_slow_picture_preserves_same_second_package_order(app):
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(*args, **kwargs):
        started.set()
        await release.wait()
        return picture()

    cap = app.relay.capture
    cap.media._image_bytes.side_effect = slow
    parent = asyncio.create_task(cap.capture(100, 2, msg(1, body=[seg("image", file="pic")])))
    await asyncio.wait_for(started.wait(), 5)
    app.now += 0.1
    await cap.capture(100, 2, msg(2))
    release.set()
    assert await parent == "saved"
    (latest, first), _ = cap.cache.list()
    assert latest["mid"] == "2" and latest["reply"] == "" and first["mid"] == "1"


async def test_no_dialogue_market_mentions_or_mixed_candidates_live_or_historical(app):
    cap = app.relay.capture
    image = seg("image", file="mixed.png")
    package_ref = seg("forward", id="opaque")
    rows = [
        [seg("text", text="大家好")], [seg("text", text="https://example.org/news")],
        [seg("share", url="https://example.org/news")], [seg("json", data='{"app":"another"}')],
        [seg("text", text="#help"), image], [image, seg("text", text="看这个")],
        [seg("at", qq="800"), image], [seg("reply", id="5"), seg("text",text="看这个"), image],
        [seg("reply", id="bad"), image], [seg("reply", id="4"), seg("reply", id="5"), image],
        [seg("face", id=1)]*5, [seg("mface", emoji_id="a"*32)], [image, seg("face", id=3)],
        [seg("image", file="market.gif", emoji_id="a"*32)],
        [seg("image", file="market.gif", summary="[商城表情]")],
        [seg("text", text="转存"), package_ref], [seg("reply", id="5"), package_ref],
        [package_ref, image], [package_ref, package_ref], [seg("node", id="123")],
        [seg("json", data={"app":"com.tencent.multimsg", "meta":{"detail":{"resid":"https://bad"}}})],
        [seg("json", data={"app":"other", "meta":{"detail":{"resid":"opaque"}}})],
    ]
    for i, body in enumerate(rows, 1):
        assert _relay_only(app, event(mid=i, body=body))
        assert await cap.capture(100, 2, msg(i, body=body)) == "skipped"
    assert cap.queue.empty()
    cap.napcat.call = AsyncMock(side_effect=[{"messages": [msg(i, body=b) for i, b in enumerate(rows, 1)]},
                                            {"messages": []}])
    assert "新增 0" in await cap.backfill(100, 50)
    assert all(call.args[0] == "get_group_msg_history" for call in cap.napcat.call.await_args_list)
    cap.media._image_bytes.assert_not_awaited()
    assert not cap.cache.list()[1]


async def test_standalone_custom_meme_gif_and_multiple_pictures_are_images(app):
    cap = app.relay.capture
    cap.media._image_bytes.side_effect = [picture(), picture("PNG")]
    body = [seg("image", file="meme.gif", sub_type=1, summary="[动画表情]"), seg("image", file="pic.png")]
    assert await cap.capture(100, 2, msg(body=body)) == "saved"
    (item,), _ = cap.cache.list()
    assert item["kind"] == "image" and not item["nodes"][0]["text"]
    assert [cap.cache.image(100, key) for key in item["nodes"][0]["images"]] == [picture(), picture("PNG")]


async def test_native_multimsg_resource_and_inline_nodes_only(app):
    cap = app.relay.capture
    data = {"app":"com.tencent.multimsg", "meta":{"detail":{"resid":"opaque-AZ123", "news":["不可信预览"]}}}
    nodes = [seg("node", uin="34567", content=[seg("text", text="打包原文")])]
    cap.napcat.call = AsyncMock(return_value={"messages": nodes})
    assert await cap.capture(100, 2, msg(1, body=[seg("json", data=json.dumps(data))])) == "saved"
    assert await cap.capture(100, 2, msg(2, body=nodes), historical=True) == "saved"
    assert cap.napcat.call.await_count == 1
    assert cap.napcat.call.await_args.args == ("get_forward_msg", {"message_id":"opaque-AZ123"})
    items, total = cap.cache.list()
    assert total == 2 and all(i["kind"] == "forward" for i in items)
    assert all(i["nodes"][0]["text"] == "打包原文" for i in items)
    assert "不可信预览" not in str(items) and "opaque-AZ123" not in str(items)


async def test_image_reply_keeps_only_the_picture_until_selected(app):
    cap = app.relay.capture
    body = [seg("reply", id="123", text="不得持久化的引用"), seg("image",file="x.png")]
    assert _relay_only(app, event(mid=90, body=body))
    gid, rev, queued = cap.queue.get_nowait()
    assert "不得持久化" not in str(queued)
    assert await cap.capture(gid,rev,queued) == "saved"
    assert await cap.capture(100,2,msg(91,body=body),historical=True) == "saved"
    rows, count = cap.cache.list()
    assert count == 2
    assert all(r["context_required"] and r["reply"] == "" and r["kind"]=="image" for r in rows)
    assert "不得持久化" not in str(rows)
    cap.napcat.call.assert_not_awaited()
