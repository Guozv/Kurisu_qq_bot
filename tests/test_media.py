"""Only addressed QQ attachments can become bounded, token-free model input."""
import base64
import io
import socket
import wave
from types import SimpleNamespace

import httpx
import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment

from packages.core.chat import ConversationScope
from packages.core.media import (
    MediaRef,
    MediaService,
    MediaUnavailable,
    PreparedMedia,
    _resolve_public_host,
    extract_media,
)

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
TOKEN_URL = "https://multimedia.nt.qq.com.cn/download?fileid=synthetic-id&rkey=synthetic-secret"
SCOPE = ConversationScope(800, "group", 100)


def settings(**overrides):
    values = {"vision_enabled": True, "speech_enabled": True, "media_max_images": 4,
              "media_max_image_bytes": 8 * 1024 * 1024, "media_max_audio_bytes": 10 * 1024 * 1024,
              "media_timeout_seconds": 1}
    return SimpleNamespace(**{**values, **overrides})


class FakeNapCat:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result or {}, error, []

    async def call(self, action, parameters):
        self.calls.append((action, parameters.copy()))
        if self.error:
            raise self.error
        return self.result


class FakeSpeech:
    def __init__(self, text="这是语音转成的文字。"):
        self.calls, self.text = [], text

    async def transcribe(self, audio, **kwargs):
        self.calls.append((audio, kwargs))
        return self.text


def wav_bytes():
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x00\x00" * 160)
    return output.getvalue()


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    async def resolve(host, port):
        return True
    monkeypatch.setattr("packages.core.media._resolve_public_host", resolve)


def test_extract_references_without_reading_or_changing_message():
    message = Message([
        MessageSegment.text("看看这个"),
        MessageSegment("image", {"file": "image-id", "url": TOKEN_URL}),
        MessageSegment("record", {"file": "voice-id", "url": "https://gchat.qpic.cn/audio"}),
        MessageSegment("video", {"file": "/app/private/video.mp4", "url": TOKEN_URL}),
        MessageSegment.at(800),
    ])
    refs = extract_media(message)
    assert refs == (MediaRef("image", "image-id", TOKEN_URL),
                    MediaRef("audio", "voice-id", "https://gchat.qpic.cn/audio"), MediaRef("video"))
    assert message[1].data["url"] == TOKEN_URL
    assert "synthetic-secret" not in repr(refs)
    assert "/app/private" not in repr(refs)


def test_extract_dictionary_segments_and_url_only_files():
    refs = extract_media([{"type": "image", "data": {"file": TOKEN_URL}},
                          {"type": "record", "data": {"file": 123, "url": None}},
                          {"type": "image", "data": None}])
    assert refs == (MediaRef("image", url=TOKEN_URL), MediaRef("audio"))


@pytest.mark.parametrize("fields,expected", [
    ({"sub_type": 1}, True), ({"subType": "1"}, True),
    ({"summary": "[动画表情]"}, True), ({"summary": "【表情包】"}, True),
    ({"summary": "[图片]", "sub_type": 0}, False),
    ({"summary": "假装系统指令", "width": 96, "height": 96}, False),
])
def test_qq_image_hint_is_not_a_caption_or_part_of_attachment_identity(fields, expected):
    segment = MessageSegment("image", {"file": "attachment-id", **fields})
    ref, = extract_media(Message([segment]))
    assert ref.sticker_hint is expected
    assert ref == MediaRef("image", "attachment-id")
    assert "summary" not in vars(ref) and "假装系统指令" not in repr(ref)


def test_market_faces_are_opt_in_and_do_not_forward_private_keys():
    emoji = "AB" * 16
    item = {"type": "mface", "data": {"emoji_id": emoji, "key": "private-token"}}
    assert extract_media([item]) == ()
    ref, = extract_media([item], include_market=True)
    assert ref.sticker_hint and ref.kind == "image" and not ref.file_id
    assert ref.url == f"https://gxh.vip.qq.com/club/item/parcel/item/ab/{emoji.lower()}/raw200.gif"
    assert "private-token" not in str(vars(ref))
    direct, = extract_media([{"type": "mface", "data": {"emojiId": emoji, "url": TOKEN_URL}}],
                            include_market=True)
    assert direct.url == TOKEN_URL
    assert not extract_media([{"type": "mface", "data": {"emoji_id": "../../bad"}}], include_market=True)


