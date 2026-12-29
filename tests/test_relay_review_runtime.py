"""Private library review through the real tick loop, with synthetic model replies."""

from unittest.mock import AsyncMock

import pytest

from packages.core.relay_ai import RelayAIError
from packages.core.relay_cache import TTL
from test_relay_runtime import lab as lab


@pytest.fixture
def review(lab):
    async def score(rows, allowed, *, image_ocr):
        assert allowed()
        return {
            row["id"]: dict(status="scored", at=lab.now, views=1, score=42, category="梗图", reason="冷幽默")
            for row in rows
        }, {}

    lab.models.review = AsyncMock(side_effect=score)
    return lab.models.review


def ratings(lab):
    return {r["id"]: r["review"] for r in lab.runtime.items()["items"] if "review" in r}


async def test_history_waits_after_collection_and_survives_restart(lab, review):
    lab.source()
    lab.live()
    lab.add("即将过期", historical=True, age=TTL - 3)
    keys = {lab.add(f"历史素材{i}", historical=True, age=600 + i) for i in range(6)}
    await lab.tick(4)
    review.assert_not_awaited()
    await lab.tick(1)
    review.assert_awaited_once()
    first = ratings(lab)
    assert 1 <= len(first) <= 4
    assert first.keys() < keys
    await lab.runtime.capture.close()
    lab.restart()
    assert ratings(lab) == first
    for _ in range(6):
        await lab.tick(60)
    sent = []
    for call in review.await_args_list:
        rows = call.args[0]
        assert 1 <= len(rows) <= 4
        sent.extend(r["id"] for r in rows)
    assert sorted(sent) == sorted(keys)
    assert ratings(lab).keys() == keys
    assert all(r["score"] == 42 for r in ratings(lab).values())
    await lab.tick(TTL)
    assert lab.runtime.items()["total"] == 0
    assert not lab.models.calls and not lab.outbox()


@pytest.mark.parametrize("mode", ["unelected", "blind", "gpt", "disabled", "revoked"])
async def test_review_requires_election_and_active_authorization(lab, review, mode):
    lab.source()
    lab.add("历史记录", historical=True)
    lab.add("", historical=True, image=True)
    if mode == "blind":
        lab.action("blind_start")
    elif mode != "unelected":
        lab.live(model="gpt" if mode == "gpt" else "qwen")
        if mode == "disabled":
            lab.source(enabled=False)
        elif mode == "revoked":
            lab.source(models=False, images=False)
    await lab.tick(60)
    review.assert_not_awaited()
    assert not ratings(lab) and not lab.outbox()


@pytest.mark.parametrize("images,vision", [(False, True), (True, False), (True, True)])
async def test_filter_each_item_before_review(lab, review, images, vision):
    lab.models.vision = vision
    lab.source(images=images)
    lab.live()
    excluded = lab.add("", historical=True, image=True)
    lab.action("exclude", ids=[excluded], excluded=True)
    blocked = lab.add("", historical=True, image=True, uid="1025")
    lab.blacklist.add(1025, 101)
    text = lab.add("纯文字", historical=True)
    image = lab.add("", historical=True, image=True)
    mixed = lab.add("含图记录", historical=True, image=True, kind="forward")
    expected = {text, image, mixed} if images and vision else {text}
    for _ in range(3):
        await lab.tick(60)
    assert {r["id"] for call in review.await_args_list for r in call.args[0]} == expected
    records = ratings(lab)
    if images and vision:
        assert records.pop(blocked)["status"] == "unavailable"
    assert records.keys() == expected
    assert all(r["status"] == "scored" for r in records.values())
    assert not lab.outbox()


@pytest.mark.parametrize("rules,expected", [((), True), ((False,), False), ((False, True), True)])
async def test_ocr_depends_on_enabled_rules_only(lab, review, rules, expected):
    lab.source()
    cfg = lab.db.get_state("relay", lab.runtime.key)
    cfg["blind"] = dict(model="qwen")
    lab.db.set_state("relay", lab.runtime.key, cfg)
    lab.rule(enabled=False, image_ocr=not expected)
    for value in rules:
        lab.rule(enabled=True, image_ocr=value)
    lab.add("", historical=True, image=True)
    await lab.tick(60)
    review.assert_awaited_once()
    assert review.await_args.kwargs["image_ocr"] is expected
    assert not lab.outbox()


@pytest.mark.parametrize("change", ["revoke", "exclude", "blacklist"])
async def test_inflight_change_discards_result(lab, review, change):
    lab.source()
    lab.live()
    key = lab.add("", historical=True, image=True)
    score = review.side_effect
    checks = []

    async def revoke(rows, allowed, *, image_ocr):
        result = await score(rows, allowed, image_ocr=image_ocr)
        if change == "revoke":
            lab.source(images=False)
        elif change == "exclude":
            lab.action("exclude", ids=[key], excluded=True)
        else:
            lab.blacklist.add(1024, 101)
        checks.append(allowed())
        return result

    review.side_effect = revoke
    await lab.tick(60)
    assert checks == [False]
    assert not ratings(lab) and not lab.outbox()


async def test_partial_result_keeps_missing_id_pending(lab, review):
    lab.source()
    lab.live()
    keys = {lab.add(str(i), historical=True) for i in range(2)}
    score = review.side_effect

    async def partial(rows, allowed, *, image_ocr):
        return await score(rows[:1], allowed, image_ocr=image_ocr)

    review.side_effect = partial
    await lab.tick(60)
    assert len(review.await_args.args[0]) == 2
    assert len(ratings(lab)) == 1
    pending = keys - ratings(lab).keys()
    review.side_effect = score
    await lab.tick(60)
    assert {row["id"] for row in review.await_args.args[0]} == pending
    assert ratings(lab).keys() == keys
    assert not lab.outbox()


async def test_unavailable_review_retries_after_delay(lab, review):
    lab.source()
    lab.live()
    key = lab.add("", historical=True, image=True)
    score = review.side_effect
    review.side_effect = None
    review.return_value = {}, {key: "media"}
    await lab.tick(60)
    assert ratings(lab)[key]["status"] == "unavailable"
    await lab.runtime.capture.close()
    lab.restart()
    review.side_effect = score
    await lab.tick(599)
    review.assert_awaited_once()
    await lab.tick(1)
    assert review.await_count == 2
    assert ratings(lab)[key]["status"] == "scored"
    assert not lab.outbox()


async def test_busy_model_defers_without_consuming_item(lab, review):
    lab.source()
    lab.live()
    key = lab.add("待审阅", historical=True)
    score = review.side_effect
    review.side_effect = RelayAIError("模型繁忙", deferred=True, retry_at=lab.now + 90)
    await lab.tick(60)
    review.assert_awaited_once()
    review.side_effect = score
    await lab.tick(29)
    review.assert_awaited_once()
    assert not ratings(lab)
    await lab.tick(1)
    assert review.await_count == 2
    assert ratings(lab)[key]["status"] == "scored"
    assert not lab.outbox()


async def test_automatic_screening_takes_priority_over_history(lab, review):
    lab.source()
    lab.live()
    lab.models.score = 10
    history = lab.add("待审阅的历史", historical=True)
    live = lab.add("实时素材")
    await lab.tick(60)
    assert lab.models.calls[0][1] == ((live,),)
    review.assert_not_awaited()
    await lab.tick(60)
    assert history in ratings(lab)
    assert len(lab.models.calls) == 1 and not lab.outbox()
