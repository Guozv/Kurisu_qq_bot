"""Offline V2.5 projection, routing, context and last-mile checks."""

import base64
import io
import json
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from packages.core.profile_memory import ProfileError
from packages.core.relay_delivery import permitted, prepare
from packages.core.relay_stages.materials import _needs_context
from test_relay_art import record, setup_rule
from test_relay_dispatch import qq as qq, segment
from test_relay_retry22 import current_rule, job, lab as lab
from test_relay_two_routes import first, second


def mixed(images):
    return [segment("forward", content=[
        segment("node", name="原发人", uin="45678", content=[segment("text", text="标题和署名")]),
        segment("node", name="摄影师", uin="34567", content=[
            segment("text", text="下周还有吗？"), *images[:1],
        ]),
        segment("node", name="群聊成员", uin="45678", content=[
            segment("text", text="普通聊天"), *images[1:],
        ]),
    ])]


@pytest.mark.parametrize("count", [1, 4])
async def test_mixed_preview_confirm_and_wire_images_only(qq, count):
    originals = []
    for i in range(count):
        stream = io.BytesIO()
        Image.new("RGB", (15, 12), (i * 50, 15, 10)).save(stream, "PNG")
        originals.append(stream.getvalue())
    qq.capture.media._image_bytes = AsyncMock(side_effect=[(img, "image/png") for img in originals])
    images = [segment("image", file=f"original-{i}.png") for i in range(count)]
    iid = await qq.collect(1, body=mixed(images))
    cache = qq.store.cache
    item = cache.get(iid)
    assert cache.save_assessment(iid, "100", first())
    [row] = qq.store.items()["items"]
    assert row["nodes"] == item["nodes"] and row["art_album"] and row["delivery_mode"] == "images_only"
    keys = [key for node in row["nodes"] for key in node["images"]]
    preview = qq.queue(iid)
    [projected] = preview["items"]
    assert projected["kind"] == "image"
    assert projected["delivery_mode"] == preview["delivery_mode"] == "images_only"
    assert projected["nodes"] == [dict(speaker="", text="", images=keys)]
    assert not any(text in str(preview) for text in ("摄影师", "普通聊天", "标题和署名", "下周还有吗"))
    await qq.tick()
    assert qq.calls == [("send_group_msg", dict(group_id=300, message=[
        segment("image", file="base64://" + base64.b64encode(img).decode()) for img in originals
    ]))]
    assert qq.outbox()[0]["status"] == "sent"
    assert cache.get(iid)["nodes"] == item["nodes"]
    with pytest.raises(ProfileError, match="相同或相似"):
        qq.queue(iid)


async def test_fun_forward_remains_anonymous_and_whole(qq):
    iid = await qq.collect(1, body=mixed([segment("image", file="picture.gif")]))
    assert qq.store.cache.save_assessment(iid, "100", first("屎"))
    preview = qq.queue(iid)
    assert preview["delivery_mode"] == "original"
    await qq.tick()
    [(action, params)] = qq.calls
    assert action == "send_group_forward_msg"
    assert [node["data"]["name"] for node in params["messages"]] == ["群友 A", "群友 B", "群友 A"]
    assert [n["data"]["content"][0]["data"]["text"] for n in params["messages"]] == [
        "标题和署名", "下周还有吗？", "普通聊天",
    ]


@pytest.mark.parametrize("change", ["after_preview", "after_enqueue", "legacy", "tamper", "exclude"])
async def test_changed_or_unconfirmed_projection_fails_closed(qq, change):
    iid = await qq.collect(1, body=mixed([segment("image", file="picture.gif")]))
    cache = qq.store.cache
    if change in ("tamper", "exclude"):
        cache.save_assessment(iid, "100", first())
    preview = qq.action("preview", ids=[iid], targets=["300"])
    if change == "after_preview":
        cache.save_assessment(iid, "100", first())
        with pytest.raises(ProfileError):
            qq.action("send", token=preview["token"], confirmed=True)
        assert not qq.outbox()
        return
    qq.action("send", token=preview["token"], confirmed=True)
    [row] = qq.outbox()
    if change == "after_enqueue":
        cache.save_assessment(iid, "100", first())
    elif change == "exclude":
        cache.exclude(iid, True)
    else:
        with qq.db.transaction() as c:
            hashes = json.loads(c.execute("SELECT hashes FROM relay_deliveries").fetchone()[0])
            if change == "legacy":
                hashes.pop("projection")
            else:
                hashes["projection"]["delivery_mode"] = "original"
            c.execute("UPDATE relay_deliveries SET hashes=?", (json.dumps(hashes),))
    assert not permitted(qq.settings, qq.db, cache, row)
    with pytest.raises(ProfileError):
        prepare(qq.settings, qq.db, cache, row)
    await qq.tick()
    assert not qq.calls


