"""Pre-save purpose classification with an in-memory spool and a mock Qwen gateway."""

import base64
import copy
import io
import json
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from PIL import Image

from packages.core import document_text
from packages.core.relay_capture import _StagedImages
from packages.core.relay_precheck import screen
from test_relay_purpose import _gif, _purposes, _reply
from test_relay_request_limits import attach_gateway, parts, picture
from test_relay_retry22 import current_rule, lab as lab, policy


@pytest.fixture
async def staged(lab, monkeypatch):
    current_rule(lab)
    policy(lab, image_ocr=False)
    lab.item = dict(
        gid="101", uid="91827364", mid="87654321", name="名字甲", at=lab.now, reply="", kind="forward",
        nodes=[dict(speaker="f:91827364", text="名字甲问待遇怎么变了", images=["secret-image"])],
        historical=False, incomplete=False,
    )
    lab.images = _StagedImages(io.BytesIO())
    lab.images.add("secret-image", *picture())
    lab.answers, lab.calls, lab.active = [], [], True
    lab.ocr = Mock(return_value="")
    monkeypatch.setattr(document_text, "_ocr", lab.ocr)

    def gateway(request):
        lab.calls.append(json.loads(request.content))
        answer = lab.answers.pop(0)
        if callable(answer):
            answer = answer()
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        return _reply(_purposes(answer))

    attach_gateway(lab, gateway)
    lab.hybrid.identity = (lab.hybrid.local.url, lab.hybrid.local.model)
    lab.hybrid.capabilities["url"] = True
    try:
        yield lab
    finally:
        await lab.hybrid.close()
        lab.images.stream.close()
        lab.rt.cache.image.assert_not_called()
        lab.rt.capture.napcat.call.assert_not_awaited()
        assert not lab.rt.cache.list("101")[0] and not lab.outbox()
        assert not lab.rt.v2.qwen_semaphore.locked()


async def run(lab, *answers):
    lab.answers.extend(answers)
    return await screen(lab.rt, lab.item, lab.images, lambda: lab.active)


def configure(lab, **changes):
    cfg = lab.db.get_state("relay", lab.rt.key)
    cfg["v2"].update(changes)
    lab.db.set_state("relay", lab.rt.key, cfg)


@pytest.mark.parametrize("answers,expected", [
    (("standalone",), "standalone"), (("uncertain",), "disputed"),
    (("reaction", "reaction"), "reaction"), (("reaction", "standalone"), "disputed"),
    (("reaction", "uncertain"), "disputed"),
])
async def test_only_two_blind_reactions_discard(staged, answers, expected):
    src = staged.rt.source(101)
    staged.act("source_text", gid="101", rev=src["rev"], text_rev=src["text_rev"], redact_text=True)
    original = copy.deepcopy(staged.item)
    assert await run(staged, *answers) == expected
    assert staged.item == original
    assert len(staged.calls) == len(answers)
    staged.ocr.assert_not_called()
    for request in staged.calls:
        assert request["model"] == "Qwen-test" and request["max_tokens"] == 128
        assert request["response_format"]["json_schema"]["name"] == "relay_purpose"
        system, user = request["messages"]
        assert system["role"] == "system" and user["role"] == "user"
        payload = user["content"][0]["text"]
        assert all(x not in payload for x in (
            "secret-image", "名字甲", "91827364", "87654321", "score", "owner_preferences",
            "staged", "reaction", "category", "standard", "搞笑优先",
        ))
        assert "问待遇怎么变了" in payload and json.loads(payload)["items"][0]["id"] == "1"
        assert len(parts(request["messages"])) == 1
    if len(answers) == 2:
        first, second = [r["messages"] for r in staged.calls]
        assert first[0] != second[0] and first[1] == second[1]
        assert all("手机" in m[0]["content"] and "panels" in m[0]["content"] for m in (first, second))
    with staged.rt.cache._db() as c:
        row = c.execute(
            "SELECT requests,failures,preview_images,input_tokens,output_tokens FROM relay_model_usage "
            "WHERE model='qwen' AND stage='precheck'"
        ).fetchone()
        n = len(answers)
        assert tuple(row) == (n, 0, n, 100 * n, 21 * n)


