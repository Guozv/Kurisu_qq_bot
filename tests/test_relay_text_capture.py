"""Natural forwards must pass capture before Qwen can actually rate the ordinary text."""

import json

import httpx
import pytest
from test_relay_capture import msg, package, seg
from test_relay_request_limits import attach_gateway
from test_relay_retry22 import current_rule, lab as lab
from test_relay_two_prompts import INTAKE, response

from packages.core.relay_delivery import anonymous
from packages.core.relay_prompts_v2 import build_intake_request

CONTACT = "unit@example.org"
PHONE = "13812345678"
LABEL = "token 消耗是不是太大了"


def forward(lab, *parts):
    return msg(12, gid=101, at=lab.now, body=package(*(seg("text", text=t) for t in parts)))


async def collect(lab, message):
    return await lab.rt.capture.capture(101, lab.rt.source(101)["rev"], message)


async def test_raw_forward_from_qq_to_qwen_never_persists_contacts_or_secrets(lab):
    current_rule(lab, outbound_model="qwen")
    sent = []

    def gateway(request):
        body = json.loads(request.content)
        data = json.loads(body["messages"][1]["content"])
        sent.append(data["items"][0]["nodes"][0]["text"])
        return httpx.Response(
            200, json={"choices": [{"message": {"content": response(dict(INTAKE, id="1", category="屎"))}}]}
        )

    attach_gateway(lab, gateway)
    try:
        text = f"{LABEL} 联系方式 {CONTACT} QQ 54000123 电话 {PHONE} 短信验证码 43 21 90 之后见"
        assert await collect(lab, forward(lab, text)) == "saved"
        cache = lab.rt.cache
        [row], count = cache.list()
        assert count == 1
        assert await lab.rt.v2.step_intake()
        assert len(sent) == 1 and all(k in sent[0] for k in (LABEL, CONTACT, PHONE, "54000123", "之后见"))
        assert "21 90" not in sent[0]
        for model, compare in (("gpt", False), ("qwen", True)):
            _, messages, *_ = build_intake_request(
                lab, cache, [dict(row, _compare=compare)], model=model, vision=False
            )
            assert CONTACT not in str(messages) and PHONE not in str(messages)
        assert CONTACT not in str(anonymous([row])) and PHONE not in str(anonymous([row]))
        for key in (CONTACT, PHONE, "54000123", "21 90"):
            assert key not in str(row) and key.encode() not in cache.path.read_bytes()
        assert not lab.outbox()
    finally:
        await lab.hybrid.close()


@pytest.mark.parametrize("change", ["restart", "revoke", "toggle", "recall", "expire"])
async def test_contact_overlay_expires_with_material_or_grant(lab, change):
    current_rule(lab)
    lab.settings.hybrid_enabled = True
    assert await collect(lab, forward(lab, "这句话可以留着 " + CONTACT)) == "saved"
    cache = lab.rt.cache
    row = cache.list()[0][0]

    def project():
        _, messages, *_ = build_intake_request(lab, lab.rt.cache, [row], model="qwen", vision=False)
        return str(messages)

    assert CONTACT in project()
    if change == "restart":
        lab.restart()
    elif change == "revoke":
        lab.add_source(models=False, images=False)
    elif change == "toggle":
        for toggle in (True, False):
            src = lab.rt.source(101)
            lab.act("source_text", gid="101", rev=src["rev"], text_rev=src["text_rev"], redact_text=toggle)
            assert CONTACT not in project()
    elif change == "recall":
        cache.recall(101, 12)
    else:
        lab.now += 86400 * 4
        cache.prune()
    assert CONTACT not in project()


async def test_mask_before_split_and_keep_ordinary_forward_text(lab):
    current_rule(lab)
    lab.settings.hybrid_enabled = True
    assert (
        await collect(lab, forward(lab, "今天研究 API to", "ken=very-private-text 然后明天再来")) == "saved"
    )
    row = lab.rt.cache.list()[0][0]
    _, messages, *_ = build_intake_request(lab, lab.rt.cache, [row], model="qwen", vision=False)
    assert "明天再来" in str(messages) and "very-private-text" not in str(messages)
    assert b"very-private-text" not in lab.rt.cache.path.read_bytes()


@pytest.mark.parametrize("text", ["#status", "教务查询 · 个人课表", "file:///tmp/whatever", "验证码 123456"])
async def test_grant_does_not_capture_commands_private_results_or_credentials_only(lab, text):
    current_rule(lab)
    lab.settings.hybrid_enabled = True
    assert await collect(lab, forward(lab, text)) == "skipped"
    assert await collect(lab, msg(13, gid=101, at=lab.now, body=[seg("text", text=LABEL)])) == "skipped"
    assert lab.rt.cache.list()[1] == 0


async def test_no_contact_projection_without_source_grant(lab):
    current_rule(lab)
    lab.settings.hybrid_enabled = True
    lab.add_source(images=False, models=False)
    assert await collect(lab, forward(lab, "hello " + CONTACT)) == "skipped"
    assert lab.rt.cache.list()[1] == 0


async def test_masked_node_does_not_discard_other_nodes_or_expose_qq_ids(lab):
    current_rule(lab)
    lab.settings.hybrid_enabled = True
    nodes = [
        seg("node", uin="323", content=[seg("text", text=s)])
        for s in (
            "密码fake123456",
            LABEL,
            "另见 https://example.org/path?token=hidden-secret 截止明天",
        )
    ]
    m = msg(12, gid=101, at=lab.now, body=[seg("forward", content=nodes)])
    assert await collect(lab, m) == "saved"
    row = lab.rt.cache.list()[0][0]
    _, messages, *_ = build_intake_request(lab, lab.rt.cache, [row], model="qwen", vision=False)
    sent = messages[1]["content"]
    assert LABEL in sent and "截止明天" in sent
    for secret in ("fake123456", "hidden-secret", "example.org", "323"):
        assert secret not in sent and secret not in str(anonymous([row]))
        if secret != "323":
            assert secret.encode() not in lab.rt.cache.path.read_bytes()


async def test_original_contact_text_never_follows_policy_change_during_fetch(lab):
    from unittest.mock import AsyncMock
    from test_relay_capture import picture

    current_rule(lab)
    lab.settings.hybrid_enabled = True

    def change(*args, **kwargs):
        src = lab.rt.source(101)
        lab.act("source_text", gid="101", rev=src["rev"], text_rev=src["text_rev"], redact_text=True)
        return picture()

    lab.rt.capture.media._image_bytes = AsyncMock(side_effect=change)
    m = msg(
        12,
        gid=101,
        at=lab.now,
        body=package(seg("text", text="联系" + CONTACT + " 发资料"), seg("image", file="test.png")),
    )
    assert await collect(lab, m) == "skipped"
    assert not lab.rt.cache.list()[1] and not lab.outbox()
