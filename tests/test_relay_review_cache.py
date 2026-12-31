"""Offline checks for private, short-lived owner ratings."""

import json
from contextlib import closing

import pytest

from packages.core import relay_cache
from packages.core.relay_cache import RelayCache, TTL
from test_admin_management import client, env as env, login
from test_admin_workspace import directory
from test_relay_admin import operation
from test_relay_runtime import lab as lab


def review(score=80, **changes):
    values = dict(
        score=score, category="原生记录", reason="视觉反差", at=1_800_000_000, views=1, status="scored"
    )
    return values | changes


async def test_read_only_admin_library_filter_sort_and_pagination(env):
    directory(env)
    relay = env.router.relay
    cache = relay.cache
    relay.action(
        "source", operation(gid="103", rev=0, enabled=True, models=False, images=False, confirmed=True)
    )
    url = "/api/workspace/relay/items"
    now = cache.clock()
    async with client(env) as c:
        assert (await c.get(url + "?sort=score_desc")).status_code == 401
        await login(c)
        assert (await c.get(url)).json() == {"total": 0, "reviewed": 0, "items": []}
        for mid, score in enumerate((None, None, 0, 100, 100, 90, 99)):
            item = dict(
                gid="101" if mid == 6 else "103",
                mid=str(mid),
                kind="image" if mid == 5 else "forward",
                at=now - mid,
                nodes=[dict(text="测试" if mid < 4 else "其他", images=[])],
            )
            assert cache.save(item, {}, lambda: True) == "saved"
            if mid:
                snapshot = cache.list(item["gid"], query=str(mid))[0][0]
                assert cache.save_review(
                    snapshot,
                    review(
                        score,
                        category="插画" if mid == 5 else "原生记录",
                        status="scored" if score is not None else "unavailable",
                    ),
                    lambda: True,
                )
        recent = (await c.get(url)).json()
        assert (recent["total"], recent["reviewed"]) == (6, 4)
        assert [i["mid"] for i in recent["items"]] == list("012345")
        assert "review" not in recent["items"][0]
        assert recent["items"][1]["review"]["status"] == "unavailable"
        assert recent["items"][2]["review"] == review(0)
        for sort, expected in [("score_desc", "345201"), ("score_asc", "253401")]:
            pages = []
            for offset in (0, 2, 4):
                page = (await c.get(url, params=dict(sort=sort, offset=offset, limit=2))).json()
                assert (page["total"], page["reviewed"]) == (6, 4)
                pages.extend(item["mid"] for item in page["items"])
            assert pages == list(expected)
        filtered = (await c.get(url, params=dict(kind="forward", gid="103", query="测试"))).json()
        assert (filtered["total"], filtered["reviewed"]) == (4, 2)
        art = (await c.get(url, params=dict(category="插画"))).json()
        assert (art["total"], art["reviewed"]) == (1, 1)
        assert art["items"][0]["mid"] == "5"
        forwards = (await c.get(url, params=dict(category="原生记录", sort="score_desc", limit=1))).json()
        assert (forwards["total"], forwards["reviewed"]) == (4, 3)
        assert forwards["items"][0]["mid"] == "3"
        assert (await c.get(url + "?sort=invalid")).status_code == 422
        assert (await c.get(url + "?gid=101")).status_code == 403


async def test_private_review_never_changes_bot_inputs_or_main_database(lab):
    lab.source()
    lab.live()
    key = lab.add("群聊段子")
    cache = lab.runtime.cache
    item = cache.get(key)
    assert cache.save_review(item, review(), lambda: True)
    assert cache.get(key) == item
    assert cache.list() == ([item], 1)
    assert lab.runtime.items()["items"] == [
        dict(item, review=review(), display_category="屎", review_status="", review_reason="", delivery_mode="original")
    ]
    other = RelayCache(lab.settings.model_copy(update={"owner_qq": 901}), clock=lambda: lab.now)
    assert other.review_items(["101"]) == ([item], 1, 0)
    assert not lab.models.calls and not lab.outbox()
    with closing(lab.db.connect()) as c:
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='reviews'").fetchone()
        assert not c.execute("SELECT 1 FROM relay_decisions").fetchone()


async def test_recheck_permissions_snapshot_and_exclusion(lab):
    lab.source()
    cache = lab.runtime.cache
    key = lab.add("测试")
    item = cache.get(key)
    for stale in [dict(item, gid="202"), dict(item, mid="999"), dict(item, nodes=[])]:
        assert not cache.save_review(stale, review(), lambda: True)
    assert not cache.save_review(item, review(), lambda: False)
    answers = iter([True, False])
    assert not cache.save_review(item, review(), lambda: next(answers))
    assert not lab.runtime.items()["reviewed"]
    assert cache.exclude(key, True)
    assert not cache.save_review(item, review(), lambda: True, review_excluded=True)
    excluded = cache.get(key)
    assert not cache.save_review(excluded, review(), lambda: True)
    assert cache.save_review(excluded, review(None, status="excluded"), lambda: True)
    assert lab.runtime.items()["reviewed"] == 0
    assert cache.save_review(excluded, review(), lambda: True, review_excluded=True)
    assert cache.get(key)["excluded"] and lab.runtime.items()["reviewed"] == 1
    assert cache.delete(key)
    assert not cache.save_review(excluded, review(), lambda: True, review_excluded=True)