@pytest.mark.parametrize("changes,expected", [
    (dict(enabled=False), "skipped"), (dict(intake_model="gpt"), "skipped"),
    (dict(source_intake_models={"101": "gpt"}), "skipped"),
    (dict(source_intake_models={"101": "paused"}), "retry"),
    (dict(paused=True), "retry"), (dict(intake_paused=True), "retry"), (dict(history_paused=True), "retry"),
])
async def test_no_external_call_while_paused_or_using_another_model(staged, changes, expected):
    staged.item["historical"] = True
    configure(staged, **changes)
    staged.rt.ai._vision = None
    assert await run(staged) == expected
    assert not staged.calls


@pytest.mark.parametrize("cause", ["images", "models", "disabled", "revoked", "privacy", "unreadable"])
async def test_permanent_rejection_never_transmits(staged, cause):
    if cause in ("images", "models", "disabled"):
        cfg = staged.db.get_state("relay", staged.rt.key)
        cfg["sources"]["101"]["enabled" if cause == "disabled" else cause] = False
        staged.db.set_state("relay", staged.rt.key, cfg)
    elif cause == "revoked":
        staged.active = False
    elif cause == "privacy":
        policy(staged, image_ocr=True)
        staged.ocr.return_value = "登录密码"
    else:
        staged.images.stream.truncate(0)
    assert await run(staged) == "skipped"
    assert not staged.calls


@pytest.mark.parametrize("cause", ["foreground", "busy", "cooldown", "offline", "vision", "outbound", "slot"])
async def test_busy_resources_defer_without_charging(staged, cause):
    pipe, ai = staged.rt.v2, staged.rt.ai
    if cause == "foreground":
        ai.metrics.foreground = 1
    elif cause == "busy":
        staged.hybrid.active = 1
    elif cause == "cooldown":
        staged.hybrid.circuits["relay"] = (3, staged.hybrid.clock() + 30)
    elif cause == "offline":
        pipe._qwen_offline_until = staged.now + 30
    elif cause == "vision":
        ai._vision = None
        staged.rt.next_probe = staged.now + 30
    elif cause == "outbound":
        pipe._outbound_waiting_qwen = 1
    else:
        await pipe.qwen_semaphore.acquire()
    try:
        assert await run(staged) == "retry"
        assert not staged.calls
        with staged.rt.cache._db() as c:
            assert c.execute("SELECT count(*) FROM relay_model_usage").fetchone()[0] == 0
    finally:
        if cause == "slot":
            pipe.qwen_semaphore.release()


async def test_probe_due_then_revalidate_before_call(staged):
    staged.rt.ai._vision = None
    staged.rt._probe = AsyncMock()
    assert await run(staged) == "retry"
    staged.rt._probe.assert_awaited_once()
    assert not staged.calls


@pytest.mark.parametrize("first", [True, False])
async def test_revoked_during_either_vote(staged, first):
    def revoke():
        staged.active = False
        return "reaction"

    assert await run(staged, *([revoke] if first else ["reaction", revoke])) == "skipped"
    assert len(staged.calls) == (1 if first else 2)


async def test_ocr_change_invalidates_prepared_views(staged):
    def tighten():
        policy(staged, image_ocr=True)
        return "reaction"

    assert await run(staged, tighten) == "retry"
    assert len(staged.calls) == 1


@pytest.mark.parametrize("failure", [
    httpx.ReadTimeout("mock"), httpx.ConnectError("mock"), _reply("broken"),
    _reply('{"items":[{"id":"2","purpose":"reaction"}]}'), _reply('{"items":[]}'),
])
async def test_second_failure_cannot_become_a_discard(staged, failure):
    assert await run(staged, "reaction", failure) == "retry"
    assert len(staged.calls) == 2
    with staged.rt.cache._db() as c:
        assert tuple(c.execute("SELECT requests,failures FROM relay_model_usage").fetchone()) == (2, 1)
    if isinstance(failure, httpx.ConnectError):
        assert staged.rt.v2._qwen_offline_until > staged.now
        assert await run(staged) == "retry" and len(staged.calls) == 2