@pytest.mark.parametrize("path", ["automatic", "approve", "catchup", "retry"])
async def test_art_rule_paths_preserve_every_original_through_restart(lab, path):
    rule = setup_rule(lab, model="manual" if path == "approve" else "qwen")
    iid = lab.add_item("作品名、署名和一段聊天", img_count=7, historical=path == "catchup")
    async def intake(*args, **kwargs):
        return {iid: first()}, {}, {}
    async def outbound(*args, **kwargs):
        return {iid: second()}, {}, {}
    lab.ai.intake_handler, lab.ai.outbound_handler = intake, outbound
    assert await lab.rt.v2.step_intake()
    if path == "catchup":
        assert lab.rt.catchup_preview(rule["id"])["sample_ids"] == [iid]
        lab.act("catchup_start", rule_id=rule["id"], rule_rev=rule["rev"], target="303")
        assert await lab.rt.v2.step_catchup()
    else:
        if path == "approve":
            [pending] = lab.rt.review_queue()["items"]
            assert pending["item"]["delivery_mode"] == "images_only"
            lab.act("manual_decision", item_id=iid, rule_id=rule["id"], rule_rev=rule["rev"],
                    decision="approve_send", candidate_version=pending["candidate_version"], targets=["303"])
        else:
            assert await lab.rt.v2.step_outbound()
        assert await lab.rt.v2.step_delivery()
    if path == "retry":
        with lab.db.transaction() as c:
            c.execute("UPDATE outbox SET status='failed', last_error='onebot_rejected'")
        lab.now += 1
        assert not await lab.rt.v2.step_delivery()
        assert record(lab, rule, iid)["status"] == "delivery_failed"
        lab.act("queue_action", id=job(lab, iid, "delivery")["id"], op="retry", target="303")
        assert await lab.rt.v2.step_delivery()
        assert len(lab.outbox()) == 2
    lab.restart()
    cache = lab.rt.cache
    row = lab.outbox()[-1]
    assert permitted(lab.settings, lab.db, cache, row)
    keys = cache.get(iid)["nodes"][0]["images"]
    assert len(keys) == 7
    assert prepare(lab.settings, lab.db, cache, row) == ("send_group_msg", dict(group_id=303, message=[
        segment("image", file="base64://" + base64.b64encode(cache.image(101, k)[0]).decode())
        for k in keys
    ]))


def test_context_depends_on_structured_confirmation_only():
    item = dict(kind="image", reply_hint=True)
    assessment = dict(category="屎", context_required=False, share_score=99, context_reason="截图自己就能看懂")
    assert not _needs_context(item, assessment)
    assert _needs_context(dict(item, context_required=True), assessment)
    assert _needs_context(item, dict(assessment, context_required=True, share_score=0))
    assert _needs_context(item, dict(assessment, category="文书截图"))


@pytest.mark.parametrize("source", ["none", "owner", "model"])
async def test_only_explicit_dependency_can_fetch_context_and_failure_never_sends(lab, source):
    current_rule(lab, outbound_model="qwen")
    iid = lab.add_item("", kind="image", img_count=1)
    async def intake(*args, **kwargs):
        return {iid: first("屎", context_required=source == "model", context_reason="讨论")}, {}, {}
    lab.ai.intake_handler = intake
    if source == "owner":
        lab.act("feedback", item_id=iid, signal="needs_context")
        assert lab.rt.cache.get(iid)["context_required"]
    else:
        assert await lab.rt.v2.step_intake()
    if source == "none":
        assert not await lab.rt.v2.step_context()
        lab.rt.capture.napcat.call.assert_not_awaited()
        assert await lab.rt.v2.step_outbound()
        assert await lab.rt.v2.step_delivery()
        return
    assert await lab.rt.v2.step_context()
    assert lab.rt.capture.napcat.call.await_count
    [item] = lab.rt.items()["items"]
    assert item["review_status"] == "pending"
    assert item["queue"]["status"] == "missing_context"
    assert "同群关联讨论" in item["review_reason"]
    with pytest.raises(ProfileError):
        lab.act("preview", ids=[iid], targets=["202"])
    assert not lab.outbox()


