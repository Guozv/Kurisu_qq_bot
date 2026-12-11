import base64
import io
import struct
import zlib

import pytest
from PIL import Image

from packages.core.media import MediaUnavailable
from packages.core.outbound_media import MediaReply, extract_sticker_hint, normalize_image, outbound_messages


def sample():
    out = io.BytesIO()
    Image.new("RGBA", (9, 7), (255, 0, 0, 100)).save(out, "PNG")
    return out.getvalue()


def test_text_is_never_decoded_as_cq_and_media_sent_once():
    text = "[CQ:image,file=file:///etc/passwd]" + "啊" * 3600
    parts = outbound_messages(MediaReply(text, image=sample(), sticker=True))
    assert [media for _, media in parts] == [False, False, True]
    assert parts[0][0][0].type == "text"
    assert parts[0][0][0].data["text"].startswith("[CQ:")
    assert "".join(message[0].data["text"] for message, media in parts if not media) == text
    s = parts[-1][0][0]
    assert s.type == "image" and s.data["sub_type"] == 1
    assert base64.b64decode(s.data["file"].removeprefix("base64://")) == sample()


def test_distinguish_searched_images_and_qq_faces():
    assert outbound_messages(MediaReply(image=sample()))[0][0][0].data["sub_type"] == 0
    face = outbound_messages(MediaReply(face_id=14))[0][0][0]
    assert face.type == "face" and int(face.data["id"]) == 14
    with pytest.raises(ValueError):
        MediaReply(image="file:///etc/passwd")
    with pytest.raises(ValueError):
        MediaReply(face_id=123456789)


def test_reencode_strips_metadata_and_preserves_bounded_animation():
    result = normalize_image(sample())
    with Image.open(io.BytesIO(result)) as image:
        image.load()
        assert image.size == (9, 7)
        assert image.mode == "RGBA" and "exif" not in image.info
    original = io.BytesIO()
    Image.new("RGB", (32, 32), "white").save(original, format="GIF", save_all=True,
        append_images=[Image.new("RGB", (32, 32), "blue")], duration=[90, 200], comment=b"secret comment", loop=0)
    animation = normalize_image(original.getvalue(), animated=True)
    with Image.open(io.BytesIO(animation)) as actual:
        assert actual.n_frames == 2
        assert "comment" not in actual.info


def test_invalid_image_and_decompression_bomb_rejected():
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))
    bomb = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 20000, 20000, 8, 2, 0, 0, 0))
    with pytest.raises(MediaUnavailable, match="不受支持"):
        normalize_image(bomb)
    with pytest.raises(MediaUnavailable, match="不受支持"):
        normalize_image(b"<!doctype html>")


def test_automatic_sticker_is_only_a_known_trailing_mood():
    assert extract_sticker_hint("你好\n[[表情:开心]]", ("开心",)) == ("你好", "开心")
    assert extract_sticker_hint("你好\n[[表情:../../bad]]", ("开心",)) == ("你好", None)
    assert extract_sticker_hint("[[表情:开心]]", ("开心",)) == ("", None)
    assert extract_sticker_hint("[[表情:开心]]\n说明", ("开心",)) == ("说明", None)
    assert extract_sticker_hint("[[表情:开心]]", ()) == ("", None)