@pytest.mark.parametrize("kind", ["frames", "panels", "album"])
async def test_preserve_view_groups_and_limit(staged, kind):
    if kind == "frames":
        staged.images.add("secret-image", *_gif())
    elif kind == "panels":
        stream = io.BytesIO()
        Image.new("RGB", (300, 1800), "blue").save(stream, "PNG")
        staged.images.add("secret-image", stream.getvalue(), "image/png")
    else:
        for n in range(6):
            staged.item["nodes"][0]["images"].append(f"img-{n}")
            staged.images.add(f"img-{n}", *picture())
    assert await run(staged, "reaction", "standalone") == "disputed"
    messages = staged.calls[0]["messages"]
    assert messages[1] == staged.calls[1]["messages"][1]
    record = json.loads(messages[1]["content"][0]["text"])["items"][0]
    node = record["nodes"][0]
    if kind == "album":
        assert len(parts(messages)) == 5 and node["unsampled"] == 2
        assert record["image_count"] == 7
    else:
        group = node["animation_frames" if kind == "frames" else "panels"][0]
        assert 1 < len(parts(messages)) <= 5 and group == node["images"]


@pytest.mark.parametrize("again", [True, False])
async def test_413_reuses_ocr_and_smaller_approved_views(staged, again):
    policy(staged, image_ocr=True)
    failure = httpx.Response(413)
    result = await run(staged, failure, failure if again else "reaction", "reaction")
    assert result == ("disputed" if again else "reaction")
    staged.ocr.assert_called_once()
    sides = []
    for call in staged.calls:
        data = base64.b64decode(parts(call["messages"])[0].split(",", 1)[1])
        with Image.open(io.BytesIO(data)) as panel:
            sides.append(max(panel.size))
    assert sides == ([640, 256] if again else [640, 256, 256])


async def test_oversize_text_is_not_truncated_or_judged_from_images_alone(staged):
    staged.settings.local_llm_context_tokens = 16384
    staged.item["nodes"][0]["text"] = "一段具体的聊天" * 800
    assert await run(staged) == "disputed"
    assert not staged.calls


async def test_413_after_first_vote_retains_multiple_views(staged):
    staged.images.add("secret-image", *_gif())
    assert await run(staged, "reaction", httpx.Response(413), "standalone") == "disputed"
    assert [len(parts(c["messages"])) for c in staged.calls] == [4, 4, 4]
    assert staged.calls[0]["messages"][0] != staged.calls[1]["messages"][0]
    assert staged.calls[1]["messages"][0] == staged.calls[2]["messages"][0]


