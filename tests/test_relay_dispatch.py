"""Relay integration up to a simulated NeroNet HTTP boundary, with real cache, ACL and outbox."""
import base64
import io
import json
import time
import uuid
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import NapCatClient
from packages.core.notifications import Dispatcher
from packages.core.profile_memory import ProfileError
from packages.core.relay import RelayStore
from packages.core.relay_capture import RelayCapture
from packages.core.relay_delivery import material


def segment(kind, **data):
    return {"type": kind, "data": data}


def package(*segments):
    return [segment("forward", content=[segment("node", uin="56789", content=list(segments))])]


class QQ:
    def __init__(self, tmp_path):
        self.settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=801,
                                 qq_protocol_backend="neronet", onebot_access_token="fake-qq-token",
                                 allowed_groups="200,300,400,500")
        self.db = Database(self.settings.database_path)
        self.db.set_state("admin_workspace", "800:groups", {
            "items": [dict(id=str(i), name="测试群") for i in [100, 200, 300, 400, 600]], "at": time.time(),
        })
        self.store = RelayStore(self.settings, self.db)
        for gid in ("100", "200"):
            self.action("source", gid=gid, enabled=True, models=False, images=False, confirmed=True, rev=0)
        cfg = self.db.get_state("relay", self.store.key)
        cfg["blind"]["model"] = "gpt"
        self.db.set_state("relay", self.store.key, cfg)

        self.calls = []
        self.ack = {"message_id": 654}
        stream = io.BytesIO()
        Image.new("RGB", (10, 12), "blue").save(stream, "GIF")
        self.image = "base64://" + base64.b64encode(stream.getvalue()).decode()
        self.client = NapCatClient(self.settings, transport=httpx.MockTransport(self.http))
        self.dispatch = Dispatcher(self.settings, self.db, self.client)
        app = SimpleNamespace(settings=self.settings, blacklist=self.dispatch.blacklist)
        self.capture = RelayCapture(app, self.store.cache, self.store.source)
        self.capture.napcat = self.capture.media.napcat = self.client

    def http(self, request):
        action, params = request.url.path.lstrip("/"), json.loads(request.content)
        assert request.headers["Authorization"] == "Bearer fake-qq-token"
        if action == "get_login_info":
            data = {"user_id": 800}
        elif action == "get_status":
            data = {"online": True}
        elif action == "get_image":
            assert params == {"file": "picture.gif"}
            data = {"file": self.image}
        elif action in {"send_group_msg", "send_group_forward_msg"}:
            self.calls.append((action, params))
            if self.ack == "timeout":
                raise httpx.ReadTimeout("missing receipt", request=request)
            data = self.ack
        else:
            pytest.fail("unexpected action " + action)
        return httpx.Response(200, json={"retcode": 0, "status": "ok", "data": data})

    def action(self, name, **options):
        return self.store.action(name, dict(operation_id=uuid.uuid4().hex, **options))

    async def collect(self, mid, *, gid=100, body=None, historical=False):
        row = dict(message_type="group", self_id=800, group_id=gid, user_id=98765, message_id=mid,
                   sender=dict(user_id=98765, nickname="小明"), time=time.time(),
                   message=body or package(segment("text", text=f"测试内容第 {mid} 条")))
        result = await self.capture.capture(gid, self.store.source(gid)["rev"], row, historical=historical)
        assert result == "saved"
        return self.store.items(gid=str(gid))["items"][0]["id"]

    def queue(self, item, target="300"):
        preview = self.action("preview", ids=[item], targets=[target])
        self.action("send", token=preview["token"], confirmed=True)
        return preview

    async def tick(self):
        self.dispatch.next_send = 0
        await self.dispatch.tick()
        if self.dispatch.media_task:
            await self.dispatch.media_task

    def outbox(self):
        with closing(self.db.connect()) as c:
            return [dict(row) for row in c.execute(
                "SELECT o.*,d.receipt,d.attempted FROM outbox o JOIN relay_deliveries d "
                "ON o.dedupe_key='relay:'||d.id ORDER BY o.id")]


@pytest.fixture
async def qq(tmp_path):
    harness = QQ(tmp_path)
    try:
        yield harness
    finally:
        await harness.dispatch.close()


async def test_image_preview_confirmation_and_original_neronet_bytes(qq):
    item = await qq.collect(1, body=[segment("image", file="picture.gif")])
    preview = qq.action("preview", ids=[item], targets=["300"])
    assert not qq.outbox() and not qq.calls
    assert preview["items"][0]["nodes"][0]["speaker"] == "群友 A"
    assert "小明" not in str(preview) and "98765" not in str(preview)
    with pytest.raises(ProfileError):
        qq.action("send", token=preview["token"], confirmed=False)
    confirm = dict(operation_id=uuid.uuid4().hex, token=preview["token"], confirmed=True)
    assert qq.store.action("send", confirm) == qq.store.action("send", confirm)
    with pytest.raises(ProfileError):
        qq.action("send", token=preview["token"], confirmed=True)
    assert qq.outbox()[0]["status"] == "pending"
    await qq.tick()
    [(action, params)] = qq.calls
    assert action == "send_group_msg" and params["group_id"] == 300
    assert params["message"] == [segment("image", file=qq.image)]
    [row] = qq.outbox()
    assert row["status"] == "sent" and row["receipt"] == "654" and row["attempted"]
    assert qq.store.view()["stats"]["today_sent"] == 1
    with closing(qq.db.connect()) as c:
        snapshot = "\n".join(c.iterdump())
    assert "小明" not in snapshot and "base64://" not in snapshot


