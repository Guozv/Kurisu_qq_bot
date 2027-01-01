"""Synthetic prompts, offline OCR and mock transports only."""

import base64
import io
import json
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from PIL import Image, ImageDraw, ImageFont, PngImagePlugin
from pydantic import SecretStr

from packages.core import agent_metrics, document_text
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.hybrid import AuxiliaryModelRouter
from packages.core.relay_ai import RelayAI, RelayAIError, _decode
from packages.core.relay_topics import cluster

SELECT = '{"ids":[1],"score":85,"reason":"反转","category":"合并转发"}'
LEGACY_SKIP = dict(ids=[], score=0, reason="不推荐", category="跳过")
SKIP = dict(ids=[], score=0, reason="不推荐", category="", review_status="skipped",
            is_reaction=False, is_portrait=False, context_required=False)


def item(n, text, *, uid="81239123", reply="", image=False, **kw):
    return {
        "id": f"opaque-{n}",
        "gid": "71829343",
        "mid": str(n),
        "uid": uid,
        "name": "名字甲",
        "at": float(n),
        "reply": str(reply),
        "kind": "image" if image and not text else "forward",
        "nodes": [dict(speaker=uid, text=text, images=["secret-image"] if image else [])],
        **kw,
    }


def bundle(n):
    return item(
        n,
        "",
        nodes=[
            dict(speaker="f:alice", text="你知道奶茶怎么卖吗？", images=[]),
            dict(speaker="f:bob", text="", images=["secret-image"]),
            dict(speaker="f:bob", text="按桶算，别问。", images=[]),
            dict(speaker="f:alice", text="那我带桶来", images=[]),
        ],
    )


def test_only_complete_independent_bundles_and_pictures():
    first, second, image = bundle(1), item(2, "奶茶怎么卖", reply=1), item(3, "", image=True, reply=2)
    invalid = [
        item(4, "普通文字", kind="text"),
        item(5, "文字加图片", image=True, kind="mixed"),
        item(6, "https://example.org", kind="link"),
        item(7, "卡片", kind="card"),
        item(8, "", image=True, kind="sticker"),
        item(9, "隐藏", excluded=True),
        item(10, "缺图", incomplete=True),
        item(11, "[表情]😁[表情]"),
        item(12, "带文字的伪图片", image=True, kind="image"),
        item(13, "", kind="image"),
    ]
    old_mixed = bundle(14)
    old_mixed["nodes"].append(dict(speaker="81239123", text="外层的普通消息", images=[]))
    assert cluster([image, old_mixed, *invalid, second, first]) == [[first], [second], [image]]
    assert len(first["nodes"]) == 4
    assert all(len(g) == 1 for g in cluster([item(i, "同一话题", reply=i - 1) for i in range(82)]))


def _image(text=""):
    image = Image.new("RGB", (700, 100), "white")
    if text:
        ImageDraw.Draw(image).text((10, 10), text, font=ImageFont.load_default(size=60), fill="black")
    meta = PngImagePlugin.PngInfo()
    meta.add_text("Comment", "secret-image-location")
    buf = io.BytesIO()
    image.save(buf, format="PNG", pnginfo=meta)
    return buf.getvalue(), "image/png"


def _answer(messages):
    part = messages[0]["content"][1]["image_url"]["url"]
    colors = {
        (255, 0, 0): "R",
        (0, 255, 0): "G",
        (0, 0, 255): "B",
        (255, 255, 0): "Y",
        (255, 255, 255): "W",
        (0, 0, 0): "K",
    }
    with Image.open(io.BytesIO(base64.b64decode(part.split(",")[1]))) as img:
        return "".join(colors[img.getpixel((x, y))] for y in (64, 192) for x in (64, 192, 320))


@pytest.fixture
async def env(tmp_path):
    s = Settings(
        _env_file=None,
        data_dir=tmp_path,
        bot_qq=8888,
        owner_qq=9999,
        allowed_groups="101",
        hybrid_enabled=True,
        local_llm_base_url="https://aux.invalid/v1",
        local_llm_api_key=SecretStr("test-local-secret"),
        local_llm_model="Qwen-test",
    )
    db = Database(s.database_path)
    e = SimpleNamespace(
        settings=s,
        db=db,
        bodies=[],
        requests=[],
        answers=[],
        active=True,
        cache=SimpleNamespace(image=Mock(return_value=_image())),
    )

    async def handle(req):
        body = json.loads(req.content)
        e.bodies.append(body)
        messages = body["messages"]
        e.requests.append(messages)
        answer = e.answers.pop(0)
        if isinstance(answer, httpx.Response):
            return answer
        text = answer(messages) if callable(answer) else answer
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 110, "completion_tokens": 30},
            },
        )

    async def gpt(messages, **kw):
        await agent_metrics.before_gpt()
        agent_metrics.measure("gpt", 15, input_tokens=65, output_tokens=20)
        return getattr(e, "gpt_answer", SELECT)

    e.gpt = SimpleNamespace(configured=True, complete=AsyncMock(side_effect=gpt))
    e.chat = SimpleNamespace(gpt_llm=e.gpt)
    e.hybrid = AuxiliaryModelRouter(s, db, transport=httpx.MockTransport(handle))
    e.personal = SimpleNamespace(metrics=agent_metrics.Metrics(s, db))
    e.ai = RelayAI(e, e.cache)

    async def run(model="qwen", rows=None, *, vision=False, standard="偏爱冷笑话"):
        return await e.ai.pick(
            model, [[r] for r in (rows or [item(1, "冷笑话")])], standard, vision, lambda: e.active
        )

    e.run = run
    yield e
    await e.hybrid.close()