@pytest.mark.parametrize("last,expected", [
    ("standalone", "standalone"), ("reaction", "reaction"), ("uncertain", "disputed"),
    (httpx.Response(413), "disputed"),
])
async def test_repeated_size_limit_keeps_five_views_on_one_numbered_sheet(staged, last, expected):
    policy(staged, image_ocr=True)
    colors = [(215, 20, 10), (0, 160, 0), (0, 10, 213), (200, 200, 10), (171, 40, 190)]
    names = staged.item["nodes"][0]["images"] = []
    for n, color in enumerate(colors):
        names.append(f"secret-{n}")
        buf = io.BytesIO()
        Image.new("RGB", (500 + n, 460), color).save(buf, "PNG")
        staged.images.add(names[-1], buf.getvalue(), "image/png")
    assert await run(staged, httpx.Response(413), httpx.Response(413), last, "reaction") == expected
    assert staged.ocr.call_count == 5
    attempts = [req["messages"] for req in staged.calls]
    assert [len(parts(m)) for m in attempts] == ([5, 5, 1, 1] if last == "reaction" else [5, 5, 1])
    compact = attempts[2][1]["content"]
    assert compact[0] == attempts[0][1]["content"][0]
    assert "编号" in compact[1]["text"] and "uncertain" in compact[1]["text"]
    assert "secret-" not in compact[0]["text"]
    jpg = base64.b64decode(parts(attempts[2])[0].split(",", 1)[1])
    with Image.open(io.BytesIO(jpg)) as panel:
        assert max(panel.size) <= 640
        for n, rgb in enumerate(colors):
            center = (panel.width * (2 * (n % 3) + 1) // 6, panel.height * (2 * (n // 3) + 1) // 4)
            assert max(abs(a - b) for a, b in zip(panel.getpixel(center), rgb)) < 9
    if last == "reaction":
        assert attempts[-1][0] != attempts[-2][0] and attempts[-1][1] == attempts[-2][1]
    with staged.rt.cache._db() as c:
        usage = c.execute("SELECT requests, failures, preview_images FROM relay_model_usage").fetchone()
        assert tuple(usage) == (len(attempts), 3 if isinstance(last, httpx.Response) else 2, 5 * len(attempts))


async def test_second_blind_vote_can_use_sheet_but_cannot_override_conflict(staged):
    staged.images.add("secret-image", *_gif())
    assert await run(staged, "reaction", httpx.Response(413), httpx.Response(413), "standalone") == "disputed"
    assert [len(parts(c["messages"])) for c in staged.calls] == [4, 4, 4, 1]
    orig = staged.calls[1]["messages"][1]["content"][0]
    merged = staged.calls[-1]["messages"][1]["content"][0]
    assert orig == merged and "animation_frames" in merged["text"]


@pytest.mark.parametrize("revoked", [True, False])
async def test_sheet_rechecks_consent_and_foreground_before_sending(staged, monkeypatch, revoked):
    from packages.core import relay_precheck

    staged.images.add("secret-image", *_gif())
    make_sheet = relay_precheck._sheet

    def interrupt(*args):
        sheet = make_sheet(*args)
        if revoked:
            staged.active = False
        else:
            staged.rt.ai.metrics.foreground = 1
        return sheet

    monkeypatch.setattr(relay_precheck, "_sheet", interrupt)
    result = await run(staged, httpx.Response(413), httpx.Response(413))
    assert result == ("skipped" if revoked else "retry")
    assert len(staged.calls) == 2


async def test_revoked_while_preparing_images(staged):
    def revoke(_data):
        staged.active = False
        return ""

    policy(staged, image_ocr=True)
    staged.ocr.side_effect = revoke
    assert await run(staged) == "skipped"
    staged.ocr.assert_called_once()
    assert not staged.calls


async def test_group_override_uses_configured_deadline_and_view_limit(staged):
    configure(staged, intake_model="gpt", source_intake_models={"101": "qwen"},
              qwen_timeout=21, intake_preview_limit=2)
    staged.images.add("secret-image", *_gif())
    staged.rt.ai._run_v2_call = AsyncMock(wraps=staged.rt.ai._run_v2_call)
    assert await run(staged, "reaction", "reaction") == "reaction"
    assert [len(parts(c["messages"])) for c in staged.calls] == [2, 2]
    assert [c.kwargs["timeout"] for c in staged.rt.ai._run_v2_call.await_args_list] == [21, 21]


@pytest.mark.parametrize("last", ["standalone", "uncertain", "reaction"])
@pytest.mark.parametrize("historical", [False, True])
async def test_second_vote_restored_after_restart_pause_and_get_msg_failure(lab, last, historical):
    from test_relay_capture import msg, seg

    current_rule(lab)
    policy(lab, image_ocr=False)
    message = msg(77, gid=101, at=lab.now - 5, body=[seg("image", file="secret.png")])
    calls = []

    def job():
        with lab.rt.cache._db() as conn:
            return conn.execute("SELECT * FROM relay_prescreen_queue").fetchone()

    def gateway(request):
        calls.append(json.loads(request.content)["messages"])
        if len(calls) == 1:
            return _reply(_purposes("reaction"))
        if len(calls) == 2:
            raise httpx.ReadTimeout("interrupted blind check")
        return _reply(_purposes(last))

    def setup():
        attach_gateway(lab, gateway)
        lab.hybrid.identity = (lab.hybrid.local.url, lab.hybrid.local.model)
        lab.hybrid.capabilities["url"] = True
        lab.rt.capture.media._image_bytes = AsyncMock(return_value=picture())

    setup()
    try:
        rev = lab.rt.source(101)["rev"]
        assert await lab.rt.capture.capture(101, rev, message, historical=historical) == "deferred"
        assert len(calls) == 2 and job()["reaction_seen"] == 1
        assert not lab.rt.cache.list()[0]
    finally:
        await lab.hybrid.close()
    lab.restart()
    setup()
    try:
        cap = lab.rt.capture
        cap.napcat.call.side_effect = [TimeoutError(), None, {}, message]
        for pause in (True, False, False, False):
            configure(lab, intake_paused=pause)
            lab.now = job()["due"]
            assert await cap.retry_prescreen()
            if pause:
                cap.napcat.call.assert_not_awaited()
            assert job()["reaction_seen"] == 1 and bool(job()["historical"]) is historical
            assert len(calls) == 2 and not lab.rt.cache.list()[0]
        lab.now = job()["due"]
        assert await cap.retry_prescreen()
        assert len(calls) == 3 and calls[0][0] != calls[1][0] and calls[1] == calls[2]
        assert "reaction_seen" not in json.dumps(calls)
        assert job() is None and not lab.outbox()
        if last == "reaction":
            assert not lab.rt.cache.list()[0] and lab.rt.cache.stats()["prescreen_dropped"] == 1
        else:
            item, = lab.rt.cache.list()[0]
            assert item["purpose_gate"] == "disputed" and "reaction_seen" not in item
            assert item["historical"] is historical
            with lab.rt.cache._db() as conn:
                saved, = conn.execute("SELECT priority_tier FROM relay_evaluation_jobs")
                assert saved["priority_tier"] == (3 if historical else 1)
    finally:
        await lab.hybrid.close()


async def test_cancelling_blind_call_leaves_checkpoint_for_next_worker(lab, monkeypatch):
    import asyncio

    from packages.core import relay_precheck
    from test_relay_capture import msg, seg

    current_rule(lab)
    policy(lab, image_ocr=False)
    message = msg(77, gid=101, at=lab.now - 5, body=[seg("image", file="secret.png")])
    systems, started = [], asyncio.Event()

    async def vote(rt, item, v2, call, *args):
        systems.append(call.system)
        if len(systems) == 1:
            return "reaction"
        if len(systems) == 2:
            started.set()
            await asyncio.Event().wait()
        return "standalone"

    monkeypatch.setattr(relay_precheck, "_vote", vote)
    attach_gateway(lab, Mock(side_effect=AssertionError("unexpected gateway call")))
    lab.hybrid.identity = (lab.hybrid.local.url, lab.hybrid.local.model)
    lab.hybrid.capabilities["url"] = True
    cap = lab.rt.capture
    cap.napcat.call.return_value = message
    cap.media._image_bytes = AsyncMock(return_value=picture())
    task = asyncio.create_task(cap.capture(101, lab.rt.source(101)["rev"], message))
    try:
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        with lab.rt.cache._db() as conn:
            job, = conn.execute("SELECT * FROM relay_prescreen_queue")
            assert job["reaction_seen"] == 1 and not job["token"]
            lab.now = job["due"]
        assert await cap.retry_prescreen()
        assert len(systems) == 3 and systems[0] != systems[1] == systems[2]
        assert lab.rt.cache.list()[0][0]["purpose_gate"] == "disputed"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await lab.hybrid.close()
