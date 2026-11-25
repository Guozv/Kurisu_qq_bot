"""Bounded image bytes and typed QQ replies. Never send an arbitrary file or URL."""
from __future__ import annotations

import base64
import io
import re
from dataclasses import dataclass, field

from nonebot.adapters.onebot.v11 import Message, MessageSegment

from packages.core.media import MediaUnavailable

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 16_000_000
MAX_ANIMATED_PIXELS = 36_000_000
MAX_FRAMES = 120
TEXT_PART_SIZE = 3500


@dataclass(frozen=True)
class StickerHint:
    text: str
    mood: str


def extract_sticker_hint(answer: str, labels: tuple[str, ...]) -> tuple[str, str | None]:
    """A model may suggest one known mood, never a message segment or asset ID."""
    if not labels:
        return answer, None
    lines = answer.rstrip().splitlines()
    marker = re.compile(r"^\s*\[\[表情[:：]([^\[\]\r\n]{0,24})\]\]\s*$")
    hints = [match for i, line in enumerate(lines) if (match := marker.fullmatch(line)) and i == len(lines) - 1]
    body = "\n".join(line for line in lines if not marker.fullmatch(line)).strip()
    mood = hints[0][1].strip() if hints else None
    return body, mood if mood in labels and body else None


@dataclass(frozen=True)
class MediaReply:
    text: str = ""
    image: bytes | None = field(default=None, repr=False)
    sticker: bool = False
    face_id: int | None = None

    def __post_init__(self):
        if not isinstance(self.text, str):
            raise TypeError("Reply text must be a string")
        if self.image is not None and (type(self.image) is not bytes or not 0 < len(self.image) <= MAX_IMAGE_BYTES):
            raise ValueError("Invalid reply image bytes")
        if self.face_id is not None and (type(self.face_id) is not int or not 0 <= self.face_id <= 4096 or self.image is not None):
            raise ValueError("Invalid QQ face ID")
        if not self.text and self.image is None and self.face_id is None:
            raise ValueError("Empty media reply")


def normalize_image(data: bytes, *, animated: bool = False) -> bytes:
    """Inspect actual image data and re-encode it with bounded dimensions and frames."""
    from PIL import Image, ImageOps

    error = "这张图片格式、大小或帧数不受支持。"
    if type(data) is not bytes or not 0 < len(data) <= MAX_IMAGE_BYTES:
        raise MediaUnavailable(error)
    try:
        with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "GIF", "WEBP")) as source:
            width, height = source.size
            if not 0 < width * height <= MAX_PIXELS:
                raise MediaUnavailable(error)
            frames = getattr(source, "n_frames", 1) if animated else 1
            if not 1 <= frames <= MAX_FRAMES or (frames > 1 and frames * width * height > MAX_ANIMATED_PIXELS):
                raise MediaUnavailable(error)
            output = io.BytesIO()
            if frames > 1:
                rendered, durations = [], []
                for index in range(frames):
                    source.seek(index)
                    frame = source.convert("RGBA")
                    frame.thumbnail((512, 512), Image.Resampling.LANCZOS)
                    frame.info.clear()
                    rendered.append(frame)
                    try:
                        durations.append(max(20, min(5000, int(source.info.get("duration", 100)))))
                    except (ValueError, OverflowError, TypeError):
                        durations.append(100)
                rendered[0].save(output, format="GIF", save_all=True, append_images=rendered[1:],
                                 duration=durations, loop=0, disposal=2)
            else:
                frame = ImageOps.exif_transpose(source)
                # JPEG is compact for photographs. Keep alpha where it actually exists.
                alpha = frame.mode in {"RGBA", "LA"} or "transparency" in frame.info
                if alpha:
                    frame = frame.convert("RGBA")
                    if frame.getchannel("A").getextrema() == (255, 255):
                        alpha = False
                frame = frame.convert("RGBA" if alpha else "RGB")
                frame.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                frame.info.clear()
                frame.save(output, format="PNG" if alpha else "JPEG", quality=87)
            result = output.getvalue()
    except MediaUnavailable:
        raise
    except (OSError, ValueError, TypeError, OverflowError, EOFError, SyntaxError, Image.DecompressionBombError):
        raise MediaUnavailable(error) from None
    if not 0 < len(result) <= MAX_IMAGE_BYTES:
        raise MediaUnavailable(error)
    return result


def outbound_messages(reply: str | MediaReply) -> list[tuple[Message, bool]]:
    """One final media segment, after the text chunks. CQ-like text stays text."""
    text = reply.text if isinstance(reply, MediaReply) else reply
    if not isinstance(text, str):
        raise TypeError("Unsupported QQ reply")
    parts = [(Message(MessageSegment.text(text[i:i + TEXT_PART_SIZE])), False)
             for i in range(0, len(text), TEXT_PART_SIZE)]
    if not isinstance(reply, MediaReply):
        return parts
    media = None
    if reply.image is not None:
        data = {"file": "base64://" + base64.b64encode(reply.image).decode("ascii"), "sub_type": 1 if reply.sticker else 0}
        media = MessageSegment("image", data)
    elif reply.face_id is not None:
        media = MessageSegment.face(reply.face_id)
    if media:
        if parts:
            message, _ = parts[-1]
            message.append(media)
            parts[-1] = message, True
        else:
            parts.append((Message(media), True))
    return parts