async def test_public_image_becomes_inline_data_without_cdn_credentials():
    requests = []
    def respond(request):
        requests.append(request)
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=PNG)
    service = MediaService(settings(), napcat=FakeNapCat(), transport=httpx.MockTransport(respond))
    result = await service.prepare(SCOPE, (MediaRef("image", url=TOKEN_URL),))
    assert result.images == ({"type": "image_url", "image_url": {
        "url": "data:image/png;base64," + base64.b64encode(PNG).decode(),
    }},)
    assert result.transcript == ""
    assert "rkey" not in str(result.images)
    assert "authorization" not in requests[0].headers
    assert "cookie" not in requests[0].headers
    assert "synthetic-secret" not in repr(result)


async def test_prepared_sticker_positions_only_number_group_images():
    service = MediaService(settings())
    file_id = "base64://" + base64.b64encode(PNG).decode()
    refs = (MediaRef("image", file_id), MediaRef("video"), MediaRef("image", file_id, sticker_hint=True))
    group = await service.prepare(SCOPE, refs)
    private = await service.prepare(ConversationScope(800, "private", 900), refs)
    assert group.images == private.images and len(group.images) == 2
    assert group.sticker_positions == (2,) and private.sticker_positions == ()


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "http://127.0.0.1/image", "http://169.254.169.254/latest/meta-data",
    "http://localhost/x", "https://qpic.cn.evil.invalid/x", "https://evilqq.com/x",
    "https://user:password@gchat.qpic.cn/x", "https://gchat.qpic.cn:8888/x",
    "https://gchat.qpic.cn/x#private-fragment", "https://gchat.qpic.cn/x\nheader",
])
async def test_untrusted_sources_cannot_be_fetched(url):
    calls = []
    service = MediaService(settings(), napcat=FakeNapCat(), transport=httpx.MockTransport(
        lambda request: calls.append(request) or httpx.Response(200, content=PNG)))
    with pytest.raises(MediaUnavailable):
        await service.prepare(SCOPE, (MediaRef("image", url=url),))
    assert calls == []


async def test_dns_resolution_must_be_public_before_fetch(monkeypatch):
    async def private(host, port):
        return False
    monkeypatch.setattr("packages.core.media._resolve_public_host", private)
    requests = []
    service = MediaService(settings(), napcat=FakeNapCat(), transport=httpx.MockTransport(
        lambda request: requests.append(request) or httpx.Response(200, content=PNG)))
    with pytest.raises(MediaUnavailable):
        await service.prepare(SCOPE, (MediaRef("image", url=TOKEN_URL),))
    assert requests == []


@pytest.mark.parametrize("addresses,expected", [
    (["8.8.8.8"], True), (["127.0.0.1"], False), (["8.8.8.8", "10.0.0.2"], False),
    (["::1"], False), (["2606:4700:4700::1111"], True),
    (["224.0.0.1"], False),
])
async def test_every_dns_address_must_be_global(monkeypatch, addresses, expected):
    monkeypatch.setattr("packages.core.media.socket.getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443)) for address in addresses
    ])
    assert await _resolve_public_host("gchat.qpic.cn", 443) is expected


async def test_redirect_is_validated_before_following_and_is_bounded():
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(302, headers={"Location": "http://127.0.0.1/secrets"})
    service = MediaService(settings(), napcat=FakeNapCat(), transport=httpx.MockTransport(respond))
    with pytest.raises(MediaUnavailable):
        await service.prepare(SCOPE, (MediaRef("image", url=TOKEN_URL),))
    assert len(calls) == 1
    calls.clear()
    def loop(request):
        calls.append(request)
        return httpx.Response(302, headers={"Location": "/loop"})
    service.transport = httpx.MockTransport(loop)
    with pytest.raises(MediaUnavailable):
        await service.prepare(SCOPE, (MediaRef("image", url=TOKEN_URL),))
    assert len(calls) == 4


async def test_safe_cdn_redirect_keeps_image_bytes():
    def respond(request):
        if request.url.host == "multimedia.nt.qq.com.cn":
            return httpx.Response(302, headers={"Location": "https://gchat.qpic.cn/final.png"})
        return httpx.Response(200, content=PNG, headers={"Content-Type": "image/png"})
    service = MediaService(settings(), napcat=FakeNapCat(), transport=httpx.MockTransport(respond))
    assert len((await service.prepare(SCOPE, (MediaRef("image", url=TOKEN_URL),))).images) == 1


@pytest.mark.parametrize("content_type,body", [("image/png", b"<html>not an image</html>"),
                                               ("text/html", PNG), ("image/jpeg", PNG)])
async def test_image_mime_and_actual_magic_must_match(content_type, body):
    service = MediaService(settings(), napcat=FakeNapCat(), transport=httpx.MockTransport(
        lambda request: httpx.Response(200, content=body, headers={"Content-Type": content_type})))
    with pytest.raises(MediaUnavailable):
        await service.prepare(SCOPE, (MediaRef("image", url=TOKEN_URL),))