async def test_forward_rebuilt_as_bot_and_public_card_url_preserved(qq):
    url = "https://example.org/news/12345678"
    node = segment("forward", content=[
        segment("node", name="原始用户", uin="45678", content=[segment("text", text="这是什么")]),
        segment("node", name="另一个人", uin="34567", content=[segment("share", url=url, title="不可信")]),
        segment("node", name="原始用户", uin="45678", content=[segment("at", qq="43210"),
                segment("text", text="小明的蓝色动图"), segment("image", file="picture.gif")]),
    ])
    qq.queue(await qq.collect(2, gid=200, body=[node]))
    await qq.tick()
    [(action, params)] = qq.calls
    assert action == "send_group_forward_msg"
    assert params["group_id"] == 300
    assert params["messages"] == [
        segment("node", name="群友 A", uin="800", content=[segment("text", text="这是什么")]),
        segment("node", name="群友 B", uin="800", content=[segment("text", text=url)]),
        segment("node", name="群友 A", uin="800", content=[segment("text", text="[提及群友]某群友的蓝色动图"),
                segment("image", file=qq.image)]),
    ]
    assert qq.outbox()[0]["status"] == "sent"


@pytest.mark.parametrize("ack", ["timeout", {}, {"message_id": 0}, {"message_id": True}])
async def test_uncertain_outcome_never_retried_or_duplicated(qq, ack):
    qq.ack = ack
    item = await qq.collect(1)
    qq.queue(item)
    await qq.tick()
    await qq.tick()
    [row] = qq.outbox()
    assert row["status"] == "uncertain" and row["attempts"] == 1 and not row["receipt"]
    assert len(qq.calls) == 1
    with pytest.raises(ProfileError, match="相同"):
        qq.queue(item)


@pytest.mark.parametrize("change", ["clear", "revoke_target", "recall", "block", "exclude", "swap"])
async def test_revocation_after_render_before_qq_io(qq, change):
    item = await qq.collect(1)
    qq.queue(item)

    async def before_send():
        if change == "clear":
            qq.action("clear", gid="100", rev=qq.store.source(100)["rev"], confirmed=True)
        elif change == "revoke_target":
            qq.db.set_state("access", "groups", [400])
        elif change == "recall":
            qq.store.cache.recall(100, 1)
        elif change == "block":
            qq.dispatch.blacklist.add(98765, 100)
        elif change == "exclude":
            qq.action("exclude", ids=[item], excluded=True)
        elif change == "swap":
            with qq.db.transaction() as c:
                c.execute("UPDATE outbox SET target_id=400")

    qq.dispatch._reserve_send = before_send
    await qq.tick()
    assert not qq.calls
    [row] = qq.outbox()
    assert row["status"] == "cancelled" and not row["attempted"]
    if change == "clear":
        assert not qq.store.configured(100) and not qq.store.cache.get(item)


async def test_acl_cross_group_selection_and_historical_manual_only(qq):
    first = await qq.collect(1)
    second = await qq.collect(2, gid=200, historical=True)
    for keys, target in (([first, second], "300"), ([second], "200"), ([first], "500"), ([first], "600")):
        with pytest.raises(ProfileError):
            qq.action("preview", ids=keys, targets=[target])
    with closing(qq.db.connect()) as c, pytest.raises(ProfileError):
        material(c, qq.settings, qq.store.cache, [second], automatic=True)
    assert not qq.outbox()
    qq.queue(second)
    await qq.tick()
    assert len(qq.calls) == 1 and qq.outbox()[0]["status"] == "sent"


async def test_duplicate_images_across_sources_and_hourly_limit_per_target(qq):
    picture = segment("image", file="picture.gif")
    first = await qq.collect(1, body=package(segment("text", text="标题一"), picture))
    second = await qq.collect(2, gid=200, body=package(segment("text", text="标题二"), picture))
    qq.queue(first)
    await qq.tick()
    with pytest.raises(ProfileError, match="相似"):
        qq.queue(second)
    for n in range(3, 8):
        qq.queue(await qq.collect(n))
    extra = await qq.collect(8)
    with pytest.raises(ProfileError, match="小时"):
        qq.queue(extra)
    qq.queue(extra, "400")
    assert len(qq.outbox()) == 7