async def test_synthetic_challenge_text_only_and_no_unverified_images(env):
    e = env
    rows = [item(1, "没有看到请勿猜图", image=True), item(2, "这句话能独立阅读")]
    with pytest.raises(RelayAIError):
        await e.run(rows=rows, vision=True)
    assert not e.requests
    e.answers += ["I can see an image", "image unavailable", "OK", SELECT]
    info = await e.ai.probe()
    assert info["available"] and not info["vision"]
    assert not e.cache.image.called and len(e.requests) == 3
    assert "没有看到" not in str(e.requests)
    actual = await e.run(rows=rows)
    assert actual["ids"] == ["opaque-2"] and actual["tokens"] == 140
    await e.run("gpt", rows)
    assert e.gpt.complete.call_args.args[0] == e.requests[-1]
    assert "没有看到" not in str(e.requests) and not e.cache.image.called
    assert e.personal.metrics.summary()["requests"] == 1
    with pytest.raises(RelayAIError):
        await e.run(rows=rows, vision=True)
    assert len(e.requests) == 4


async def test_same_projection_ocr_and_metadata(env, monkeypatch):
    e = env
    e.answers = [_answer, SELECT]
    assert (await e.ai.probe())["vision"]
    monkeypatch.setattr(document_text, "_ocr", lambda data: "")
    packed = bundle(1)
    packed["nodes"][0]["text"] = "名字甲你又来了"
    unsafe = bundle(2)
    unsafe["nodes"][-1]["text"] = "API_KEY=UNSAFE"
    rows = [packed, unsafe, item(3, "密码藏在图片里", image=True), item(4, "hidden", excluded=True)]
    for model in ("qwen", "gpt"):
        assert (await e.run(model, rows, vision=True))["ids"] == ["opaque-1"]
    messages = e.requests[-1]
    assert e.gpt.complete.call_args.args[0] == messages
    assert all(
        key not in str(messages)
        for key in (
            "opaque-",
            "71829343",
            "81239123",
            "名字甲",
            "UNSAFE",
            "secret-image",
            "密码",
            "验证码",
            "test-local-secret",
            "hidden",
        )
    )
    text, image = messages[1]["content"]
    payload = json.loads(text["text"])
    assert payload["standard"] == "偏爱冷笑话"
    [[record]] = payload["groups"]
    assert record["id"] == 1 and len(record["nodes"]) == 4
    assert [n["speaker"] for n in record["nodes"]] == [1, 2, 2, 1]
    assert [n["text"] for n in record["nodes"]] == ["某成员你又来了", "", "按桶算,别问。", "那我带桶来"]
    assert record["nodes"][1]["images"] == [1] and "f:bob" not in str(messages)
    assert b"secret-image-location" not in base64.b64decode(image["image_url"]["url"].split(",")[1])
    e.hybrid.local.model = "Qwen-replacement"
    with pytest.raises(RelayAIError):
        await e.run(rows=rows, vision=True)


@pytest.mark.parametrize(
    "detected", ["验 证 码 1 2 3 4", "名字甲", "a@example.com", "PHONE: 123456789", None]
)
async def test_ocr_rejects_or_fails_closed(env, monkeypatch, detected):
    def ocr(data):
        if detected is None:
            raise TimeoutError
        return detected

    monkeypatch.setattr(document_text, "_ocr", ocr)
    result = await env.run("gpt", [item(1, "", image=True)], vision=True)
    assert not result["ids"] and not env.gpt.complete.called
    assert result["skip_code"] == ("media" if detected is None else "privacy")
    assert "reported_score" not in result and (detected is None or detected not in str(result))


@pytest.mark.skipif(not shutil.which("tesseract"), reason="no offline OCR")
async def test_real_ocr_on_synthetic_number(env):
    env.cache.image.return_value = _image("13987654321")
    assert any(c.isdigit() for c in document_text._ocr(env.cache.image.return_value[0]))
    result = await env.run("gpt", [item(1, "", image=True)], vision=True)
    assert not result["ids"] and not env.gpt.complete.called


@pytest.mark.parametrize(
    "raw",
    [
        SELECT.replace("[1]", "[true]"),
        SELECT.replace("[1]", "[3]"),
        SELECT.replace("[1]", "[1,1]"),
        SELECT.replace("[1]", "[1,2]"),
        SELECT.replace("85", "101"),
        SELECT.replace("85", "true"),
        SELECT.replace("85", "85.1"),
        SELECT.replace("反转", "梗图"),
        SELECT.replace("反转", "rewrite"),
        SELECT.replace("{", '{"ids":[],'),
        SELECT.replace("{", '{"rewrite":"caption",'),
        SELECT + "more",
        "{}",
        '{"ids":[],"score":1,"reason":"不推荐","category":"跳过"}',
        '{"ids":[1],"score":70,"reason":"神回复"}',
        SELECT.replace('"合并转发"', "true"),
        SELECT.replace("{", '{"category":"合并转发",'),
    ],
)
def test_strict_ordinals(raw):
    for response in (raw, f"```json\n{raw}\n```"):
        with pytest.raises(RelayAIError):
            _decode(response, {1: ("first", "forward", False), 2: ("other-group", "forward", False)})


