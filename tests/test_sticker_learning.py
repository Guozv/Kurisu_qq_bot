"""Sticker learning and rotation with synthetic media and real router/DB paths."""
import asyncio
import base64
import hashlib
import io
import json
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image, ImageDraw

from apps.qqbot.router import Request, Router
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.llm import LLMClient
from packages.core.media import MediaRef, MediaService, MediaUnavailable
from packages.core.napcat import NapCatClient, SendRejected
from packages.core.outbound_media import MediaReply, extract_sticker_hint, outbound_messages
from packages.core.stickers import (
    AUTO_COOLDOWN, AUTO_TTL, REPEAT_WINDOW, VISION_INTERVAL, StickerError, StickerService, StickerVision,
)
from packages.core.webchat import WebChatClient
from test_sticker_notes import description


def picture(color, size=(140, 140), fmt="PNG"):
    first = Image.new("RGBA", size, color)
    ImageDraw.Draw(first).ellipse((8, 30, 45, 90), fill="green")
    data = io.BytesIO()
    if fmt == "GIF":
        second = first.copy()
        ImageDraw.Draw(second).rectangle((65, 40, 110, 110), fill="yellow")
        first.save(data, "GIF", save_all=True, append_images=[second], duration=[70, 110], loop=0)
    else:
        first.putpixel((0, 0), (0, 0, 0, 0))
        first.save(data, fmt)
    return data.getvalue()


def event(kind="group", target=300, user=222, text="哈哈，好耶！", bot=101, addressed=True):
    return Request(bot_id=bot, kind=kind, target_id=target, user_id=user, text=text, nickname="测试", addressed=addressed)


def owner(text="哈哈，好耶！"):
    return event("private", 202, 202, text)


def image_segment(file="happy", **data):
    return {"type": "image", "data": {"file": file, "url": f"https://gchat.qpic.cn/{file}?rkey=secret-token", **data}}


def face(identifier):
    return {"type": "face", "data": {"id": identifier}}


class Clock:
    at = 1_800_000_000

    def __call__(self):
        return self.at

    def add(self, seconds):
        self.at += seconds


class Media:
    def __init__(self):
        self.files = {"happy": picture("red"), "other": picture("purple", fmt="GIF"),
                      "duplicate": picture("red"), "screenshot": picture("blue"),
                      "long": picture("orange", size=(140, 1700)), "again": picture("blue")}
        self.calls = []

    async def _image_bytes(self, ref, *, limit, fallback_to_file=False):
        self.calls.append((ref, limit, fallback_to_file))
        return self.files[ref.file_id], "image/png"


class FakeVision:
    configured = True

    def __init__(self):
        self.answers = [(True, "开心"), (False, ""), (True, "开心")]
        self.calls = []

    async def classify(self, data):
        self.calls.append(hashlib.sha256(data).hexdigest())
        return self.answers.pop(0)


@pytest.fixture
def kit(tmp_path):
    settings = Settings(_env_file=None, bot_qq=101, owner_qq=202, allowed_groups="300",
                        data_dir=tmp_path, chatgpt_web_enabled=False, refine_enabled=False, private_chat_persona="kurisu",
                        llm_base_url="https://model.invalid/v1", llm_model="test-chat",
                        vision_model="test-vision")
    db, media, clock, vision = Database(settings.database_path), Media(), Clock(), FakeVision()
    router = Router(settings, db)
    router.stickers = StickerService(settings, db, media=media, clock=clock, vision=vision, blacklist=router.blacklist)
    return settings, db, media, clock, vision, router


def rows(db, table="sticker_assets"):
    with closing(db.connect()) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM " + table)]


async def test_cross_group_silent_learning_deduplicates_and_filters(kit):
    _, db, media, now, vision, router = kit
    service = router.stickers
    outside = event(target=400, text="#表情 列表")
    assert not router._permitted(outside)
    assert await router.handle(outside) is None
    with pytest.raises(StickerError):
        service.send(outside, "1")
    service.offer(outside, [image_segment(subType="1", summary="[动画表情]")])
    await service.tick()
    for req in (owner(), event()):
        assert service.labels(req) == ("开心",)
        result = service.decorate(req, "哼，看你这么开心。", "开心")
        assert isinstance(result, MediaReply) and result.image is not None
        assert result.text == "哼，看你这么开心。"
    assert service.labels(outside) == ()
    assert service.decorate(outside, "不会泄漏。", "开心") == "不会泄漏。"
    service.offer(event(target=401, user=333), [image_segment("duplicate", sub_type=1)])
    await service.tick()
    now.add(VISION_INTERVAL)
    # An ordinary but compact image gets a visual verdict, not automatic trust.
    service.offer(outside, [image_segment("screenshot", sub_type="0", summary="[图片]")])
    await service.tick()
    now.add(VISION_INTERVAL)
    service.offer(event(target=402), [image_segment("again", sub_type=1, summary="[开心]"),
                                     image_segment("long", sub_type=1)])
    await service.tick()
    await service.tick()
    assert len(vision.calls) == 2
    assert len(rows(db)) == 1
    assert len(rows(db, "sticker_vision_cache")) == 2
    assert len(media.calls) == 5
    for record in rows(db):
        assert record["scope"] == "101:global"
        assert "secret-token" not in str(record)
        assert "400" not in record["scope"]


