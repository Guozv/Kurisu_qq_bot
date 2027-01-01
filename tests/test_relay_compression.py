"""Compression stays local and cannot change old decisions, scope, or delivery limits."""

import hashlib
import io
from unittest.mock import AsyncMock

import httpx
from PIL import Image
import pytest

from packages.core.media import MediaService, MediaRef, MediaTooLarge, MediaUnavailable
from packages.core.profile_memory import ProfileError
from packages.core.relay_compression import MAX_OUTPUT, MAX_SOURCE, Options, RelayMedia, compress
from packages.core.relay_delivery import _duplicate, _hashes
from test_relay_capture import seg
from test_relay_prescreen_queue import lab as lab, row, capture, pending


def make_image(fmt="PNG", size=(1152, 832), *, alpha=False, frames=1, oriented=False, loop=2):
    stream = io.BytesIO()
    canvas = []
    for k in range(frames):
        fill = ("red", "blue", "lime")[k % 3]
        im = Image.new("RGBA" if alpha else "RGB", size, fill)
        if alpha:
            im.paste((0, 0, 0, 0), (0, 0, size[0] // 4, size[1]))
        canvas.append(im)
    opts = {}
    if frames > 1:
        opts.update(save_all=True, append_images=canvas[1:], duration=[80, 110, 170][:frames])
        if loop is not None:
            opts.update(loop=loop)
    if oriented:
        meta = Image.Exif()
        meta[274] = 6
        meta[270] = "synthetic private metadata"
        opts.update(exif=meta)
    if fmt == "PNG":
        opts.update(compress_level=0)
    canvas[0].save(stream, format=fmt, **opts)
    return stream.getvalue(), "image/" + fmt.lower()


@pytest.mark.parametrize("fmt", ["JPEG", "GIF", "PNG", "WEBP"])
def test_preserves_unaffected_originals_and_never_enlarges(fmt):
    data, mime = make_image(fmt)
    for settings in [Options(), Options(False, 256, 320), Options(max_edge=2048)]:
        encoded, out, meta = compress(data, mime, settings)
        assert encoded == data and out == mime and meta is None
    encoded, out, meta = compress(data, mime, Options(max_edge=576))
    assert meta["original_size"] == [1152, 832] and meta["size"] == [576, 416]
    assert meta["after"] == len(encoded) and meta["before"] == len(data)
    with Image.open(io.BytesIO(encoded)) as result:
        assert result.size == (576, 416) and result.format.lower() == out.split("/")[-1]


def test_target_bytes_preserve_resolution_when_possible_and_remove_exif():
    data, mime = make_image("PNG", (2100, 1800), oriented=True)
    assert MAX_OUTPUT < len(data) < MAX_SOURCE
    encoded, out, info = compress(data, mime, Options())
    assert len(encoded) < MAX_OUTPUT and info["size"] == [1800, 2100]
    assert info["frames"] == 1 and b"synthetic private metadata" not in encoded
    with Image.open(io.BytesIO(encoded)) as result:
        assert result.size == (1800, 2100) and not result.getexif()
    with pytest.raises(MediaTooLarge):
        compress(data, mime, Options(False))


def test_incompressible_input_falls_back_to_scaling_without_cropping():
    image = Image.effect_noise((1536, 1024), 110).convert("RGB")
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    encoded, mime, info = compress(buf.getvalue(), "image/png", Options(target_kib=256))
    assert len(encoded) <= 256 * 1024 and info["size"][0] < 1536
    assert abs(info["size"][0] / info["size"][1] - 1.5) < 0.01
    assert mime in {"image/jpeg", "image/png"}


def test_transparency_and_fixed_size_larger_than_read_cap_fail_closed():
    data, mime = make_image("PNG", alpha=True)
    out, _, meta = compress(data, mime, Options(target_kib=256, max_edge=576))
    with Image.open(io.BytesIO(out)) as im:
        assert im.size == (576, 416) and im.convert("RGBA").getpixel((1, 1))[3] == 0
    with pytest.raises(MediaTooLarge):
        compress(b"x" * (MAX_SOURCE + 1), "image/jpeg", Options())
    with pytest.raises(MediaTooLarge):
        compress(b"x" * (256 * 1024 + 1), "image/png", Options(target_kib=256))


@pytest.mark.parametrize("fmt,loop", [("GIF", 3), ("GIF", None), ("WEBP", 2), ("PNG", 0)])
def test_all_frames_timing_loop_and_colors_are_preserved(fmt, loop):
    data, mime = make_image(fmt, (640, 480), frames=3, loop=loop)
    result, out, meta = compress(data, mime, Options(max_edge=320))
    assert out == mime and meta["frames"] == 3
    with Image.open(io.BytesIO(result)) as im:
        assert im.n_frames == 3 and im.size == (320, 240) and im.info.get("loop") == loop
        for k, channel in enumerate((0, 2, 1)):
            im.seek(k)
            im.load()
            assert im.info["duration"] == [80, 110, 170][k]
            assert im.convert("RGB").getpixel((12, 12))[channel] > 200


async def test_only_relay_can_read_more_than_global_max_with_original_ssrf_guards(lab, monkeypatch):
    data, mime = make_image("PNG", (2048, 1600))
    assert MAX_OUTPUT < len(data) < MAX_SOURCE
    limits = []

    async def get(url, limit):
        limits.append(limit)
        res = httpx.Response(200, content=data, headers={"content-type": mime})
        return await MediaService._download_body(res, limit)

    ref = MediaRef("image", "remote.png", "https://test.example/image.png")
    for cls in [MediaService, RelayMedia]:
        media = cls(lab.settings)
        monkeypatch.setattr(media, "_fetch", get)
        if cls is MediaService:
            with pytest.raises(MediaTooLarge):
                await media._image_bytes(ref, limit=MAX_SOURCE)
        else:
            assert (await media._image_bytes(ref, limit=MAX_SOURCE))[0] == data
            with pytest.raises(MediaTooLarge):
                await media._image_bytes(ref, limit=MAX_OUTPUT)
    assert limits == [MAX_OUTPUT, MAX_SOURCE, MAX_OUTPUT]
    with pytest.raises(MediaUnavailable) as err:
        await RelayMedia(lab.settings)._image_bytes(MediaRef("image", "../local"), limit=MAX_SOURCE)
    assert "标识" in str(err.value)


async def test_real_spool_passes_only_compressed_copy_to_gate_keeps_dedupe(lab):
    data, mime = make_image("PNG", (2048, 1800))
    original = hashlib.sha256(data).hexdigest()
    cap = lab.rt.capture
    cap.media._image_bytes = AsyncMock(return_value=(data, mime))

    async def gate(rt, item, images, lease):
        assert lease() and len(images) == 1
        body = images[next(iter(images))][0]
        assert len(body) <= MAX_OUTPUT and body != data
        return "standalone"

    lab.screen.side_effect = gate
    assert await capture(lab, row(lab)) == "saved"
    cap.media._image_bytes.assert_awaited_once()
    assert cap.media._image_bytes.await_args.kwargs["limit"] == MAX_SOURCE
    cache = lab.rt.cache
    first = cache.list()[0][0]
    assert not pending(lab)
    assert first["source_hashes"] == [original] and first["sha256s"] != [original]
    assert first["compression"][0]["before"] == len(data)
    with cache._db() as conn:
        assert conn.execute("select count(*) from images").fetchone()[0] == 1
    assert data not in cache.path.read_bytes()
    v = lab.rt.items()["items"][0]
    assert "source_hashes" not in v and v["compression"][0]["after"] < MAX_OUTPUT
    assert _duplicate(
        _hashes([first]), _hashes([dict(first, fingerprint="other", sha256s=[original], phashes=[])])
    )
    assert not lab.outbox()


async def test_order_and_original_retained_in_mixed_album(lab):
    small = make_image("PNG", (19, 27))
    large = make_image("PNG", (2400, 1400))
    cap = lab.rt.capture
    cap.media._image_bytes.side_effect = [small, large, small]
    body = row(lab, *(seg("image", file=f"{n}.png") for n in range(3)))
    assert await capture(lab, body) == "saved"
    item = lab.rt.cache.list()[0][0]
    assert [i["index"] for i in item["compression"]] == [2]
    keys = [k for n in item["nodes"] for k in n["images"]]
    assert len(keys) == 3
    for index, key in enumerate(keys):
        data, _ = lab.rt.cache.image(101, key)
        assert data == small[0] if index != 1 else len(data) < MAX_OUTPUT


async def test_compression_admin_validation_idempotency_and_pending_jobs(lab):
    policy = lab.rt.view()["compression"]
    assert policy == dict(enabled=True, target_kib=8192, max_edge=0, rev=0)
    data = dict(
        confirmed=True,
        operation_id="compress_02",
        rev=0,
        settings=dict(enabled=True, target_kib=512, max_edge=960),
    )
    old = lab.db.get_state("relay", lab.rt.key)
    for change in [
        dict(enabled=1),
        dict(target_kib=True),
        dict(target_kib=0),
        dict(target_kib=8193),
        dict(max_edge=100),
        dict(max_edge="1024"),
        dict(max_edge=8193),
        dict(unknown=1),
    ]:
        with pytest.raises(ProfileError):
            lab.rt.action("compression", dict(data, settings={**data["settings"], **change}))
    with pytest.raises(ProfileError):
        lab.rt.action("compression", dict(data, confirmed=False))
    assert lab.db.get_state("relay", lab.rt.key) == old
    first = lab.rt.action("compression", data)
    assert lab.rt.action("compression", data) == first
    assert lab.rt.view()["compression"] == dict(data["settings"], rev=1)
    with pytest.raises(ProfileError) as exc:
        lab.rt.action("compression", dict(data, operation_id="compress_03"))
    assert exc.value.status == 409
    assert lab.db.get_state("relay", lab.rt.key) == dict(old, compression=data["settings"], compression_rev=1)
    assert not lab.outbox()
    lab.restart()
    assert lab.rt.compression_policy() == Options(True, 512, 960)


async def test_settings_do_not_revive_previously_held_items(lab):
    cap = lab.rt.capture
    cap.media._image_bytes.side_effect = MediaTooLarge("limit")
    assert await capture(lab, row(lab)) == "deferred"
    existing = pending(lab)
    assert lab.rt.cache.stats()["prescreen_oversized"] == 1
    for rev, enabled in enumerate((False, True)):
        lab.act("compression", rev=rev, settings=Options(enabled, 1024, 1280).state())
    lab.restart()
    assert not await lab.rt.capture.retry_prescreen()
    assert pending(lab) == existing
    lab.rt.capture.napcat.call.assert_not_awaited()
    assert not lab.outbox()


async def test_disabled_honors_lower_download_bound_and_excludes_whole_item(lab):
    lab.act("compression", rev=0, settings=Options(False).state())
    cap = lab.rt.capture
    cap.media._image_bytes = AsyncMock(return_value=make_image("PNG", (2048, 1800)))
    assert await capture(lab, row(lab)) == "deferred"
    assert cap.media._image_bytes.await_args.kwargs["limit"] == MAX_OUTPUT
    assert lab.rt.cache.stats()["prescreen_oversized"] == 1
    assert not lab.rt.cache.list()[0]
    lab.screen.assert_not_awaited()


def test_animation_decoder_limits_apply_before_resizing(monkeypatch):
    from packages.core import relay_compression

    data, mime = make_image("GIF", (400, 320), frames=3)
    monkeypatch.setattr(relay_compression, "_MAX_FRAMES", 2)
    with pytest.raises(MediaTooLarge):
        compress(data, mime, Options(max_edge=320))
