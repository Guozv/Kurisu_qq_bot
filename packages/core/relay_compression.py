"""Bounded local copy for relay only. Original QQ objects are never modified."""

from __future__ import annotations

import io
import math
from dataclasses import dataclass

from PIL import Image, ImageOps

from .media import MediaService, MediaTooLarge

MIB = 1024**2
MAX_SOURCE = 24 * MIB
MAX_OUTPUT = 8 * MIB
MAX_EDGE = 8192
MIN_EDGE = 320
MIN_KIB = 256
_MAX_PIXELS = 40_000_000
_OUTPUT_PIXELS = 20_000_000
_MAX_ANIM_PIXELS = 4_000_000
_MAX_ANIM_TOTAL = 192_000_000
_MAX_STORED_PIXELS = 24_000_000
_MAX_FRAMES = 360
_FORMATS = ("JPEG", "PNG", "GIF", "WEBP")
_MIME = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "GIF": "image/gif"}


class RelayMedia(MediaService):
    """Only the relay spool can read a larger source. A smaller configured cap wins."""

    async def _image_bytes(self, ref, *, limit=None, fallback_to_file=False):
        if limit != MAX_SOURCE or getattr(self.settings, "media_max_image_bytes", MAX_OUTPUT) < MAX_OUTPUT:
            return await super()._image_bytes(ref, limit=limit, fallback_to_file=fallback_to_file)
        return await self._read_image(ref, limit=MAX_SOURCE, bounded=True, fallback_to_file=fallback_to_file)


@dataclass(frozen=True)
class Options:
    enabled: bool = True
    target_kib: int = MAX_OUTPUT // 1024
    max_edge: int = 0

    def __post_init__(self):
        if (
            type(self.enabled) is not bool
            or type(self.target_kib) is not int
            or not MIN_KIB <= self.target_kib <= MAX_OUTPUT // 1024
            or type(self.max_edge) is not int
            or self.max_edge != 0
            and not MIN_EDGE <= self.max_edge <= MAX_EDGE
        ):
            raise ValueError("图片压缩参数不在允许的范围内。")

    @property
    def target(self):
        return self.target_kib * 1024 if self.enabled else MAX_OUTPUT

    def state(self):
        return dict(enabled=self.enabled, target_kib=self.target_kib, max_edge=self.max_edge)


def options(cfg):
    data = cfg.get("compression", {})
    try:
        return Options(**data) if isinstance(data, dict) else Options(False)
    except (TypeError, ValueError):
        return Options(False)


def _size(size, ratio):
    return tuple(max(1, int(edge * min(1, ratio))) for edge in size)


def _resize(frame, size):
    return frame if frame.size == size else frame.resize(size, Image.Resampling.LANCZOS, reducing_gap=3)


def _save(picture, fmt, **kwargs):
    with io.BytesIO() as stream:
        picture.save(stream, format=fmt, **kwargs)
        return stream.getvalue()


def _scale(size, length, target):
    return _size(size, min(0.9, math.sqrt(target / length) * 0.96))


def _still(source, size, target):
    image = ImageOps.exif_transpose(source)
    alpha = "A" in image.getbands() or "transparency" in image.info
    image = image.convert("RGBA" if alpha else "RGB")
    image.info.clear()
    # Keep small diagrams lossless, limit encoder work on large photographs.
    for attempt in range(6):
        current = _resize(image, size)
        if (source.format in ("PNG", "GIF") and attempt == 0) or (alpha and max(size) > 16383):
            data = _save(current, "PNG", compress_level=5)
            if len(data) <= target:
                return data, "PNG", size
        webp = alpha or (source.format == "WEBP" and max(size) <= 16383)
        if webp:
            if max(size) <= 16383:
                data = _save(current, "WEBP", quality=92, method=3)
        else:
            data = _save(current, "JPEG", quality=92, subsampling=0)
            if len(data) > target:
                data = _save(current, "JPEG", quality=88, subsampling=2)
        if len(data) <= target:
            return data, "WEBP" if webp else "JPEG", size
        size = _scale(size, len(data), target)
    raise MediaTooLarge("图片无法压缩到目标大小。")


