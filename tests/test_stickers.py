import io
from types import SimpleNamespace

import pytest
from PIL import Image

from apps.qqbot.plugins.sticker import handle
from apps.qqbot.router import Request, Router
from packages.core.chat import ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.media import MediaRef
from packages.core.message_images import ResolvedMessageImages
from packages.core.outbound_media import MediaReply
from packages.core.stickers import AUTO_COOLDOWN, AUTO_TTL, QUEUE_LIMIT, StickerError, StickerService


def make_image(color="red", *, animated=False):
    image = Image.new("RGB", (64, 64), color)
    buffer = io.BytesIO()
    if animated:
        second = Image.new("RGB", image.size, "blue")
        image.save(buffer, format="GIF", save_all=True, append_images=[second], duration=100)
    else:
        image.save(buffer, format="PNG")
    return buffer.getvalue()


class DummyMedia:
    def __init__(self):
        self.refs = []
        self.response = make_image()
        self.on_download = None

    async def _image_bytes(self, ref, *, limit, fallback_to_file=False):
        self.refs.append(ref)
        if self.on_download:
            self.on_download()
        return self.response, "image/gif" if self.response.startswith(b"GIF") else "image/png"


def request(text="哈哈，好耶！", *, group=101, user=900, bot=800, attachments=(), reply=None):
    return Request(bot, user, "group" if group else "private", group or user, text,
                   addressed=False, attachments=attachments, reply_message_id=reply)


def segment(kind, **data):
    return {"type": kind, "data": data}


@pytest.fixture
def library(tmp_path):
    config = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
                      allowed_groups="101,102", multimodal_enabled=True)
    db = Database(config.database_path)
    media = DummyMedia()
    now = [1000.0]
    class Vision:
        configured = True

        async def classify(self, image):
            return True, "开心"

    stickers = StickerService(config, db, media=media, vision=Vision(), clock=lambda: now[0])
    return stickers, media, now


async def test_collection_uses_images_only_and_limits_public_access(library):
    service, media, _ = library
    member = request(user=901)
    face = [segment("face", id=14)]
    image = [segment("image", file="shared", sub_type=1)]
    service.set_collection(request(), False)
    service.offer(member, image)
    assert not service.queue
    service.set_collection(request(), True)
    service.blacklist.add(901, group_id=102)
    for req in (request(user=800), request(user=901, group=102),
                request(user=901, bot=801), request(group=None)):
        service.offer(req, image)
    service.offer(member, face)
    service.offer(member, [segment("image", file="base64://untrusted", sub_type=1)])
    assert not service.queue
    service.offer(member, image)
    service.offer(member, image)
    assert len(service.queue) == 1
    await service.tick()
    assert len(media.refs) == 1
    for dest in (member, request(group=102), request(group=None)):
        assert service.labels(dest) == ("开心",)
        assert len(service.list(dest)) == 1
        assert service.send(dest, str(service.list(dest)[0]["id"])).image
    assert service.labels(request(group=103)) == ()
    service.offer(member, face)
    await service.tick()
    assert not service.list(member, legacy_faces=True)


async def test_custom_and_market_animated_stickers(library):
    service, media, _ = library
    service.set_collection(request(), True)
    media.response = make_image(animated=True)
    member = request(user=901)
    expression_id = "ab" * 16
    service.offer(member, [segment("image", sub_type="1", file="trusted-file-id", summary="【笑哭】")])
    await service.tick()
    reply = service.send(member, str(service.list(member)[0]["id"]))
    assert reply.sticker and reply.image is not None
    with Image.open(io.BytesIO(reply.image)) as image:
        assert image.format == "GIF" and image.n_frames == 2
    service.offer(member, [segment("image", emoji_id=expression_id, emoji_package_id=2,
                                   key="not-stored-or-forwarded")])
    await service.tick()
    assert media.refs[-1].url == f"https://gxh.vip.qq.com/club/item/parcel/item/ab/{expression_id}/raw200.gif"
    assert len(service.list(member)) == 1  # Same normalized bytes, regardless of CDN/file ID.


async def test_in_flight_collection_rechecks_epoch_blacklist_and_feature(library):
    service, media, _ = library
    admin, member = request(), request(user=901)
    service.set_collection(admin, True)
    image = [segment("image", file="sticker", sub_type=1)]

    def new_generation():
        service.set_collection(admin, False)
        service.set_collection(admin, True)

    for revoke in (new_generation, lambda: service.blacklist.add(901, 101),
                   lambda: service.db.set_state("features", "sticker", False)):
        service.offer(member, image)
        media.on_download = revoke
        await service.tick()
        service.blacklist.remove(901, 101)
        service.db.set_state("features", "sticker", True)
        assert not service.list(admin)
    assert len(media.refs) == 3


