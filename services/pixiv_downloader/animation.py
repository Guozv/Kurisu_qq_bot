"""Build a bounded animated GIF from a Pixiv ugoira frame archive."""
from __future__ import annotations

import io
import math
import zipfile

from PIL import Image

from packages.core.pixiv import PixivError, UGOIRA_VARIANT

VERSION = UGOIRA_VARIANT
MAX_FRAMES = 1000
MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 256 * 1024 * 1024
MAX_PIXELS = 400_000


def _frame_name(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 255
            or "/" in value or "\\" in value or value in {".", ".."}):
        raise PixivError("invalid_image")
    return value


def _read_frame(archive, name):
    try:
        info = archive.getinfo(name)
    except KeyError:
        raise PixivError("invalid_image") from None
    if not 0 < info.file_size <= MAX_FRAME_BYTES:
        raise PixivError("too_large")
    with archive.open(name) as stream:
        data = stream.read(MAX_FRAME_BYTES + 1)
    if len(data) != info.file_size:
        raise PixivError("invalid_image")
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            if image.width <= 0 or image.height <= 0 or image.width * image.height > 40_000_000:
                raise PixivError("invalid_image")
            rgba = image.convert("RGBA")
    except PixivError:
        raise
    except (OSError, ValueError, Image.DecompressionBombError):
        raise PixivError("invalid_image") from None
    background = Image.new("RGBA", rgba.size, "white")
    return Image.alpha_composite(background, rgba).convert("RGB")


def build_gif(source, frames, destination, *, max_side=800, max_bytes=20 * 1024 * 1024):
    if not isinstance(frames, list) or not 1 <= len(frames) <= MAX_FRAMES:
        raise PixivError("invalid_image")
    delays = []
    for frame in frames:
        delay = frame.get("delay") if isinstance(frame, dict) else None
        if type(delay) is not int:
            raise PixivError("invalid_image")
        delays.append(max(20, min(10_000, delay)))
    pictures = []
    total = 0
    target = None
    try:
        with zipfile.ZipFile(source) as archive:
            names = set(archive.namelist())
            for frame in frames:
                name = _frame_name(frame.get("file"))
                if name not in names:
                    raise PixivError("invalid_image")
                total += archive.getinfo(name).file_size
                if total > MAX_TOTAL_BYTES:
                    raise PixivError("too_large")
                picture = _read_frame(archive, name)
                if target is None:
                    width, height = picture.size
                    scale = min(1.0, max_side / max(width, height), math.sqrt(MAX_PIXELS / (width * height)))
                    target = (max(1, round(width * scale)), max(1, round(height * scale)))
                elif picture.size != (width, height):
                    raise PixivError("invalid_image")
                pictures.append(picture.resize(target, Image.Resampling.LANCZOS) if picture.size != target else picture)
    except (zipfile.BadZipFile, OSError):
        raise PixivError("invalid_image") from None
    current = target
    for _ in range(3):
        rendered = pictures if current == target else [picture.resize(current, Image.Resampling.LANCZOS) for picture in pictures]
        rendered[0].save(destination, format="GIF", save_all=True, append_images=rendered[1:],
                         duration=delays, loop=0, optimize=True, disposal=2)
        size = destination.stat().st_size
        if 0 < size <= max_bytes:
            return
        current = (max(1, current[0] // 2), max(1, current[1] // 2))
    raise PixivError("too_large")