async def test_collection_owner_switch_queue_epoch_self_and_blacklist(kit):
    _, db, media, _, _, router = kit
    service = router.stickers
    outside = event(target=400)
    router.blacklist.add(212, 400)
    router.blacklist.add(213)
    db.set_state("features", "blacklist", False)
    for req in (event(target=400, user=101), event(target=400, bot=102), event(target=400, user=212),
                event(target=401, user=213), owner()):
        service.offer(req, [face(14), image_segment(sub_type=1)])
    service.offer(outside, [{"type": "reply", "data": {"id": 42, "message": [face(14)]}},
                            {"type": "text", "data": {"text": "[CQ:face,id=14]"}}])
    await service.tick()
    assert rows(db) == [] and media.calls == []
    with pytest.raises(StickerError):
        service.set_collection(event(), False)
    with pytest.raises(StickerError):
        service.set_collection(event(target=400, user=202), False)
    service.offer(outside, [image_segment(sub_type=1)])
    assert "关闭" in await router.handle(owner("#表情 收集 off"))
    service.offer(outside, [image_segment(sub_type=1)])
    await service.tick()
    assert rows(db) == []
    assert "开启" in await router.handle(owner("#表情 收集 on"))
    await service.tick()
    assert rows(db) == []
    service.offer(outside, [image_segment(sub_type=1)])
    await service.tick()
    assert service.labels(owner()) == ("开心",)
    assert "共享" in await router.handle(owner("#表情 列表"))
    assert (await router.handle(owner("#表情 发 1"))).image
    assert "已删除" in await router.handle(owner("#表情 删除 1"))
    service.offer(outside, [image_segment(sub_type=1)])
    await service.tick()
    assert not rows(db)


async def test_rate_limited_pending_rotation_and_no_repeats(kit):
    _, db, _, now, vision, router = kit
    service = router.stickers
    vision.answers = [(True, "开心"), (True, "开心")]
    service.offer(event(target=400), [image_segment(sub_type=1), image_segment("other", sub_type="1")])
    await service.tick()
    await service.tick()
    await service.tick()
    assert len(vision.calls) == 1
    now.add(VISION_INTERVAL)
    await service.tick()
    assert len(vision.calls) == 2 and len(rows(db)) == 2
    assert isinstance(service.decorate(event(), "确实好笑。", "开心"), MediaReply)
    assert service.labels(event()) == ()
    assert service.decorate(event(), "确实好笑。", "开心") == "确实好笑。"
    first = max(rows(db), key=lambda r: r["picked_at"])
    now.add(AUTO_COOLDOWN)
    reply = service.decorate(event(), "很好笑嘛。", "开心")
    assert isinstance(reply, MediaReply) and reply.image != first["image"]
    now.add(AUTO_COOLDOWN)
    assert service.labels(event()) == ()
    assert service.decorate(event(), "很好笑嘛。", "开心") == "很好笑嘛。"
    assert isinstance(service.decorate(owner(), "很好笑嘛。", "开心"), MediaReply)
    now.add(REPEAT_WINDOW)
    reply = service.decorate(event(), "很好笑嘛。", "开心")
    assert reply.image != first["image"]  # private had picked the first/least-recent asset
    now.add(AUTO_TTL)
    await service.tick()
    assert rows(db) == [] and not rows(db, "sticker_recent")


async def test_disable_during_visual_classification_drops_inflight(kit):
    _, db, _, _, vision, router = kit
    entered, release = asyncio.Event(), asyncio.Event()

    async def classify(_):
        entered.set()
        await release.wait()
        return True, "开心"

    vision.classify = classify
    router.stickers.offer(event(target=400), [image_segment(sub_type=1)])
    task = asyncio.create_task(router.stickers.tick())
    await entered.wait()
    router.stickers.set_collection(owner(), False)
    router.stickers.set_collection(owner(), True)
    release.set()
    await task
    assert rows(db) == [] and rows(db, "sticker_vision_cache") == []