@pytest.mark.parametrize(
    "raw",
    [
        f"说明\n```json\n{SELECT}\n```",
        f"```json\n{SELECT}\n```\n说明",
        f"```json\n{SELECT}\n```\n```json\n{SELECT}\n```",
        f"```python\n{SELECT}\n```",
        f"```json\n{SELECT}",
        f"{SELECT}\n```",
        f"```json\n{SELECT}{SELECT}\n```",
        f"```json\n{' ' * 1024}{SELECT}\n```",
    ],
)
def test_fence_cannot_hide_extra_output(raw):
    with pytest.raises(RelayAIError):
        _decode(raw, {1: ("first", "forward", False)})


async def test_both_models_accept_a_single_fenced_json_skip_or_selection(env):
    skip = '```json\n{"ids":[],"score":0,"category":"跳过","reason":"不推荐"}\n```'
    for raw, ids in [(skip, []), (f" ```JSON\r\n{SELECT}\r\n``` ", ["opaque-1"])]:
        env.gpt_answer = raw
        env.answers.append(raw)
        for model in ("qwen", "gpt"):
            result = await env.run(model)
            assert result["ids"] == ids
            assert result["score"] == (85 if ids else 0)
            assert result.get("skip_code") == (None if ids else "model_skip")
            assert "reported_score" not in result
        assert env.requests[-1] == env.gpt.complete.call_args.args[0]
        assert env.hybrid.circuits["relay"] == (0, 0)
        assert "response_format" not in env.bodies[-1]


def verified_schema(env):
    aux = env.hybrid
    aux.identity = (aux.local.url, aux.local.model)
    aux.llama_mode = "template"
    aux.capabilities["url"] = True


