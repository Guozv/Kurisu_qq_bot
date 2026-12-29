"""Synthetic images only. No model, OCR or network calls."""

import io

import pytest
from PIL import GifImagePlugin, Image, features

from packages.core import relay_frames
from packages.core.relay_frames import FrameLimitError, sample_frames


def _animation(colors, fmt="GIF", **kwargs):
    images = [Image.new("RGBA", (16, 16), color) for color in colors]
    buf = io.BytesIO()
    images[0].save(buf, fmt, save_all=True, append_images=images[1:], duration=100, **kwargs)
    return Image.open(buf)


def _colors(frames):
    assert all(frame.mode == "RGB" and not frame.info for frame in frames)
    return [frame.getpixel((0, 0)) for frame in frames]


@pytest.mark.parametrize("budget", [2, 3, 4, 8])
def test_gif_keeps_opening_turn_and_ending_in_order(budget):
    colors = [(n, 0, 0) for n in range(1, 10)]
    colors[3] = (255, 255, 255)
    with _animation(colors, comment=b"private") as image:
        frames = sample_frames(image, budget)
    actual = _colors(frames)
    assert actual[0] == colors[0] and actual[-1] == colors[-1]
    assert len(actual) == min(budget, 4)
    assert actual == sorted(set(actual), key=colors.index)
    if budget >= 3:
        assert colors[3] in actual


def test_repeated_loop_does_not_waste_view_budget():
    with _animation(["red", "lime", "red", "blue", "red"]) as image:
        frames = sample_frames(image, 3)
    assert _colors(frames) == [(255, 0, 0), (0, 255, 0), (0, 0, 255)]


def test_transparent_gif_restores_background_between_partial_frames():
    images = [Image.new("RGBA", (8, 8), (255, 0, 0, 0)) for _ in range(3)]
    for index, image in enumerate(images):
        image.putpixel((index, 0), (0, 0, 255, 255))
    buf = io.BytesIO()
    images[0].save(buf, "GIF", save_all=True, append_images=images[1:], disposal=2)
    with Image.open(buf) as image:
        frames = sample_frames(image, 3)
    assert len(frames) == 3
    for index, picture in enumerate(frames):
        expected = Image.new("RGB", (8, 8), "white")
        expected.putpixel((index, 0), (0, 0, 255))
        assert picture == expected


def test_static_exif_rotation_alpha_and_metadata():
    image = Image.new("RGBA", (2, 1), (4, 7, 9, 0))
    image.putpixel((1, 0), (255, 0, 0, 128))
    image.info["comment"] = "private"
    image.getexif()[274] = 6
    (picture,) = sample_frames(image, 1)
    assert picture.size == (1, 2)
    assert _colors([picture]) == [(255, 255, 255)]
    assert picture.getpixel((0, 1)) == (255, 127, 127)
    assert not picture.getexif()


def test_rotated_jpeg_has_no_cached_exif():
    image = Image.new("RGB", (8, 4), "white")
    exif = image.getexif()
    exif[274] = 6
    exif[270] = "private description"
    buf = io.BytesIO()
    image.save(buf, "JPEG", exif=exif)
    with Image.open(buf) as source:
        (picture,) = sample_frames(source, 1)
    assert picture.size == (4, 8)
    assert not picture.info and not picture.getexif()


def test_apng_poster_and_hidden_rgb_do_not_become_views():
    with _animation(["black", "white", (128, 0, 0, 0), "white"], "PNG", default_image=True) as image:
        assert image.is_animated
        frames = sample_frames(image, 4)
    assert _colors(frames) == [(255, 255, 255)]


@pytest.mark.parametrize("fmt", ["PNG", "WEBP"])
def test_animated_png_and_webp(fmt):
    if fmt == "WEBP" and not features.check("webp"):
        pytest.skip("Pillow built without WebP support")
    with _animation(["red", "lime", "blue"], fmt, lossless=True) as image:
        frames = sample_frames(image, 3)
    assert _colors(frames) == [(255, 0, 0), (0, 255, 0), (0, 0, 255)]


def test_insufficient_budget_fails_closed():
    with _animation(["red", "blue"]) as image, pytest.raises(FrameLimitError):
        sample_frames(image, 1)
    with pytest.raises(FrameLimitError):
        sample_frames(Image.new("RGB", (1, 1)), 0)


def test_pixels_checked_before_render(monkeypatch):
    def unexpected(*args):
        pytest.fail("oversized canvas rendered")

    monkeypatch.setattr(relay_frames, "_display", unexpected)
    monkeypatch.setattr(relay_frames, "_MAX_PIXELS", 256)
    monkeypatch.setattr(relay_frames, "_MAX_ANIMATION_PIXELS", 255)
    with pytest.raises(Image.DecompressionBombError):
        sample_frames(Image.new("RGB", (17, 16)), 4)
    with _animation(["red", "blue"]) as image, pytest.raises(FrameLimitError):
        sample_frames(image, 4)


@pytest.mark.parametrize("limit", ["_MAX_FRAMES", "_MAX_DECODE_PIXELS"])
def test_scan_stops_at_limit_without_enumerating_gif(monkeypatch, limit):
    def unexpected(*args):
        pytest.fail("unbounded frame count requested")

    monkeypatch.setattr(relay_frames, limit, 3 if limit == "_MAX_FRAMES" else 2 * 3 * 16 * 16)
    monkeypatch.setattr(GifImagePlugin.GifImageFile, "n_frames", property(unexpected))
    with _animation(["red", "lime", "blue"]) as image:
        assert len(sample_frames(image, 4)) == 3
    with _animation(["red", "lime", "blue"] * 40) as image:
        with pytest.raises(FrameLimitError):
            sample_frames(image, 4)
        assert image.tell() == 3
