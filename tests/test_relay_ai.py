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

SELECT = '{"ids":[1],"score":85,"reason":"幽默"}'


def item(n, text, *, uid="81239123", reply="", image=False, **kw):
    return {
        "id": f"opaque-{n}",
        "gid": "71829343",
        "mid": str(n),
        "uid": uid,
        "name": "名字甲",
        "at": float(n),
        "reply": str(reply),
        "kind": "mixed" if image else "text",
        "nodes": [dict(speaker=uid, text=text, images=["secret-image"] if image else [])],
        **kw,
    }


def test_threads():
    rows = [
        item(1, "奶茶怎么卖"),
        item(2, "学校停电了"),
        item(3, "按桶算", uid="7707", reply=1),
        item(4, "学校来电了", uid="8808"),
        item(5, "哈哈", uid="9321", reply=3),
        item(6, "", image=True),
        item(7, "学校公告", kind="forward"),
        item(8, "不要看", excluded=True),
        item(9, "缺图", incomplete=True),
        item(1000, "奶茶怎么卖", reply=1),
    ]
    parts = cluster(rows[::-1])
    assert sorted(tuple(r["mid"] for r in group) for group in parts) == [
        ("1", "3", "5"),
        ("1000",),
        ("2", "4"),
        ("6",),
        ("7",),
    ]
    history = [item(i, "火星降落") for i in range(82)]
    assert sorted(map(len, cluster(history))) == [2, 40, 40]
    assert len(cluster([item(2, "周末野营"), item(3, "周末野营", gid="77")])) == 2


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
        requests=[],
        answers=[],
        active=True,
        cache=SimpleNamespace(image=Mock(return_value=_image())),
    )

    async def handle(req):
        messages = json.loads(req.content)["messages"]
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
        return SELECT

    e.gpt = SimpleNamespace(configured=True, complete=AsyncMock(side_effect=gpt))
    e.chat = SimpleNamespace(gpt_llm=e.gpt)
    e.hybrid = AuxiliaryModelRouter(s, db, transport=httpx.MockTransport(handle))
    e.personal = SimpleNamespace(metrics=agent_metrics.Metrics(s, db))
    e.ai = RelayAI(e, e.cache)

    async def run(model="qwen", rows=None, *, vision=False, standard="偏爱冷笑话"):
        return await e.ai.pick(model, [rows or [item(1, "冷笑话")]], standard, vision, lambda: e.active)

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
    rows = [
        item(1, "名字甲你又来了", image=True),
        item(2, "这是梗", reply=1),
        item(3, "API_KEY=UNSAFE"),
        item(4, "密码藏在图片里", image=True),
        item(5, "验证码 12 34 56"),
        item(6, "test-local-secret"),
        item(7, "hidden", excluded=True),
    ]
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
    assert len(payload["groups"][0]) == 2
    assert payload["groups"][0][1]["reply"] == 1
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
        SELECT.replace("85", "85.0"),
        SELECT.replace("幽默", "梗图"),
        SELECT.replace("幽默", "rewrite"),
        SELECT.replace("{", '{"ids":[],'),
        SELECT.replace("{", '{"rewrite":"caption",'),
        SELECT + "more",
        "{}",
        '{"ids":[],"score":1,"reason":"不推荐"}',
    ],
)
def test_strict_ordinals(raw):
    with pytest.raises(RelayAIError):
        _decode(raw, {1: (1, "first", False), 2: (2, "other-group", False)})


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


def test_reply_order_and_interleaved_question():
    rows = [
        item(1, "奶茶怎么卖？"),
        item(2, "学校停电了", uid="6886"),
        item(3, "按桶算", uid="2222", reply=1, at=1),
        item(4, "奶茶能包月吗？", uid="3333"),
    ]
    assert sorted(tuple(r["mid"] for r in group) for group in cluster(rows[::-1])) == [
        ("1", "3", "4"),
        ("2",),
    ]
