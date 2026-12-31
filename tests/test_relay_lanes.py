"""Offline relay selection through the outbox and final QQ payload preparation."""

import base64
import json
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.core.profile_memory import ProfileError
from packages.core.relay_delivery import permitted, prepare
from test_relay_context import row, seg
from test_relay_runtime import lab as lab


@pytest.fixture
def history(lab):
    lab.source()
    history = AsyncMock(return_value={"messages": []})
    lab.runtime.capture.napcat.call = history
    return history


def classify(lab, *categories):
    """Keep the synthetic model's permission checks and choose a known category per call."""
    original = lab.models.pick
    answers = iter(categories)
    lanes = []

    async def pick(model, groups, standard, vision, allowed, *, lane, compare=None, image_ocr=True):
        lab.runtime.capture.napcat.call.assert_not_awaited()
        result = await original(model, groups, standard, vision, allowed, lane=lane, compare=compare)
        lanes.append(lane)
        category = next(answers)
        reason = {"插画": "插画", "上下文截图": "需要上下文", "合并转发": "神回复"}[category]
        return dict(result, category=category, reason=reason)

    lab.models.pick = pick
    return lanes


def screenshot(lab, history):
    lab.mid = 9
    key = lab.add("", image=True)
    history.return_value = {
        "messages": [
            row(9, "看看这张截图", uid=1024, group_id=101, time=lab.now - 1),
            row(10, parts=[seg("image", file="x.png")], uid=1024, group_id=101, time=lab.now),
            row(11, "测试群友这次猜对了", reply=10, group_id=101, time=lab.now + 1),
        ]
    }
    lab.mid = 11  # The next synthetic message must not reuse the reply's ID.
    return key


async def test_lanes_route_to_separate_destinations_and_art_only_sees_images(lab, history):
    groups = lab.db.get_state("admin_workspace", "800:groups")
    groups["items"].append(dict(id="303", name="插画群"))
    lab.db.set_state("admin_workspace", "800:groups", groups)
    lab.db.set_state("access", "groups", [202, 303])
    lab.live(lane="fun", kinds=["forward"])
    lab.rule(enabled=True, lane="art", name="插画", targets=["303"])
    chat = lab.add("有反转的故事")
    picture = lab.add("", image=True)
    lanes = classify(lab, "合并转发", "插画")
    await lab.tick(60)
    await lab.tick()
    assert lanes == ["fun", "art"]
    assert [c[1] for c in lab.models.calls] == [((chat,),), ((picture,),)]
    assert [(r["target_id"], json.loads(r["ids"])) for r in lab.outbox()] == [
        (202, [chat]),
        (303, [picture]),
    ]
    history.assert_not_awaited()


async def test_legacy_rule_defaults_to_fun_and_art_requires_image_consent(lab, history):
    lab.source(images=False)
    with pytest.raises(ProfileError):
        lab.rule(lane="art")
    rule = lab.live()
    cfg = lab.db.get_state("relay", lab.runtime.key)
    del cfg["rules"][rule["id"]]["lane"]
    lab.db.set_state("relay", lab.runtime.key, cfg)
    chat = lab.add("有反转的故事")
    lanes = classify(lab, "合并转发")
    await lab.tick(60)
    assert lanes == ["fun"]
    assert json.loads(lab.outbox()[0]["ids"]) == [chat]
    history.assert_not_awaited()


@pytest.mark.parametrize("lane,category", [("fun", "插画"), ("art", "上下文截图")])
async def test_incompatible_model_verdict_cannot_cross_lanes(lab, history, lane, category):
    lab.live(lane=lane)
    screenshot(lab, history)
    lanes = classify(lab, category)
    await lab.tick(60)
    assert lanes == [lane]
    assert not lab.outbox()
    history.assert_not_awaited()


@pytest.mark.parametrize(
    "first,second",
    [("插画", "插画"), ("上下文截图", "上下文截图"), ("插画", "上下文截图"), ("上下文截图", "插画")],
)
async def test_blind_pair_keeps_independent_verdicts_and_context(lab, history, first, second):
    lab.action("blind_start")
    key = screenshot(lab, history)
    lanes = classify(lab, first, second)
    await lab.tick(31)
    assert lanes == ["blind", "blind"]
    current = lab.runtime.view()["blind"]["current"]
    sides = [current["a"], current["b"]]
    assert sorted(side["category"] for side in sides) == sorted(
        "涩图" if name == "插画" else "屎" for name in (first, second)
    )
    for side in sides:
        assert side["ids"] == [key]
        [item] = side["items"]
        assert item["id"] == key
        assert bool(item.get("context")) == side["context_required"] == (side["category"] == "屎")
    assert history.await_count == (2 if "上下文截图" in (first, second) else 0)
    assert not lab.outbox()


@pytest.mark.parametrize("score", [50, 90])
async def test_history_only_after_selection_and_no_bare_screenshot_fallback(lab, history, score):
    lab.live(lane="fun", threshold=75)
    key = lab.add("", image=True)
    lab.models.score = score
    lanes = classify(lab, "上下文截图")
    await lab.tick(59)
    history.assert_not_awaited()
    assert not lanes
    await lab.tick(1)
    assert lanes == ["fun"]
    assert bool(history.await_count) == (score >= 75)
    assert not lab.outbox()
    if score >= 75:
        with pytest.raises(ProfileError):
            lab.action("preview", ids=[key], targets=["202"])