def test_collection_limits_memory_and_management_to_owner(library):
    service, _, _ = library
    with pytest.raises(StickerError, match="主人"):
        service.set_collection(request(user=901), True)
    with pytest.raises(StickerError, match="无权"):
        service.set_collection(request(group=103), True)
    assert "开启" in service.set_collection(request(group=None), True)
    service.set_collection(request(), True)
    for face_id in range(20, QUEUE_LIMIT + 40):
        service.offer(request(user=901), [segment("image", file=str(face_id), sub_type=1)])
    assert len(service.queue) == QUEUE_LIMIT
    assert service.queue[0].ref.file_id == "20"
    assert service.queue[-1].ref.file_id == str(QUEUE_LIMIT + 19)


async def test_manual_commands_works_without_model_vision_and_cannot_cross_scope(library):
    service, media, _ = library
    router = Router(service.settings, service.db)
    router.stickers = service
    router.db.set_state("features", "multimodal", False)
    ref = MediaRef("image", "image-file")
    added = await router.handle(request("/表情 添加 小助手 开心", attachments=(ref,)))
    assert added.startswith("已保存表情 #")
    identifier = str(service.list(request())[0]["id"])
    listing = await router.handle(request("/sticker 列表", user=901))
    assert "小助手" in listing and "开心" in listing
    assert "找不到" in await router.handle(request(f"/表情 发 {identifier}", user=901, group=102))
    assert "找不到" in await router.handle(request(f"/表情 发 {identifier}", group=None))
    assert await router.handle(request("/表情 发 小助手", user=901, group=None)) is None
    reply = await router.handle(request("/表情 发 小助手", user=901))
    assert isinstance(reply, MediaReply) and reply.sticker
    assert await router.handle(request(f"/表情 标记 {identifier} 害羞")) == "已更新标签。"
    assert service.labels(request(user=901)) == ("害羞",)
    assert "主人" in await router.handle(request(f"/表情 删除 {identifier}", user=901))
    service.blacklist.add(901, 101)
    assert await router.handle(request("/表情 发 小助手", user=901)) is None
    assert len(media.refs) == 1


async def test_manual_reference_is_resolved_only_in_same_scope(library):
    service, media, _ = library
    ref = MediaRef("image", "quoted-image")
    calls = []

    class Resolver:
        async def resolve(self, scope, user_id, *, reply_message_id):
            calls.append((scope, user_id, reply_message_id))
            return ResolvedMessageImages((ref,)) if scope.target_id == 101 else ResolvedMessageImages()

    def ctx(req):
        return SimpleNamespace(request=req, settings=service.settings,
                               router=SimpleNamespace(stickers=service, message_images=Resolver()))

    assert "已保存" in await handle(ctx(request(reply=42)), "表情", "添加 引用测试 害羞")
    assert "引用当前聊天" in await handle(ctx(request(group=102, reply=42)), "表情", "添加 无法越域")
    assert "主人" in await handle(ctx(request(user=901, reply=42)), "表情", "添加 禁止")
    assert calls == [(ConversationScope(800, "group", 101), 900, 42),
                     (ConversationScope(800, "group", 102), 900, 42)]
    assert media.refs == [ref]


async def test_manual_survives_expiry_and_cooldown_survives_restart(library):
    service, media, now = library
    group = request()
    service.set_collection(group, True)
    service.offer(group, [segment("image", file="learned", sub_type=1)])
    await service.tick()
    learned = service.list(group)[0]["id"]
    assert not service.list(group)[0]["manual"]
    media.response = make_image("blue")
    persistent = await service.add(group, "手动", "开心", MediaRef("image", "only-img"))
    await service.add(request(group=102), "另一个群", "开心", MediaRef("image", "another-img"))
    assert service.decorate(group, "不错", "无效") == "不错"
    assert service.decorate(group, "不错", "开心").image
    service = StickerService(service.settings, service.db, media=media, clock=lambda: now[0])
    assert service.decorate(group, "不错", "开心") == "不错"
    assert service.decorate(request(group=102), "第二群", "开心").image
    now[0] += AUTO_COOLDOWN + 1
    assert service.decorate(group, "不错", "开心").image
    assert learned in [row["id"] for row in service.list(group)]
    now[0] += AUTO_TTL
    await service.tick()
    assert [row["id"] for row in service.list(group)] == [persistent]


async def test_trim_prefers_auto_over_manual_without_evicting_manual(library, monkeypatch):
    service, media, _ = library
    monkeypatch.setattr("packages.core.stickers.MAX_PER_SCOPE", 2)
    group = request()
    ref = MediaRef("image", "img")
    first = await service.add(group, "手动一", "开心", ref)
    service.set_collection(group, True)
    # Older releases stored learned images in the same scope as manual ones.
    media.response = make_image("orange")
    legacy = await service.add(group, "旧图", "开心", ref)
    with service.db.transaction() as conn:
        conn.execute("UPDATE sticker_assets SET manual=0 WHERE id=?", (legacy,))
    media.response = make_image("blue")
    second = await service.add(group, "手动二", "开心", ref)
    assert [row["id"] for row in service.list(group)] == [second, first]
    media.response = make_image("yellow")
    with pytest.raises(StickerError, match="已满"):
        await service.add(group, "手动三", "开心", ref)