async def test_failure_is_cached_then_retried_and_good_verdict_survives_eviction(kit):
    _, db, _, now, vision, router = kit
    svc = router.stickers
    real = vision.classify
    attempts = 0

    async def flaky(data):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ValueError("invalid JSON")
        return await real(data)

    vision.classify = flaky
    message = [image_segment(summary="[动画表情]")]
    svc.offer(event(), message)
    await svc.tick()
    assert not rows(db)
    now.add(31)
    svc.offer(event(), message)
    await svc.tick()
    assert attempts == 1
    now.add(1200)
    svc.offer(event(), message)
    await svc.tick()
    assert attempts == 2 and len(rows(db)) == 1
    with db.transaction() as conn:
        conn.execute("DELETE FROM sticker_assets")
    svc.offer(event(), message)
    await svc.tick()
    assert attempts == 2 and len(rows(db)) == 1


async def test_backward_compatible_local_manual_priority(kit):
    _, db, media, now, _, router = kit
    with db.transaction() as conn:
        conn.execute("INSERT INTO sticker_assets(id,scope,digest,name,mood,face_id,image,size,manual,seen_at) "
                     "VALUES(123,'101:group:300','f:13','旧收藏','开心','13',NULL,0,1,?)", (now(),))
    manual = await router.stickers.add(owner(), "本地", "开心", MediaRef("image", "happy"))
    router.stickers.offer(event(target=400), [face(14), image_segment("other", sub_type=1)])
    await router.stickers.tick()
    assert (await router.handle(event(text="#表情 发 123"))).face_id == 13
    assert "找不到" in await router.handle(owner("#表情 发 123"))
    assert isinstance(await router.handle(owner(f"#表情 发 {manual}")), MediaReply)
    assert router.stickers.decorate(event(), "别闹啦。", "开心").image == rows(db)[2]["image"]
    assert router.stickers.decorate(owner(), "别闹啦。", "开心").image == rows(db)[1]["image"]
    assert await router.handle(owner(f"#表情 标记 {manual} 得意")) == "已更新标签。"
    assert media.calls[0][0].file_id == "happy"


async def test_visual_contract_and_no_source_metadata(kit):
    settings, _, _, _, _, _ = kit
    calls = []

    def upstream(request):
        payload = json.loads(request.content)
        calls.append(payload)
        return httpx.Response(200, json={"choices": [{"message": {"content": "    {\"usable\":true,\"mood\":\"得意\"}"}}]})

    vision = StickerVision(settings, LLMClient(settings, transport=httpx.MockTransport(upstream)))
    assert await vision.classify(picture("purple", fmt="GIF")) == (True, "得意")
    assert calls[0]["model"] == "test-vision"
    parts = calls[0]["messages"][-1]["content"]
    assert len(parts) == 2
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")
    with Image.open(io.BytesIO(base64.b64decode(parts[1]["image_url"]["url"].split(",")[1]))) as preview:
        assert preview.size == (384, 192)


async def test_neronet_download_fallback_and_size_guard(kit, monkeypatch):
    settings, _, _, _, _, _ = kit
    settings = settings.model_copy(update={"qq_protocol_backend": "neronet"})
    valid = picture("pink")
    seen = []

    def response(request):
        if request.url.host == "multimedia.nt.qq.com.cn":
            return httpx.Response(403)
        params = json.loads(request.content)
        seen.append(params)
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {
            "file": "base64://" + base64.b64encode(valid).decode(), "file_size": len(valid)}})

    transport = httpx.MockTransport(response)
    client = NapCatClient(settings, transport)
    service = MediaService(settings, napcat=client, transport=transport)

    async def fake_dns(url):
        assert "multimedia.nt.qq.com.cn" in url

    monkeypatch.setattr(service, "_validate_url", fake_dns)
    ref = MediaRef("image", "safe-id.jpg", "https://multimedia.nt.qq.com.cn/download?rkey=secret")
    assert await service._image_bytes(ref, limit=10000, fallback_to_file=True) == (valid, "image/png")
    assert seen == [{"file": "safe-id.jpg"}]
    with pytest.raises(SendRejected):
        await client.call("get_image", {"file": "safe-id.jpg"}, max_response_bytes=100)
    with pytest.raises(MediaUnavailable, match="标识"):
        await service._image_bytes(MediaRef("image", "some/local.png"), limit=10000)
    assert len(seen) == 2