async def test_recalled_reply_cannot_be_restored_from_stale_history(lab, history):
    lab.live(lane="fun")
    key = screenshot(lab, history)
    classify(lab, "上下文截图")
    lab.runtime.cache.recall(101, 11)
    await lab.tick(60)
    assert history.await_count and not lab.outbox()
    assert not lab.runtime.cache.get(key).get("context")


async def test_pick_preview_binds_the_selected_image_and_context(lab, history):
    rule = lab.live(lane="fun")
    key = screenshot(lab, history)
    classify(lab, "上下文截图")
    lab.action("trial", id=rule["id"], rev=rule["rev"])
    await lab.tick(10)
    assert not lab.outbox()
    [pick] = lab.runtime.view()["picks"]
    assert pick["lane"] == "fun" and pick["category"] == "屎" and pick["context_required"]
    params = dict(targets=["202"], pick_id=pick["id"])
    other = lab.add("", image=True)
    with pytest.raises(ProfileError):
        lab.action("preview", ids=[other], **params)
    preview = lab.action("preview", ids=[key], **params)
    assert preview["items"][0]["context"] == lab.runtime.cache.get(key)["context"]
    lab.runtime.cache.recall(101, 9)
    with pytest.raises(ProfileError):
        lab.action("send", token=preview["token"])
    assert not lab.outbox()


@pytest.mark.parametrize("invalidate", ["expires", "before", "after"])
async def test_anonymous_screenshot_forward_fails_closed_after_context_loss(lab, history, invalidate):
    lab.live(lane="fun")
    key = screenshot(lab, history)
    lanes = classify(lab, "上下文截图")
    await lab.tick(60)
    assert lanes == ["fun"]
    assert history.await_count and all(
        call.args[0] == "get_group_msg_history" for call in history.await_args_list
    )
    cache = lab.runtime.cache
    item = cache.get(key)
    [pick] = lab.runtime.view()["picks"]
    assert item["context"] == dict(
        author="群友 A",
        before=[dict(speaker="群友 A", text="看看这张截图")],
        after=[dict(speaker="群友 B", text="某群友这次猜对了")],
    )
    assert lab.runtime.items()["total"] == 1
    with closing(lab.db.connect()) as conn:
        [outbound] = conn.execute("SELECT * FROM outbox").fetchall()
        snapshot = "\n".join(conn.iterdump())
    assert "看看这张截图" not in snapshot and "这次猜对了" not in snapshot
    args = lab.settings, lab.db, cache, outbound
    assert permitted(*args)
    picture, _ = cache.image(101, item["nodes"][0]["images"][0])
    image = seg("image", file="base64://" + base64.b64encode(picture).decode())
    assert prepare(*args) == (
        "send_group_forward_msg",
        dict(
            group_id=202,
            messages=[
                seg("node", name="群友 A", uin="800", content=[seg("text", text="看看这张截图")]),
                seg("node", name="群友 A", uin="800", content=[image]),
                seg("node", name="群友 B", uin="800", content=[seg("text", text="某群友这次猜对了")]),
            ],
        ),
    )
    if invalidate == "expires":
        lab.now += 1799
        assert cache.get(key)["context"] == item["context"]
        lab.now += 1
    else:
        notice = SimpleNamespace(
            self_id=800,
            group_id=101,
            notice_type="group_recall",
            message_id=9 if invalidate == "before" else 11,
        )
        await lab.runtime.capture.recall(notice)
    assert not cache.get(key).get("context")
    assert not permitted(*args)
    with pytest.raises(ProfileError):
        prepare(*args)
    with pytest.raises(ProfileError):
        lab.action("preview", ids=[key], targets=["202"])
    with pytest.raises(ProfileError):
        lab.action("preview", ids=[key], targets=["202"], pick_id=pick["id"])


async def test_context_applies_rule_filters_and_does_not_fall_back_to_bare_image(lab, history):
    lab.live(lane="fun", exclude=["201"], blocked=["截图"])
    key = screenshot(lab, history)
    classify(lab, "上下文截图")
    await lab.tick(60)
    assert history.await_count and not lab.outbox()
    assert not lab.runtime.cache.get(key).get("context")


async def test_lost_context_frees_an_unvoted_slot_and_cache_bytes(lab, history):
    lab.action("blind_start")
    key = screenshot(lab, history)
    cache = lab.runtime.cache
    initial = cache.stats()["bytes"]
    classify(lab, "上下文截图", "插画")
    await lab.tick(60)
    current = lab.runtime.view()["blind"]["current"]
    assert current and cache.stats()["bytes"] > initial
    cache.recall(101, 11)
    assert cache.stats()["bytes"] == initial
    assert cache.get(key)["context_required"]
    with pytest.raises(ProfileError):
        lab.action("vote", id=current["id"], vote="a")
    lab.runtime.cleanup()
    assert lab.runtime.view()["blind"]["ready"] == 0