def _animation(source, size, n, target):
    fmt = source.format
    poster = bool(fmt == "PNG" and source.info.get("default_image"))
    durations = []
    props = {}
    if "loop" in source.info:
        props["loop"] = source.info["loop"]
    if fmt == "PNG":
        props.update(default_image=poster, disposal=0, blend=0, compress_level=5)
    elif fmt == "GIF":
        props.update(disposal=2, optimize=True)
    elif fmt == "WEBP":
        props.update(quality=88, method=3)
    frames = []
    canvas = frames_size(source)
    # Decode the fully composed canvas, never sample, reorder or flatten a GIF.
    for index in range(n):
        source.seek(index)
        frame = ImageOps.exif_transpose(source)
        if index or not poster:
            durations.append(round(source.info.get("duration", 0)))
        if frame.size != canvas:
            raise MediaTooLarge("动图画面尺寸不一致。")
        frame = frame.convert("RGBA")
        frame.info.clear()
        frames.append(_resize(frame, size))
    for _ in range(5):
        current = [_resize(im, size) for im in frames]
        data = _save(current[0], fmt, save_all=True, append_images=current[1:], duration=durations, **props)
        if len(data) <= target:
            with Image.open(io.BytesIO(data), formats=(fmt,)) as result:
                if (
                    result.n_frames != n
                    or result.info.get("loop") != props.get("loop")
                    or result.size != size
                    or bool(result.info.get("default_image")) != poster
                ):
                    raise MediaTooLarge("动图结构无法完整保留。")
                for i in range(n):
                    result.seek(i)
                    result.load()
                    if i or not poster:
                        if round(result.info.get("duration", 0)) != durations[i - int(poster)]:
                            raise MediaTooLarge("动图时序无法完整保留。")
            return data, fmt, size
        size = _scale(size, len(data), target)
    raise MediaTooLarge("动图无法压缩到目标大小。")


def frames_size(source):
    return source.size[::-1] if source.getexif().get(274) in (5, 6, 7, 8) else source.size


def compress(data, mime, policy: Options, *, limit=MAX_OUTPUT):
    """Return (encoded, MIME, public metrics or None). Call on a worker thread."""
    target = min(limit, policy.target, MAX_OUTPUT)
    if len(data) > MAX_SOURCE or not policy.enabled and len(data) > target:
        raise MediaTooLarge("图片超出搬运处理上限。")
    if not policy.enabled:
        return data, mime, None
    try:
        with Image.open(io.BytesIO(data), formats=_FORMATS) as source:
            if _MIME.get(source.format) != mime or source.width * source.height > _MAX_PIXELS:
                raise MediaTooLarge("图片超出可处理范围。")
            pixels = source.width * source.height
            edge = policy.max_edge or max(source.size)
            if max(source.size) <= edge and len(data) <= target and pixels <= _OUTPUT_PIXELS:
                return data, mime, None
            before = frames_size(source)
            n = getattr(source, "n_frames", 1)
            if n < 1 or (
                n > 1 and (n > _MAX_FRAMES or pixels > _MAX_ANIM_PIXELS or pixels * n > _MAX_ANIM_TOTAL)
            ):
                raise MediaTooLarge("动图解码超出处理上限。")
            budget = min(_OUTPUT_PIXELS, _MAX_STORED_PIXELS // n)
            size = _size(before, min(edge / max(before), math.sqrt(budget / pixels), 65500 / max(before)))
            if n > 1:
                result, fmt, size = _animation(source, size, n, target)
            else:
                result, fmt, size = _still(source, size, target)
        if len(result) > target or size[0] * size[1] > _OUTPUT_PIXELS:
            raise MediaTooLarge("图片压缩超出处理上限。")
        with Image.open(io.BytesIO(result), formats=(fmt,)) as check:
            if check.size != size:
                raise MediaTooLarge("压缩尺寸校验失败。")
            check.verify()
        return (
            result,
            _MIME[fmt],
            dict(
                before=len(data),
                after=len(result),
                original_size=list(before),
                size=list(size),
                frames=n,
                format=fmt,
            ),
        )
    except (OSError, ValueError, EOFError, SyntaxError, Image.DecompressionBombError, OverflowError) as exc:
        if len(data) <= target and not policy.max_edge:
            # An incomplete small download must retain the normal media retry policy.
            raise
        raise MediaTooLarge("无法生成完整的压缩副本。") from exc