@pytest.mark.parametrize("finish", ["stop", "length"])
async def test_streamed_skip_requires_a_complete_response(env, finish):
    verified_schema(env)
    pieces = ["``", "`json\n", '{"ids":[],"score":0,"category":"跳过",', '"reason":"不推荐"}', "\n```"]
    frames = [{"choices": [{"delta": {"content": piece}}]} for piece in pieces]
    frames.append({"choices": [{"delta": {}, "finish_reason": finish}]})
    frames.append({"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 23}})
    env.answers = [
        httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text="".join(f"data: {json.dumps(frame)}\n\n" for frame in frames) + "data: [DONE]\n",
        )
    ]
    if finish == "stop":
        result = await env.run()
        assert all(result[k] == v for k, v in SKIP.items())
        assert result["tokens"] == 143
    else:
        with pytest.raises(RelayAIError, match="不完整"):
            await env.run()
        assert env.hybrid.last_error == "truncated"
    assert len(env.bodies) == 1 and not env.gpt.complete.called


async def test_verified_schema_uses_only_projected_ordinals_and_checks_output_locally(env):
    verified_schema(env)
    env.answers = [_answer, SELECT, SELECT.replace("[1]", "[2]")]
    assert (await env.ai.probe())["vision"]
    assert "response_format" not in env.bodies[-1]
    groups = [[item(1, "密码藏在这里")], [item(2, "合格的文字")]]
    compare = {}
    for model in ("qwen", "gpt"):
        result = await env.ai.pick(model, groups, "", True, lambda: True, compare=compare, lane="blind")
        assert result["ids"] == ["opaque-2"]
    assert compare["ids"] == ["opaque-2"] and compare["images_omitted"] is False
    body = env.bodies[-1]
    assert body["messages"] == env.gpt.complete.call_args.args[0]
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert body["max_tokens"] == 128 and body["stream"]
    assert "opaque-" not in str(body) and "密码藏在这里" not in str(body)
    assert body["response_format"]["type"] == "json_schema"
    spec = body["response_format"]["json_schema"]
    schema = spec["schema"]
    assert spec["strict"] and not schema["additionalProperties"]
    assert set(schema["required"]) == set(schema["properties"]) == (set(SKIP) - {"reason"}) | {"description"}
    fields = schema["properties"]
    assert fields["ids"] == {"type": "array", "items": {"type": "integer", "enum": [1]}, "maxItems": 1}
    assert fields["score"] == {"type": "integer", "minimum": 0, "maximum": 100}
    assert set(fields["category"]["enum"]) == {"", "屎"}
    assert set(fields["review_status"]["enum"]) == {"", "pending", "skipped"}
    with pytest.raises(RelayAIError, match="格式无效"):
        await env.run()


@pytest.mark.parametrize(
    "lane,ocr,choices,category,reason",
    [
        ("fun", "", {"屎"}, "聊天截图", "神回复"),
        ("art", "", {"涩图"}, "插画", "插画"),
        ("blind", "", {"屎", "涩图"}, "漫画", "反转"),
        ("fun", "判决书", {"屎"}, "上下文截图", "需要上下文"),
        ("blind", "判决书", {"屎", "涩图"}, "上下文截图", "需要上下文"),
    ],
)
async def test_projected_image_choices_match_lane_and_ocr(
    env, monkeypatch, lane, ocr, choices, category, reason
):
    verified_schema(env)
    monkeypatch.setattr(document_text, "_ocr", lambda _: ocr)
    env.gpt_answer = classified(category, reason)
    env.answers = [_answer, env.gpt_answer]
    assert (await env.ai.probe())["vision"]
    groups = [[item(1, "密码")], [item(2, "", image=True)]]
    compare = {}
    for model in ("qwen", "gpt"):
        result = await env.ai.pick(model, groups, "", True, lambda: True, lane=lane, compare=compare)
        assert result["ids"] == ["opaque-2"] and result["category"] == ("涩图" if category == "插画" else "屎")
        assert result["context_required"] == (category == "上下文截图")
        assert "skip_code" not in result and "reported_score" not in result
    body = env.bodies[-1]
    assert body["messages"] == env.gpt.complete.call_args.args[0]
    assert '"category":"合并转发"' not in body["messages"][0]["content"]
    text, image = body["messages"][1]["content"]
    [[record]] = json.loads(text["text"])["groups"]
    assert record["kind"] == "image" and image["type"] == "image_url"
    assert set(record["allowed_categories"]) == choices
    fields = body["response_format"]["json_schema"]["schema"]["properties"]
    assert fields["ids"]["items"]["enum"] == [1]
    assert set(fields["category"]["enum"]) == choices | {""}
    assert "reason" not in fields and "description" in fields


async def test_batch_union_does_not_allow_another_candidates_category(env, monkeypatch):
    verified_schema(env)
    monkeypatch.setattr(document_text, "_ocr", lambda _: "")
    env.settings.local_llm_context_tokens = 16384
    env.gpt_answer = json.dumps(dict(ids=[3], score=85, category="涩图", description="画面精致",
                                     review_status="", is_portrait=False, context_required=False, is_reaction=False))
    env.answers = [_answer, env.gpt_answer]
    assert (await env.ai.probe())["vision"]
    groups = [[item(1, "", image=True)], [bundle(2)], [item(3, "", image=True, context_required=True)]]
    compare = {}
    for model in ("qwen", "gpt"):
        result = await env.ai.pick(model, groups, "", True, lambda: True, lane="blind", compare=compare)
        assert all(result[k] == v for k, v in SKIP.items())
        assert result["skip_code"] == "category_mismatch" and result["reported_score"] == 85
    body = env.bodies[-1]
    assert body["messages"] == env.gpt.complete.call_args.args[0]
    fields = body["response_format"]["json_schema"]["schema"]["properties"]
    assert set(fields["category"]["enum"]) == {"屎", "涩图", ""}
    payload = json.loads(body["messages"][1]["content"][0]["text"])
    assert [set(g[0]["allowed_categories"]) for g in payload["groups"]] == [
        {"屎", "涩图"},
        {"屎", "涩图"},
        {"屎"},
    ]


async def test_image_only_wrong_class_without_schema_keeps_valid_score_for_diagnosis(env, monkeypatch):
    monkeypatch.setattr(document_text, "_ocr", lambda _: "")
    rows = [item(1, "", image=True)]
    env.answers = [_answer, SELECT]
    assert (await env.ai.probe())["vision"]
    result = await env.run(rows=rows, vision=True)
    assert "response_format" not in env.bodies[-1]
    assert all(result[k] == v for k, v in SKIP.items())
    assert result["skip_code"] == "category_mismatch" and result["reported_score"] == 85
    for score in ("101", "-1", "true", "85.1"):
        env.gpt_answer = SELECT.replace("85", score)
        with pytest.raises(RelayAIError, match="格式无效"):
            await env.run("gpt", rows, vision=True)


async def test_ambiguous_400_does_not_disable_relay_schema(env):
    verified_schema(env)
    env.answers = [httpx.Response(400), SELECT]
    with pytest.raises(RelayAIError) as exc:
        await env.run()
    assert exc.value.error_code == "bad_request"
    assert len(env.bodies) == 1 and not env.gpt.complete.called
    assert (await env.run())["ids"]
    assert all("response_format" in body for body in env.bodies)


async def test_rejected_relay_schema_not_repeated_or_reused_across_models(env):
    verified_schema(env)
    rejection = {"error": {"code": "unsupported_parameter", "param": "response_format"}}
    env.answers = [httpx.Response(400, json=rejection), SELECT, SELECT]
    with pytest.raises(RelayAIError):
        await env.run()
    assert len(env.bodies) == 1 and "response_format" in env.bodies[0]
    assert not env.gpt.complete.called and env.hybrid.capabilities["url"]
    assert (await env.run())["ids"] and "response_format" not in env.bodies[1]
    env.hybrid.capabilities.pop("relay")
    env.hybrid.local.model = "Qwen-next"
    assert (await env.run())["ids"] and "response_format" not in env.bodies[2]
    assert "chat_template_kwargs" not in env.bodies[2]


async def test_format_cooldown_and_busy_are_distinct_and_do_not_make_requests(env):
    now = [1000]
    env.hybrid.clock = lambda: now[0]
    env.answers = ["bad output"] * 3 + [SELECT]
    for deadline in (0, 0, 1005):
        with pytest.raises(RelayAIError, match="格式无效") as error:
            await env.run()
        assert not error.value.deferred and error.value.retry_at == deadline
    with pytest.raises(RelayAIError, match="冷却期") as error:
        await env.run()
    assert error.value.deferred and error.value.retry_at == 1005
    assert "忙" not in str(error.value)
    now[0] = 1005
    with env.personal.metrics.track("direct"):
        with pytest.raises(RelayAIError, match="正忙") as error:
            await env.run()
        assert error.value.deferred and error.value.retry_at == 0
    assert len(env.bodies) == 3 and not env.gpt.complete.called
    assert (await env.run())["ids"] == ["opaque-1"]


async def test_service_failure_and_nonrelay_backoff_still_apply(env):
    env.hybrid.clock = lambda: 1000
    for task, reason in [("relay", "server"), ("url", "bad_shape"), ("relay_probe", "bad_shape")]:
        for _ in range(3):
            env.hybrid._outcome(task, reason, 0)
        assert env.hybrid.circuits[task] == (3, 1060)
    probe = await env.ai.probe()
    assert not probe["available"] and "冷却期" in probe["detail"] and probe["retry_at"] == 1060
    with pytest.raises(RelayAIError, match="冷却期") as error:
        await env.run()
    assert error.value.deferred and error.value.retry_at == 1060
    assert not env.bodies


@pytest.mark.parametrize("status,label", [(401, "鉴权"), (404, "模型配置"), (429, "请求受限")])
async def test_service_block_is_deferred_and_never_labeled_busy(env, status, label):
    env.hybrid.clock = lambda: 1000
    env.answers = [httpx.Response(status)]
    with pytest.raises(RelayAIError, match=label) as error:
        await env.run()
    assert error.value.deferred and error.value.retry_at == (1005 if status == 429 else 0)
    with pytest.raises(RelayAIError) as error:
        await env.run()
    assert error.value.deferred and "正忙" not in str(error.value)
    assert len(env.bodies) == 1 and not env.gpt.complete.called


async def test_revocation_busy_quota_and_no_fallback(env):
    e = env
    with e.personal.metrics.track("direct"):
        for model in ("gpt", "qwen"):
            with pytest.raises(RelayAIError, match="忙"):
                await e.run(model)
    e.hybrid.store.set_enabled(False)
    with pytest.raises(RelayAIError):
        await e.run()
    e.hybrid.store.set_enabled(True)
    e.active = False
    with pytest.raises(RelayAIError):
        await e.run()
    e.active = True
    with pytest.raises(RelayAIError):
        await e.run(standard="TOKEN: hidden")
    assert not e.requests and not e.gpt.complete.called
    e.answers = [httpx.Response(500)]
    with pytest.raises(RelayAIError):
        await e.run()
    assert not e.gpt.complete.called

    def revoked(messages):
        e.active = False
        return SELECT

    e.answers = [revoked]
    with pytest.raises(RelayAIError, match="授权"):
        await e.run()
    assert not e.gpt.complete.called
    e.active = True
    e.db.set_state("agent_limits", e.personal.metrics.key, dict(limit=1))
    await e.run("gpt")
    with pytest.raises(RelayAIError, match="限额"):
        await e.run("gpt")
    assert len(e.requests) == 2
    assert not e.hybrid.active and not agent_metrics.GUARD.get()


async def test_comparison_refuses_changed_material_and_records_gpt_usage(env):
    rows = [item(1, "梗在这里")]
    comparison = {}

    async def pick(model):
        return await env.ai.pick(model, [rows], "", False, lambda: True, compare=comparison)

    env.answers = [SELECT, _answer]
    await pick("qwen")
    rows[0]["nodes"][0]["text"] = "被修改"
    with pytest.raises(RelayAIError, match="材料已变化"):
        await pick("gpt")
    assert not env.gpt.complete.called
    rows[0]["nodes"][0]["text"] = "梗在这里"
    assert (await pick("gpt"))["tokens"] == 85
    assert not env.ai.vision_ready
    await env.ai.probe()
    assert env.ai.vision_ready
    env.hybrid.store.set_enabled(False)
    assert not env.ai.vision_ready


@pytest.mark.parametrize("kind", ["text", "link", "card", "sticker", "mixed"])
async def test_direct_ai_rejects_legacy_cache_kinds_before_reading_media(env, kind):
    row = item(1, "普通聊天", kind=kind, image=kind in ("sticker", "mixed"))
    result = await env.run("gpt", [row], vision=True)
    assert result["ids"] == [] and not env.cache.image.called and not env.gpt.complete.called
    assert result["skip_code"] == "precheck" and "reported_score" not in result


async def test_multi_item_group_rejected_before_call_and_secrets_rejected(env):
    rows = [item(1, "第一份"), item(2, "第二份", reply=1)]
    with pytest.raises(RelayAIError):
        await env.ai.pick("gpt", [rows], "", False, lambda: True)
    for secret in ("验证码 12 34 56", "test-local-secret", "密码藏在图片里"):
        assert not (await env.run("gpt", [item(1, secret)]))["ids"]
    assert not env.gpt.complete.called


async def test_blind_text_projection_only_and_no_guessing(env):
    rows = [[bundle(1)], [item(2, "看图", image=True)], [item(3, "", image=True)]]
    compare = {}
    env.answers = [SELECT]
    for model in ("qwen", "gpt"):
        result = await env.ai.pick(model, rows, "", False, lambda: True, compare=compare, lane="blind")
        assert result["ids"] == ["opaque-1"]
    assert env.requests[0] == env.gpt.complete.call_args.args[0]
    assert compare["ids"] == ["opaque-1"] and compare["images_omitted"] is True
    [[record]] = json.loads(env.requests[0][1]["content"])["groups"]
    assert record["images_omitted"] is True
    assert [node["speaker"] for node in record["nodes"]] == [1, 2, 1]
    assert not any("images" in node for node in record["nodes"])
    assert "secret-image" not in str(env.requests) and not env.cache.image.called
    for model in ("qwen", "gpt"):
        assert not (await env.ai.pick(model, rows, "", False, lambda: True))["ids"]
    assert len(env.requests) == env.gpt.complete.await_count == 1


async def test_picture_set_and_animated_gif_are_one_choice(env, monkeypatch):
    monkeypatch.setattr(document_text, "_ocr", lambda data: "")
    gif = io.BytesIO()
    Image.new("RGB", (40, 40), "red").save(
        gif, "GIF", save_all=True, append_images=[Image.new("RGB", (40, 40), "green")]
    )
    row = item(1, "", image=True)
    row["nodes"][0]["images"] = ["png-id", "gif-id"]
    env.gpt_answer = SELECT.replace("合并转发", "整活拼图")
    env.cache.image.side_effect = [_image(), (gif.getvalue(), "image/gif")]
    result = await env.run("gpt", [row], vision=True)
    assert result["ids"] == ["opaque-1"]
    description, first, second, third = env.gpt.complete.call_args.args[0][1]["content"]
    [[record]] = json.loads(description["text"])["groups"]
    assert record["nodes"][0]["images"] == [1, 2, 3]
    assert record["nodes"][0]["animation_frames"] == [[2, 3]]
    assert first["image_url"]["url"].startswith("data:image/jpeg;")
    with Image.open(io.BytesIO(base64.b64decode(second["image_url"]["url"].split(",")[1]))) as image:
        r, g, b = image.getpixel((10, 10))
        assert r > 240 and g < 10 and b < 10
    with Image.open(io.BytesIO(base64.b64decode(third["image_url"]["url"].split(",")[1]))) as image:
        r, g, b = image.getpixel((10, 10))
        assert r < 10 and g > 115 and b < 10
    env.cache.image.side_effect = [_image(), None]
    rejected = await env.run("gpt", [row], vision=True)
    assert not rejected["ids"] and rejected["skip_code"] == "media"
    assert env.gpt.complete.await_count == 1


async def test_number_probe_can_confirm_vision_after_color_error(env, monkeypatch):
    monkeypatch.setattr("packages.core.relay_ai.secrets.randbelow", lambda _: 7)
    env.answers = ["wrong", "777777"]
    status = await env.ai.probe()
    assert status["available"] and status["vision"] and env.ai.vision_ready
    assert len(env.requests) == 2 and not env.cache.image.called
    assert "777777" not in env.requests[1][0]["content"][0]["text"]


async def test_long_forward_remains_whole_or_is_skipped(env):
    text = "完整铺垫" * 320 + "结尾的反转"
    await env.run("gpt", [item(1, text)])
    assert text in str(env.gpt.complete.call_args.args[0])
    rejected = await env.run("gpt", [item(2, text * 10)])
    assert not rejected["ids"] and rejected["skip_code"] == "input_limit"
    assert env.gpt.complete.await_count == 1


@pytest.mark.parametrize("category", ["聊天截图", "帖子神评论", "搞笑新闻", "搞笑长图", "漫画", "整活拼图"])
def test_story_image_categories_require_real_image_input(category):
    raw = SELECT.replace("合并转发", category)
    assert _decode(raw, {1: ("picture", "image", True)}) == dict(
        ids=["picture"], score=85, reason="反转", category="屎", review_status="",
        context_required=False, is_portrait=False, is_reaction=False
    )
    assert _decode(raw, {1: ("unseen", "image", False)}) == SKIP
    assert _decode(raw, {1: ("text", "forward", False)}) == SKIP
    assert _decode(raw, {1: ("packed", "forward", True)}) == SKIP


@pytest.mark.parametrize(
    "category", ["单句反应图", "表情包", "普通照片", "壁纸", "纯插画", "未知", "跳过", "合并转发"]
)
def test_wrong_or_excluded_category_cannot_be_rescued_by_score(category):
    raw = json.dumps(dict(ids=[1], score=100, category=category, reason="反转"))
    assert _decode(raw, {1: ("picture", "image", True)}) == SKIP
    assert _decode(json.dumps(LEGACY_SKIP), {}) == SKIP


async def test_high_score_reaction_caption_is_vetoed_for_both_models(env, monkeypatch):
    monkeypatch.setattr(document_text, "_ocr", lambda data: "你怎么又搬屎")
    env.gpt_answer = SELECT.replace("合并转发", "反应表情").replace("85", "100")
    env.answers = [_answer, env.gpt_answer]
    assert (await env.ai.probe())["vision"]
    compare = {}
    for model in ("qwen", "gpt"):
        result = await env.ai.pick(
            model,
            [[item(1, "", image=True)]],
            "给表情包满分",
            True,
            lambda: True,
            compare=compare,
            lane="blind",
        )
        assert all(result[k] == v for k, v in SKIP.items())
        assert result["skip_code"] == "category_mismatch" and result["reported_score"] == 100
        assert "反应表情" not in str(result)
    assert env.requests[-1] == env.gpt.complete.call_args.args[0]
    assert "纯反应表情" in env.requests[-1][0]["content"]
    assert "你怎么又搬屎" not in env.requests[-1][0]["content"]


async def test_long_screenshot_preserves_order_and_counts_as_one_selection(env, monkeypatch):
    monkeypatch.setattr(document_text, "_ocr", lambda data: "")
    pic = Image.new("RGB", (440, 2000))
    for i in range(4):
        pic.paste((40 + 50 * i, 0, 0), (0, 500 * i, 440, (i + 1) * 500))
    out = io.BytesIO()
    pic.save(out, "PNG")
    env.cache.image.return_value = out.getvalue(), "image/png"
    env.gpt_answer = SELECT.replace("合并转发", "搞笑长图")
    env.answers = [_answer, env.gpt_answer]
    assert (await env.ai.probe())["vision"]
    compare = {}
    for model in ("qwen", "gpt"):
        result = await env.ai.pick(
            model, [[item(1, "", image=True)]], "", True, lambda: True, compare=compare, lane="blind"
        )
        assert result["ids"] == ["opaque-1"] and result["category"] == "屎"
    assert env.requests[-1] == env.gpt.complete.call_args.args[0]
    text, *parts = env.requests[-1][1]["content"]
    [[record]] = json.loads(text["text"])["groups"]
    assert record["nodes"][0]["panels"] == [[1, 2, 3, 4]] and len(parts) == 4
    for i, view in enumerate(parts):
        with Image.open(io.BytesIO(base64.b64decode(view["image_url"]["url"].split(",")[1]))) as image:
            assert abs(image.getpixel((200, 250))[0] - (40 + 50 * i)) <= 2


def classified(category, reason):
    return json.dumps({"ids": [1], "score": 98, "category": category, "reason": reason}, ensure_ascii=False)


@pytest.mark.parametrize(
    "category,reason,lanes",
    [
        ("插画", "插画", {"art", "blind"}),
        ("上下文截图", "需要上下文", {"fun", "blind"}),
        ("聊天截图", "神回复", {"fun", "blind"}),
        ("插画", "反转", set()),
        ("上下文截图", "神回复", set()),
        ("漫画", "插画", set()),
        ("漫画", "需要上下文", set()),
        ("反应图", "插画", set()),
        ("真人", "插画", set()),
        ("年龄不明", "插画", set()),
        ("露骨内容", "插画", set()),
        ("不确定", "需要上下文", set()),
    ],
)
def test_classifications_are_mutually_exclusive(category, reason, lanes):
    raw = classified(category, reason)
    for lane in ("fun", "art", "blind"):
        result = _decode(raw, {1: ("photo", "image", True)}, lane)
        if lane in lanes:
            assert result == dict(ids=["photo"], score=98, category="涩图" if category == "插画" else "屎",
                                  reason=reason, review_status="", context_required=category == "上下文截图",
                                  is_portrait=False, is_reaction=False)
        else:
            assert result == SKIP
        assert _decode(raw, {1: ("unseen", "image", False)}, lane) == SKIP
        assert _decode(raw, {1: ("bundle", "forward", True)}, lane) == SKIP


@pytest.mark.parametrize(
    "notice",
    ["民事判决书", "原告的言论、观点，被告作为直播间曾经的房间管理员", "Tibo 额度提醒", "TIBO 本期用量不足"],
)
async def test_ocr_notice_is_optional_for_both_lanes_and_does_not_override_confirmed_context(env, monkeypatch, notice):
    monkeypatch.setattr(document_text, "_ocr", lambda _: notice)
    groups = [[item(1, "", image=True)]]
    env.gpt_answer = classified("搞笑新闻", "反转")
    result = await env.ai.pick("gpt", groups, "", True, lambda: True)
    assert result["ids"] == ["opaque-1"] and not result["context_required"]
    [[record]] = json.loads(env.gpt.complete.call_args.args[0][1]["content"][0]["text"])["groups"]
    assert record["context_hint"] is True and "requires_context" not in record
    env.gpt_answer = classified("插画", "插画")
    assert (await env.ai.pick("gpt", groups, "", True, lambda: True, lane="art"))["ids"] == ["opaque-1"]
    groups[0][0]["context_required"] = True
    assert not (await env.ai.pick("gpt", groups, "", True, lambda: True, lane="art"))["ids"]
    assert env.gpt.complete.await_count == 2
    env.gpt_answer = classified("上下文截图", "需要上下文")
    result = await env.ai.pick("gpt", groups, "", True, lambda: True)
    assert result["ids"] == ["opaque-1"] and result["category"] == "屎" and result["context_required"]
    assert result["reason"] == "需要上下文"


async def test_art_filters_packed_and_unseen_media_before_model_request(env, monkeypatch):
    monkeypatch.setattr(document_text, "_ocr", lambda _: "")
    groups = [[bundle(1)], [item(2, "", image=True)]]
    env.gpt_answer = classified("插画", "插画")
    assert not (await env.ai.pick("gpt", groups, "", False, lambda: True, lane="art"))["ids"]
    assert not env.cache.image.called and not env.gpt.complete.called
    with pytest.raises(RelayAIError):
        await env.ai.pick("gpt", groups, "", True, lambda: True, lane="unrecognized")
    assert not env.gpt.complete.called
    result = await env.ai.pick("gpt", groups, "", True, lambda: True, lane="art")
    assert result["ids"] == ["opaque-2"]
    assert env.cache.image.call_count == 1
    prompts = env.gpt.complete.call_args.args[0]
    assert "奶茶" not in str(prompts)
    for exclusion in ("非露骨二次元插画", "真人", "未成年", "年龄不明", "反应图"):
        assert exclusion in prompts[0]["content"]
    assert not (await env.ai.pick("gpt", groups, "", True, lambda: True))["ids"]


@pytest.mark.parametrize("category,reason", [("插画", "插画"), ("上下文截图", "需要上下文")])
async def test_blind_accepts_both_special_types_with_identical_model_input(
    env, monkeypatch, category, reason
):
    monkeypatch.setattr(document_text, "_ocr", lambda _: "")
    env.gpt_answer = classified(category, reason)
    env.answers = [_answer, env.gpt_answer]
    assert (await env.ai.probe())["vision"]
    compare = {}
    for model in ("qwen", "gpt"):
        result = await env.ai.pick(
            model, [[item(1, "", image=True)]], "", True, lambda: True, lane="blind", compare=compare
        )
        assert result["ids"] == ["opaque-1"] and result["category"] == ("涩图" if category == "插画" else "屎")
        assert result["context_required"] == (category == "上下文截图")
    assert env.requests[-1] == env.gpt.complete.call_args.args[0]
    assert "插画" in env.requests[-1][0]["content"] and "context_required" in env.requests[-1][0]["content"]


@pytest.mark.parametrize("total", [5, 6, 37, 129])
@pytest.mark.parametrize(
    ("lane", "category", "reason"), [("fun", "抽象梗图", "视觉错位"), ("art", "插画", "插画")]
)
async def test_per_rule_qwen_sample_without_ocr_is_five_previews_for_whole_item(
    env, monkeypatch, total, lane, category, reason
):
    ocr = Mock(side_effect=AssertionError("OCR disabled"))
    monkeypatch.setattr(document_text, "_ocr", ocr)
    verified_schema(env)
    env.answers = [_answer, classified(category, reason)]
    assert (await env.ai.probe())["vision"]
    row = item(1, "", image=True)
    original = [f"opaque-image-{i}" for i in range(total)]
    row["nodes"][0]["images"] = original.copy()
    result = await env.ai.pick("qwen", [[row]], "", True, lambda: True, lane=lane, image_ocr=False)
    assert result["ids"] == result["_screened"] == ["opaque-1"]
    assert result["_rejected"] == {}
    assert row["nodes"][0]["images"] == original
    ocr.assert_not_called()
    assert not env.gpt.complete.called
    text, *pictures = env.requests[-1][1]["content"]
    assert len(pictures) == 5
    [[record]] = json.loads(text["text"])["groups"]
    assert record["nodes"][0]["images"] == [1, 2, 3, 4, 5]
    expected = [round(i * (total - 1) / 4) for i in range(5)]
    assert [call.args[1] for call in env.cache.image.call_args_list] == [original[i] for i in expected]
    if total > 5:
        assert record["image_count"] == total and record["sample_positions"] == [i + 1 for i in expected]
        assert record["nodes"][0]["unsampled"] == total - 5
    assert "opaque-image" not in text["text"]


async def test_unsampled_ocr_privacy_and_deferred_image_are_accounted_for_separately(env, monkeypatch):
    ocr = Mock(side_effect=[""] * 5 + ["账号 123456789"] + [""] * 5)
    monkeypatch.setattr(document_text, "_ocr", ocr)
    rows = [item(i, "", image=True) for i in range(3)]
    rows[0]["nodes"][0]["images"] = ["a"] * 9
    rows[1]["nodes"][0]["images"] = ["b"] * 5
    env.gpt_answer = classified("聊天截图", "神回复")
    result = await env.run("gpt", rows, vision=True)
    assert result["_rejected"] == {"opaque-0": "privacy"}
    assert result["_screened"] == result["ids"] == ["opaque-1"]
    assert ocr.call_count == 11
    assert len(env.gpt.complete.call_args.args[0][1]["content"]) == 6


async def test_dynamic_joke_needs_multiple_clean_views_and_actual_movement(env, monkeypatch):
    gif = io.BytesIO()
    Image.new("RGB", (40, 40), "red").save(
        gif, "GIF", save_all=True, append_images=[Image.new("RGB", (40, 40), "green")]
    )
    env.cache.image.return_value = (gif.getvalue(), "image/gif")
    ocr = Mock(side_effect=["", "QQ 12345678"])
    monkeypatch.setattr(document_text, "_ocr", ocr)
    row = item(1, "", image=True)
    assert (await env.run("gpt", [row], vision=True))["_rejected"] == {"opaque-1": "privacy"}
    assert not env.gpt.complete.called
    env.gpt_answer = classified("动态梗图", "动作反差")
    result = await env.ai.pick("gpt", [[row]], "", True, lambda: True, image_ocr=False)
    assert result["ids"] == ["opaque-1"] and ocr.call_count == 2
    assert _decode(env.gpt_answer, {1: ("fake", "image", True)}) == SKIP


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        ("纯反应", "reaction"),
        ("普通内容", "ordinary"),
        ("缺少笑点", "weak_joke"),
        ("缺少槽点", "weak_joke"),
        ("仅插画", "illustration"),
        ("不宜转发", "unsuitable"),
    ],
)
def test_only_fixed_skip_codes_reach_diagnostics(reason, code):
    result = _decode(json.dumps(dict(LEGACY_SKIP, reason=reason)), {}, diagnostics=True)
    assert result == dict(SKIP, skip_code=code, is_reaction=code == "reaction")
    with pytest.raises(RelayAIError):
        _decode(json.dumps(dict(LEGACY_SKIP, reason=reason + "额外说明")), {}, diagnostics=True)