async def test_real_context_resolution_only_attaches_verified_same_group_replies(lab):
    from test_relay_context import row

    current_rule(lab, outbound_model="qwen")
    iid = lab.add_item("", kind="image", img_count=1)
    item = lab.rt.cache.get(iid)
    at = item["at"]
    lab.rt.capture.napcat.call.return_value = {"messages": [
        row(1, uid=1024, group_id=101, time=at, parts=[segment("image", file="x.png")]),
        row(2, "普通聊天", group_id=101, time=at + 1),
        row(3, "跨群内容", reply=1, group_id=102, time=at + 2),
        row(4, "队友小白看懂了", reply=1, group_id=101, time=at + 3),
    ]}

    async def intake(*args, **kwargs):
        return {iid: first("屎", context_required=True, context_reason="需核实截图出处")}, {}, {}

    lab.ai.intake_handler = intake
    assert await lab.rt.v2.step_intake()
    lab.rt.capture.napcat.call.assert_not_awaited()
    assert await lab.rt.v2.step_context()
    assert lab.rt.cache.get(iid)["context"]["after"] == [{"speaker": "群友 B", "text": "某群友看懂了"}]
    assert await lab.rt.v2.step_outbound()
    assert await lab.rt.v2.step_delivery()
    [out] = lab.outbox()
    action, params = prepare(lab.settings, lab.db, lab.rt.cache, out)
    assert action == "send_group_forward_msg"
    assert len(params["messages"]) == 2
    assert params["messages"][1]["data"]["content"] == [segment("text", text="某群友看懂了")]
    lab.rt.cache.recall(101, 4)
    assert not permitted(lab.settings, lab.db, lab.rt.cache, out)


async def test_reaction_is_archived_even_with_high_score_and_old_queue_status(lab):
    current_rule(lab, outbound_model="qwen")
    iid = lab.add_item("", kind="image", img_count=1)

    async def intake(*args, **kwargs):
        result = first("", is_reaction=True, review_status="skipped", share_score=97)
        result["samples"] = {"reaction_check": "confirmed"}
        return {iid: result}, {}, {}

    lab.ai.intake_handler = intake
    assert await lab.rt.v2.step_intake()
    assert job(lab, iid)["status"] == "archived"
    with lab.rt.cache._db(write=True) as c:
        c.execute("UPDATE relay_evaluation_jobs SET status='category_mismatch' WHERE item_id=?", (iid,))
    [archived] = lab.rt.items(archived_only=True)["items"]
    assert archived["queue"]["status"] == "archived"
    assert "归档" in archived["queue"]["skip_reason"]
    assert lab.rt.queue_view(status="archived")["items"][0]["item_id"] == iid
    assert not lab.rt.items()["items"] and not lab.outbox()


@pytest.mark.parametrize("case", ["disabled", "forward"])
async def test_unsupported_context_remains_pending_without_expanding_chat(lab, case):
    rule = current_rule(lab, outbound_model="qwen")
    if case == "disabled":
        lab.act("rule", rule=dict(rule, context_enabled=False))
    setup_rule(lab)
    iid = lab.add_item("", kind="image" if case == "disabled" else "forward", img_count=1)

    async def intake(*args, **kwargs):
        return {iid: first("屎", context_required=True)}, {}, {}

    lab.ai.intake_handler = intake
    assert await lab.rt.v2.step_intake()
    assert not await lab.rt.v2.step_context()
    lab.rt.capture.napcat.call.assert_not_awaited()
    [item] = lab.rt.items(review_status="pending")["items"]
    assert item["id"] == iid
    assert item["queue"]["status"] == "missing_context"
    assert "关联讨论" in item["review_reason"]
    assert lab.rt.queue_view(status="missing_context")["items"][0]["review_status"] == "pending"
    assert not lab.outbox()


async def test_display_correction_cannot_restore_captions_to_art(lab):
    setup_rule(lab)
    iid = lab.add_item("不应出现在预览中", img_count=1, enqueue=False)
    lab.rt.cache.save_assessment(iid, "101", first())
    lab.act("feedback", item_id=iid, signal="wrong_category", corrected_category="屎")
    [item] = lab.rt.items(category="屎")["items"]
    assert item["delivery_mode"] == "images_only"
    preview = lab.act("preview", ids=[iid], targets=["303"])
    assert preview["delivery_mode"] == "images_only" and "不应出现在预览中" not in str(preview)