async def test_review_shape_and_budget(lab, monkeypatch):
    lab.source()
    cache = lab.runtime.cache
    item = cache.get(lab.add("测试"))
    for invalid in (
        review(-1),
        review(101),
        review(False),
        review(None),
        review(views=6),
        review(at=float("nan")),
        review(status="unavailable"),
        review(reason="过长" * 10),
        review(raw="不应保存"),
    ):
        assert not cache.save_review(item, invalid, lambda: True)
    initial = cache.stats()["bytes"]
    monkeypatch.setattr(relay_cache, "MAX_BYTES", initial)
    assert not cache.save_review(item, review(), lambda: True)
    assert cache.get(item["id"]) == item
    assert cache.stats()["bytes"] == initial
    monkeypatch.setattr(relay_cache, "MAX_BYTES", initial + 1000)
    for result in (review(0), review(100, reason="需要上下文", views=5)):
        assert cache.save_review(item, result, lambda: True)
        size = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())
        assert cache.stats()["bytes"] == initial + size
        with cache._db() as c:
            assert c.execute("SELECT bytes FROM usage").fetchone()[0] == initial + size


@pytest.mark.parametrize("remove", ["delete", "clear", "recall", "expire", "prune"])
async def test_reviews_disappear_with_original_material(lab, monkeypatch, remove):
    lab.source()
    cache = lab.runtime.cache
    key = lab.add("测试")
    item = cache.get(key)
    assert cache.save_review(item, review(), lambda: True)
    if remove == "delete":
        assert cache.delete(key)
    elif remove == "clear":
        assert cache.clear(item["gid"])
    elif remove == "recall":
        cache.recall(item["gid"], item["mid"])
    elif remove == "expire":
        lab.now += TTL
        assert cache.review_items(["101"]) == ([], 0, 0)
        assert not cache.save_review(item, review(), lambda: True)
        cache.prune()
    else:
        monkeypatch.setattr(relay_cache, "MAX_BYTES", cache.stats()["bytes"] - 1)
        cache.prune()
    with cache._db() as c:
        assert not c.execute("SELECT 1 FROM reviews").fetchone()
        assert c.execute("SELECT bytes FROM usage").fetchone()[0] == 0


async def test_pending_reviews_age_order_image_permissions_and_retry(lab):
    lab.source()
    cache = lab.runtime.cache
    retry = lab.add("重试", age=80)
    scored = lab.add("已评", age=70)
    excluded = lab.add("已排除", age=60)
    historical = lab.add("历史", age=50, historical=True)
    image = lab.add("", age=40, image=True)
    mixed = lab.add("图文记录", age=30, image=True, kind="forward")
    text = lab.add("新记录", age=20)
    lab.add("不支持的类型", kind="text")
    assert cache.save_review(cache.get(retry), review(None, status="unavailable", at=lab.now), lambda: True)
    assert cache.save_review(cache.get(scored), review(0), lambda: True)
    assert cache.exclude(excluded, True)
    incomplete = dict(cache.get(text), mid="1000", incomplete=True)
    assert cache.save(incomplete, {}, lambda: True) == "saved"
    assert cache.save(dict(incomplete, gid="202", incomplete=False), {}, lambda: True) == "saved"
    lab.now += 1
    newest = lab.add("尚未沉淀")

    def pending(images=True, before=lab.now - 1, retry_before=lab.now - 1, limit=16):
        return cache.pending_reviews(
            101, images=images, before=before, retry_before=retry_before, limit=limit
        )

    assert pending() == [cache.get(k) for k in (historical, image, mixed, text, retry)]
    assert pending(limit=2) == [cache.get(historical), cache.get(image)]
    assert pending(images=False) == [cache.get(k) for k in (historical, text, retry)]
    assert pending(images=False, before=lab.now, retry_before=lab.now - 2) == [
        cache.get(k) for k in (historical, text, newest)
    ]
    assert not pending(before=lab.now - 2)
    assert cache.save_review(cache.get(excluded), review(None, status="excluded"), lambda: True)
    assert cache.exclude(excluded, False)
    assert pending(limit=1) == [cache.get(excluded)]
    lab.now += TTL
    assert not pending(before=lab.now)
