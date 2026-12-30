"""Bounded sampling of displayed relay images, before local OCR."""

from __future__ import annotations

import hashlib

from PIL import Image, ImageOps

_MAX_PIXELS = 20_000_000
_MAX_ANIMATION_PIXELS = 4_000_000
_MAX_FRAMES = 360
_MAX_DECODE_PIXELS = 192_000_000


class FrameLimitError(Image.DecompressionBombError):
    """The whole image must be skipped, including any frames already decoded."""


def _display(source: Image.Image) -> Image.Image:
    frame = ImageOps.exif_transpose(source)
    # A rotated RGB copy may retain cached EXIF even after clearing .info.
    picture = Image.new("RGB", frame.size, "white")
    if frame.mode == "RGB" and "transparency" not in frame.info:
        picture.paste(frame)
    else:
        rgba = frame.convert("RGBA")
        picture.paste(rgba, mask=rgba.getchannel("A"))
    return picture


def _choose(times, signatures, previews, budget):
    # Reserve the opening and the last distinct ending. Prefer changes of scene
    # in the gaps, using elapsed time to spread samples within similar scenes.
    chosen = [0]
    seen = {signatures[0]}
    for i in reversed(range(1, len(times))):
        if signatures[i] not in seen:
            chosen.append(i)
            seen.add(signatures[i])
            break

    def distance(i, j):
        a, b = previews[i], previews[j]
        change = sum(abs(x - y) for x, y in zip(a, b, strict=True)) / (255 * len(a))
        return change + abs(times[i] - times[j]) / times[-1]

    while len(chosen) < budget:
        candidates = (i for i, signature in enumerate(signatures) if signature not in seen)
        best = max(candidates, key=lambda i: min(distance(i, j) for j in chosen), default=None)
        if best is None:
            break
        chosen.append(best)
        seen.add(signatures[best])
    return sorted(chosen)


def sample_frames(source: Image.Image, budget: int, *, complementary=False) -> list[Image.Image]:
    """Return detached, metadata-free RGB views in playback order, up to four.

    Animated files require at least two slots even if all frames look alike.
    FrameLimitError signals an input limit. Decoder errors propagate to the
    caller. The caller owns the source and must check each returned view.
    """
    source.seek(0)
    pixels = source.width * source.height
    if not 0 < pixels <= _MAX_PIXELS or budget < 1:
        raise FrameLimitError("Image dimensions or view budget exceeded")
    if not getattr(source, "is_animated", False):
        return [_display(source)]
    if pixels > _MAX_ANIMATION_PIXELS or budget < 2:
        raise FrameLimitError("Animation dimensions or view budget exceeded")

    # GIF n_frames scans the entire file. Walk forward with a limit instead,
    # reserving enough work for one replay to extract full-resolution samples.
    # APNG may start with a separate poster that is never played.
    start = int(bool(source.info.get("default_image"))) if source.format == "PNG" else 0
    size = source.size
    times, signatures, previews = [], [], []
    elapsed = 0
    for index in range(_MAX_FRAMES + 1):
        try:
            source.seek(index)
        except EOFError:
            break
        if index == _MAX_FRAMES or source.size != size or 2 * (index + 1) * pixels > _MAX_DECODE_PIXELS:
            raise FrameLimitError("Animation frame count, canvas or decode budget exceeded")
        if index < start:
            continue
        picture = _display(source)
        duration = max(1, source.info.get("duration") or 100)
        times.append(elapsed + duration / 2)
        elapsed += duration
        signatures.append(hashlib.sha256(picture.tobytes()).digest())
        previews.append(picture.resize((16, 16), Image.Resampling.BOX).tobytes())
    if not times:
        raise OSError("Animation has no playable frames")

    frames = []
    chosen = _choose(times, signatures, previews, min(budget, 4))
    if complementary:
        seen = {signatures[i] for i in chosen}
        unseen = [i for i, signature in enumerate(signatures) if signature not in seen]
        if unseen:
            subset = _choose(*([data[i] for i in unseen] for data in (times, signatures, previews)), len(chosen))
            fresh = [unseen[i] for i in subset]
            chosen = sorted(fresh + chosen[:len(chosen) - len(fresh)])
    for index in chosen:
        source.seek(start + index)
        frames.append(_display(source))
    return frames
