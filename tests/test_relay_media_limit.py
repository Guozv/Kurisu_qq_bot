"""Protocol size limits, in contrast to temporary missing media, are terminal."""

import httpx
import pytest
from test_relay_capture import picture
from test_relay_prescreen_queue import capture, lab as lab, pending, row

from packages.core.media import MediaService, MediaTooLarge, MediaUnavailable
from packages.core.relay_cache import TTL


@pytest.mark.parametrize("remove", ["expire", "recall", "clear"])
async def test_known_size_limit_retains_job_without_retry_or_model_call(lab, remove):
    msg = row(lab)
    assert await capture(lab, msg, _defer=True, historical=True) == "deferred"
    cache = lab.rt.cache
    with cache._db(write=True) as c:
        c.execute("UPDATE relay_prescreen_queue SET attempts=53, first_seen=0, reaction_seen=1")
        c.execute("INSERT INTO relay_prescreen_retry VALUES('101','75','media_failed',6)")
    cap = lab.rt.capture
    cap.napcat.call.return_value = msg
    cap.media._image_bytes.side_effect = MediaTooLarge("limit")
    assert await cap.retry_prescreen()
    (entry,) = pending(lab)
    assert entry["attempts"] == 53 and entry["first_seen"] == 0 and entry["reaction_seen"] == 1
    assert entry["due"] == msg["time"] + TTL and entry["historical"]
    assert cache.stats()["prescreen_oversized"] == 1
    assert cache.stats()["prescreen_pending"] == cache.stats()["prescreen_media_failed"] == 0
    lab.restart()
    lab.now += 3600
    assert not await lab.rt.capture.retry_prescreen()
    lab.rt.capture.napcat.call.assert_not_awaited()
    lab.screen.assert_not_awaited()
    assert not lab.outbox()
    cache = lab.rt.cache
    if remove == "expire":
        lab.now += TTL
        cache.prune()
    elif remove == "recall":
        cache.recall(101, 75)
    else:
        cache.clear(101)
    assert not pending(lab)
    assert cache.stats()["prescreen_oversized"] == 0


async def test_mixed_archive_no_partial_save_and_next_item_works(lab):
    from test_relay_capture import seg

    two = row(lab, seg("image", file="one.png"), seg("image", file="two.gif"))
    lab.rt.capture.media._image_bytes.side_effect = [picture("PNG"), MediaTooLarge("limit"), picture()]
    assert await capture(lab, two) == "deferred"
    assert lab.rt.cache.list()[1] == 0
    assert await capture(lab, row(lab, mid=76)) == "saved"
    lab.screen.assert_awaited_once()
    assert lab.rt.cache.list()[1] == 1 and lab.rt.cache.stats()["prescreen_oversized"] == 1


@pytest.mark.parametrize("length", ["11147762", None])
async def test_media_overflow_is_typed_with_or_without_length(length):
    response = httpx.Response(200, content=b"123456789", headers={"Content-Length": length} if length else {})
    if length is None:
        del response.headers["Content-Length"]
    with pytest.raises(MediaTooLarge):
        await MediaService._download_body(response, 8)
    with pytest.raises(MediaUnavailable) as exc:
        await MediaService._download_body(httpx.Response(404, content=b""), 8)
    assert not isinstance(exc.value, MediaTooLarge)
    assert (await MediaService._download_body(httpx.Response(200, content=b"12345678"), 8))[0] == b"12345678"