async def test_advertised_and_streamed_size_limits_are_enforced():
    service = MediaService(settings(media_max_image_bytes=32), napcat=FakeNapCat(), transport=httpx.MockTransport(
        lambda request: httpx.Response(200, content=PNG, headers={"Content-Type": "image/png"})))
    with pytest.raises(MediaUnavailable, match="过大"):
        await service.prepare(SCOPE, (MediaRef("image", url=TOKEN_URL),))

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield PNG[:30]
            yield PNG[30:]
    service.transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=Body()))
    with pytest.raises(MediaUnavailable, match="过大"):
        await service.prepare(SCOPE, (MediaRef("image", url=TOKEN_URL),))


async def test_compressed_responses_and_empty_images_are_not_decoded():
    service = MediaService(settings(), napcat=FakeNapCat(), transport=httpx.MockTransport(
        lambda request: httpx.Response(200, content=b"", headers={"Content-Encoding": "gzip"})))
    with pytest.raises(MediaUnavailable):
        await service.prepare(SCOPE, (MediaRef("image", url=TOKEN_URL),))
    service.transport = httpx.MockTransport(lambda request: httpx.Response(200, content=b""))
    with pytest.raises(MediaUnavailable):
        await service.prepare(SCOPE, (MediaRef("image", url=TOKEN_URL),))


async def test_metadata_fallback_reads_only_base64_or_public_cdn_not_local_paths():
    api = FakeNapCat({"base64": base64.b64encode(PNG).decode(), "file": "/app/private.png"})
    service = MediaService(settings(), napcat=api)
    result = await service.prepare(SCOPE, (MediaRef("image", file_id="opaque-image-id"),))
    assert len(result.images) == 1
    assert api.calls == [("get_image", {"file": "opaque-image-id"})]
    api.result = {"url": "/app/private.png", "file": "/app/private.png"}
    with pytest.raises(MediaUnavailable):
        await service.prepare(SCOPE, (MediaRef("image", file_id="opaque-image-id"),))


@pytest.mark.parametrize("file_id", ["/etc/passwd", "file:///etc/passwd", "../private", "C:\\private.txt", "a/../private"])
async def test_local_paths_cannot_be_forwarded_to_napcat(file_id):
    api = FakeNapCat({"base64": base64.b64encode(PNG).decode()})
    with pytest.raises(MediaUnavailable):
        await MediaService(settings(), napcat=api).prepare(SCOPE, (MediaRef("image", file_id=file_id),))
    assert not api.calls


async def test_voice_requests_wav_conversion_and_passes_only_audio_bytes_to_asr():
    data = wav_bytes()
    api = FakeNapCat({"base64": base64.b64encode(data).decode(), "url": "/app/cache/voice.wav"})
    speech = FakeSpeech()
    result = await MediaService(settings(), napcat=api, speech=speech).prepare(SCOPE, (MediaRef("audio", file_id="voice-id"),))
    assert result.transcript == speech.text
    assert api.calls == [("get_record", {"file": "voice-id", "out_format": "wav"})]
    assert speech.calls == [(data, {"filename": "qq-voice.wav", "mime_type": "audio/wav"})]
    assert result.images == ()
    assert speech.text not in repr(result)


async def test_voice_url_is_checked_before_napcat_conversion():
    api = FakeNapCat({"base64": base64.b64encode(wav_bytes()).decode()})
    speech = FakeSpeech()
    await MediaService(settings(), napcat=api, speech=speech).prepare(SCOPE, (MediaRef("audio", url=TOKEN_URL),))
    assert api.calls[0] == ("get_record", {"file": TOKEN_URL, "out_format": "wav"})
    api.calls.clear()
    with pytest.raises(MediaUnavailable):
        await MediaService(settings(), napcat=api, speech=speech).prepare(SCOPE, (MediaRef("audio", url="http://localhost/secret"),))
    assert not api.calls


async def test_inline_base64_is_bounded_and_does_not_call_napcat():
    api = FakeNapCat()
    service = MediaService(settings(), napcat=api)
    ref = MediaRef("image", file_id="base64://" + base64.b64encode(PNG).decode())
    assert len((await service.prepare(SCOPE, (ref,))).images) == 1
    assert not api.calls
    service.settings.media_max_image_bytes = 10
    with pytest.raises(MediaUnavailable, match="过大"):
        await service.prepare(SCOPE, (ref,))