async def test_chat_and_web_stickers_preserve_short_reply_and_block_serious_turns(kit, monkeypatch):
    settings, db, _, _, _, router = kit
    service = router.stickers
    service.vision.answers = [(True, "开心"), (True, "开心")]
    service.offer(event(target=400), [image_segment(sub_type=1), image_segment("other", sub_type=1)])
    await service.tick()
    await service.tick()
    service.clock.add(VISION_INTERVAL)
    await service.tick()

    calls = []

    with db.transaction() as conn:
        for row in conn.execute("SELECT digest FROM sticker_assets WHERE image IS NOT NULL").fetchall():
            service.notes.generated(conn,row["digest"],description(),model="synthetic")
    service.notes.set_policy(0,True,"active")
    serious=("哈哈，请解释 Docker 报错。", "哈哈，我朋友出事故了。", "如何修复蓝屏？", "谢谢，请写代码。")
    async def choose(messages,**kwargs):
        supplied=json.loads(messages[-1]["content"])
        identifier=None if supplied["message"] in serious else supplied["candidates"][0]["id"]
        return json.dumps({"asset_id":identifier,"reason":"not_suitable" if identifier is None else "matched"})
    service.auto.llm=SimpleNamespace(configured=True,complete=AsyncMock(side_effect=choose))
    wire=[]
    async def send(message,**kwargs):
        wire.append(message)
        return {"message_id":len(wire)}

    async def answer(messages, scope, generation, *, role_reminder):
        calls.append(messages)
        return "哼[[qq:偷笑]]，我知道啦。\n[[表情:开心]]"

    monkeypatch.setattr(router.chat, "_answer", answer)
    for prompt in serious[:3]:
        report=await router.handle(owner(prompt),send=send)
        assert report.text == "哼，我知道啦。" and report.optional_state=="none"
        assert all("[[表情包:前:标签]]" not in item["content"] for item in calls[-1])
    reply = await router.handle(owner(),send=send)
    assert reply.text == "哼，我知道啦。" and reply.optional_state=="sent"
    assert [message[0].type for message in wire[-2:]]==["text","image"]
    assert all(segment.type!="face" for message in wire for segment in message)
    assert any("牧濑红莉栖" in item["content"] for item in calls[-1] if item["role"]=="system")
    assert "随口聊一两句" in calls[-1][0]["content"]
    assert calls[-1][-1]["content"] == owner().text
    assert extract_sticker_hint("正文\n[[表情:开心]]\n[[表情:开心]]", ("开心",)) == ("正文", None)

    forwarded = []

    async def web_send(text, _request_id):
        forwarded.append(text)
        return {"status": "completed", "reply": "嗯哼[[qq:赞]]，干得漂亮。\n[[表情包:前:开心]]"}

    router.web = WebChatClient(settings, db)
    router.web.set_enabled(True)
    monkeypatch.setattr(router.web, "send", web_send)
    service.clock.add(AUTO_COOLDOWN)
    web_reply = await router.handle(owner(),send=send)
    assert web_reply.optional_state=="sent" and [message[0].type for message in wire[-2:]]==["text","image"]
    images=[message[0].data["file"] for message in wire if message[0].type=="image"]
    assert len(images)==2 and images[0]!=images[1]
    assert forwarded[0] == owner().text
    report=await router.handle(owner("谢谢，请写代码。"),send=send)
    assert report.text=="嗯哼，干得漂亮。" and report.optional_state=="none"
    assert forwarded[1] == "谢谢，请写代码。"


@pytest.mark.parametrize("fmt", ["PNG", "GIF", "WEBP"])
async def test_payload_static_gif_webp_and_text_first(kit, fmt):
    _, _, media, _, _, router = kit
    service = router.stickers
    media.files["synthetic"] = picture("red", fmt=fmt)
    service.offer(event(target=400), [image_segment("synthetic", sub_type=1)])
    await service.tick()
    reply = service.decorate(owner(), "独立先发正文。", "开心")
    parts = outbound_messages(reply)
    assert [(part[0].type, media) for part, media in parts] == [("text", False), ("image", True)]
    assert parts[0][0][0].data["text"] == "独立先发正文。"
    data = parts[1][0][0].data
    assert data["sub_type"] == 1 and data["file"].startswith("base64://")
    with Image.open(io.BytesIO(base64.b64decode(data["file"][9:]))) as out:
        assert out.format == ("GIF" if fmt == "GIF" else "PNG")
        assert out.n_frames == (2 if fmt == "GIF" else 1)


async def test_market_face_prefers_event_url_or_known_qq_cdn(kit):
    _, _, media, _, _, router = kit
    svc = router.stickers
    mid = "b" * 32
    svc.offer(event(target=400), [{"type": "mface", "data": {"emoji_id": mid, "emoji_package_id": 2,
               "key": "credential", "summary": "开心", "file": "happy", "url": "https://gxh.vip.qq.com/event.gif"}}])
    assert svc.queue[0].ref.url == "https://gxh.vip.qq.com/event.gif"
    assert "credential" not in repr(svc.queue[0])
    await svc.tick()
    assert media.calls[0][0].url == "https://gxh.vip.qq.com/event.gif"
    svc.offer(event(target=400), [{"type": "mface", "data": {"emoji_id": mid}}])
    assert svc.queue[0].ref.url == f"https://gxh.vip.qq.com/club/item/parcel/item/bb/{mid}/raw200.gif"