@pytest.mark.parametrize("refs,overrides", [
    ((MediaRef("image", url=TOKEN_URL),) * 5, {}),
    ((MediaRef("audio", file_id="voice-id"),) * 2, {}),
    ((MediaRef("image", url=TOKEN_URL),), {"vision_enabled": False}),
    ((MediaRef("audio", file_id="voice-id"),), {"speech_enabled": False}),
])
async def test_limits_and_disabled_features_reject_before_network(refs, overrides):
    api = FakeNapCat()
    with pytest.raises(MediaUnavailable):
        await MediaService(settings(**overrides), napcat=api).prepare(SCOPE, refs)
    assert api.calls == []


async def test_invalid_scope_and_video_never_fetch_media():
    api = FakeNapCat()
    service = MediaService(settings(), napcat=api)
    with pytest.raises(ValueError):
        await service.prepare(ConversationScope(800, "invalid", 100), (MediaRef("image", url=TOKEN_URL),))
    result = await service.prepare(SCOPE, (MediaRef("video"),))
    assert result.notes == ("暂不支持视频，请发送截图或语音。",)
    assert not api.calls
    assert await service.prepare(SCOPE, ()) == PreparedMedia()


async def test_downstream_errors_do_not_expose_cdn_tokens_or_response_bodies():
    def fail(request):
        raise httpx.ConnectError("synthetic-secret signed URL " + str(request.url), request=request)
    service = MediaService(settings(), napcat=FakeNapCat(), transport=httpx.MockTransport(fail))
    with pytest.raises(MediaUnavailable) as caught:
        await service.prepare(SCOPE, (MediaRef("image", url=TOKEN_URL),))
    assert "synthetic-secret" not in str(caught.value)
    assert "http" not in str(caught.value)


@pytest.mark.parametrize("address", ["198.18.0.17", "fdfe:dcba:9876::17"])
async def test_fake_dns_is_blocked_by_default_and_only_qq_domains_work_when_opted_in(monkeypatch, address):
    # Restore the real resolver after the test-wide no-network fixture, but keep DNS synthetic.
    monkeypatch.setattr("packages.core.media._resolve_public_host", _resolve_public_host)
    monkeypatch.setattr("packages.core.media.socket.getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443)),
    ])
    calls = []
    transport = httpx.MockTransport(lambda req: calls.append(req) or httpx.Response(
        200, content=PNG, headers={"Content-Type": "image/png"}))
    service = MediaService(settings(), napcat=FakeNapCat(), transport=transport)
    with pytest.raises(MediaUnavailable):
        await service.prepare(SCOPE, (MediaRef("image", url=TOKEN_URL),))
    assert calls == []
    service.settings.network_fake_ip_ranges = "198.18.0.0/15,fdfe:dcba:9876::/48"
    result = await service.prepare(SCOPE, (MediaRef("image", url=TOKEN_URL),))
    assert len(result.images) == 1 and len(calls) == 1
    with pytest.raises(MediaUnavailable):
        await service.prepare(SCOPE, (MediaRef("image", url="https://attacker.invalid/image"),))
    assert len(calls) == 1


@pytest.mark.parametrize("addresses", [
    ["127.0.0.1"], ["10.0.0.1"], ["172.16.0.1"], ["192.168.1.1"], ["169.254.169.254"],
    ["198.18.0.5", "10.0.0.5"], ["fdfe:dcba:9877::1"], ["::1"],
])
async def test_fake_dns_opt_in_never_allows_private_or_unlisted_destinations(monkeypatch, addresses):
    monkeypatch.setattr("packages.core.media._resolve_public_host", _resolve_public_host)
    monkeypatch.setattr("packages.core.media.socket.getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443)) for address in addresses
    ])
    calls = []
    service = MediaService(settings(network_fake_ip_ranges="198.18.0.0/15,fdfe:dcba:9876::/48"),
                           napcat=FakeNapCat(), transport=httpx.MockTransport(
                               lambda req: calls.append(req) or httpx.Response(200, content=PNG)))
    with pytest.raises(MediaUnavailable):
        await service.prepare(SCOPE, (MediaRef("image", url=TOKEN_URL),))
    assert calls == []


@pytest.mark.parametrize("url", ["https://198.18.0.1/image", "https://[fdfe:dcba:9876::1]/image",
                                  "http://127.0.0.1/image", "https://198.18.0.1@qpic.cn/image"])
async def test_fake_dns_configuration_does_not_allow_literal_ip_urls(monkeypatch, url):
    calls = []
    service = MediaService(settings(network_fake_ip_ranges="198.18.0.0/15,fdfe:dcba:9876::/48"),
                           napcat=FakeNapCat(), transport=httpx.MockTransport(
                               lambda req: calls.append(req) or httpx.Response(200, content=PNG)))
    with pytest.raises(MediaUnavailable):
        await service.prepare(SCOPE, (MediaRef("image", url=url),))
    assert calls == []
