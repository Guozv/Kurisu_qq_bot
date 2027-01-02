"""Offline protocol tests. No Qoder SDK, credentials or model requests."""

import base64
import io
import json
from pathlib import Path

import httpx
import pytest
from PIL import Image
from pydantic import SecretStr

from packages.core.llm import LLMUnavailable, capture_usage
from packages.core.model_center.qoder import QoderClient, QoderError, compatible_catalog, valid_model_id

BASE = "http://qoder-local:18766/v1"
MESSAGES = [{"role": "user", "content": "你好"}]
TOOL = {"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}
CALL = {"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": '{"n":2}'}}
USAGE = {"prompt_tokens": 0, "completion_tokens": 16}


@pytest.fixture
def key(monkeypatch):
    # Never touch a real secret mount, even if this suite runs inside a service container.
    secret = {"value": "fake-token\n"}
    original = Path.read_text

    def read(path, *args, **kwargs):
        if path == Path("/run/secrets/kurisu-qoder"):
            if "value" not in secret:
                raise FileNotFoundError("key missing")
            return secret["value"]
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    return secret


def client(handler):
    return QoderClient(transport=httpx.MockTransport(handler))


def unexpected(request):
    pytest.fail("unexpected gateway request")


def response(message=None, usage=USAGE):
    message = message if message is not None else {"role": "assistant", "content": "  好  "}
    return httpx.Response(200, json={"choices": [{"message": message}], "usage": usage})


async def test_configuration_only_uses_mounted_key_and_tracks_rotation(key, monkeypatch):
    monkeypatch.setenv("QODER_API_KEY", "must-not-use")
    monkeypatch.setenv("QODER_BASE_URL", "https://must-not-use.test/v1")
    seen = []

    def handle(request):
        assert str(request.url) == BASE + "/models"
        assert request.method == "GET"
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={"data": [{"id": "qoder-auto"}]})

    c = client(handle)
    assert c.configured and not seen
    await c.catalog()
    key["value"] = "rotated"
    await c.catalog()
    assert seen == ["Bearer fake-token", "Bearer rotated"]
    assert "rotated" not in repr(vars(c))
    for bad in ("", "key\ninvalid", " "):
        key["value"] = bad
        assert not c.configured
    key.clear()
    assert not c.configured
    with pytest.raises(QoderError, match="not_configured"):
        await c.complete(MESSAGES, model="qoder-auto")
    assert len(seen) == 2


async def test_catalog_projects_only_valid_public_metadata(key):
    rows = [
        {
            "id": "Qwen3.8-Flash",
            "display_name": " 本地视觉 ",
            "qoder_id": "fast",
            "vision": True,
            "context_length": 64000,
            "credit_multiplier": 0.25,
            "private": "hidden",
        },
        {"id": "Qwen3.8-Flash", "display_name": "duplicate"},
        {
            "id": "text",
            "display_name": "<script>",
            "vision": "true",
            "context_length": True,
            "credit_multiplier": -5,
            "qoder_id": "bad id",
        },
        {"id": "../unsafe"},
        None,
        {"id": 1},
    ]
    c = client(lambda request: httpx.Response(200, json={"data": rows}))
    assert await c.catalog() == [
        {
            "id": "Qwen3.8-Flash",
            "name": "本地视觉",
            "qoder_id": "fast",
            "vision": True,
            "context_length": 64000,
            "credit_multiplier": 0.25,
        },
        {"id": "text", "name": "text", "vision": None, "context_length": None, "credit_multiplier": None},
    ]


@pytest.mark.parametrize("token", ["test-key", SecretStr("test-key")])
async def test_compatible_catalog_only_gets_configured_models(token):
    def handle(request):
        assert request.headers["authorization"] == "Bearer test-key"
        assert request.method == "GET" and str(request.url) == "https://models.test/compatible/v1/models"
        return httpx.Response(200, json={"data": [{"id": "org/Qwen-3:8b", "name": "Qwen"}]})

    assert await compatible_catalog(
        "https://models.test/compatible/v1/", token, transport=httpx.MockTransport(handle)
    ) == [
        {
            "id": "org/Qwen-3:8b",
            "name": "Qwen",
            "vision": None,
            "context_length": None,
            "credit_multiplier": None,
        }
    ]


@pytest.mark.parametrize(
    "url",
    [
        "",
        "/v1",
        "http://example.test",
        "file:///tmp/x",
        "https://me:password@x",
        "https://example.test?query",
        "https://example.test#private",
    ],
)
async def test_compatible_catalog_rejects_bad_base(url):
    with pytest.raises(QoderError, match="invalid_base_url"):
        await compatible_catalog(url, "test", transport=httpx.MockTransport(unexpected))


@pytest.mark.parametrize(
    "bad",
    [
        "../hi",
        "..",
        "org//model",
        "org/./model",
        "https://h",
        "a?b",
        "a#b",
        "a\nb",
        "a ",
        "a" * 129,
        "中文",
        [],
        None,
    ],
)
async def test_invalid_model_never_posted(bad, key):
    assert not valid_model_id(bad)
    with pytest.raises(QoderError, match="invalid_model"):
        await client(unexpected).complete(MESSAGES, model=bad)


async def test_stateless_chat_without_sampling_reasoning_or_host_options(key):
    seen = []

    def handle(request):
        assert str(request.url) == BASE + "/chat/completions" and request.method == "POST"
        assert request.headers["authorization"] == "Bearer fake-token"
        assert request.headers["content-type"] == "application/json"
        assert max(request.extensions["timeout"].values()) <= 180
        seen.append(json.loads(request.content))
        return response(usage=USAGE if len(seen) == 1 else {**USAGE, "prompt_tokens": True})

    c = client(handle)
    with capture_usage() as usage:
        assert (
            await c.complete(
                MESSAGES,
                model="qoder-auto",
                max_tokens=22,
                temperature=0.2,
                thinking="enabled",
                reasoning_effort="high",
            )
            == "好"
        )
        assert await c.complete_message(
            [{**MESSAGES[0], "reasoning_content": "hidden"}], model="qoder-fast"
        ) == {"role": "assistant", "content": "  好  "}
    assert usage == [(0, 16)]
    assert seen == [{"model": m, "messages": MESSAGES, "stream": False} for m in ("qoder-auto", "qoder-fast")]


async def test_function_roundtrip_and_tool_result(key):
    assistant = {"role": "assistant", "content": None, "tool_calls": [CALL]}
    tool_result = {"role": "tool", "tool_call_id": "c1", "content": "2"}
    choice = {"type": "function", "function": {"name": "lookup"}}

    def handle(request):
        data = json.loads(request.content)
        if len(data["messages"]) == 1:
            assert data["tools"] == [TOOL] and data["tool_choice"] == choice
            return response(assistant)
        assert data["messages"] == [*MESSAGES, assistant, tool_result]
        assert data["tool_choice"] == "auto"
        return response()

    c = client(handle)
    reply = await c.complete_message(MESSAGES, model="qoder-fast", tools=[TOOL], tool_choice=choice)
    assert reply == assistant
    final = await c.complete_message([*MESSAGES, reply, tool_result], model="qoder-fast", tools=[TOOL])
    assert final["content"].strip() == "好"


async def test_no_host_tools_or_undeclared_calls(key):
    with pytest.raises(QoderError, match="invalid_tool"):
        await client(unexpected).complete_message(MESSAGES, model="a", tools=[{"type": "web_search"}])
    with pytest.raises(QoderError, match="invalid_tool_call"):
        await client(lambda _: response({"tool_calls": [CALL]})).complete(MESSAGES, model="a")
    with pytest.raises(QoderError, match="tool_call_missing"):
        await client(lambda _: response()).complete_message(
            MESSAGES, model="a", tools=[TOOL], tool_choice="required"
        )


def event(delta, reason=None):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}


def sse(*events, done=True):
    body = ": keepalive\n\n" + "".join("data: " + json.dumps(e, ensure_ascii=False) + "\n\n" for e in events)
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, text=body + ("data: [DONE]\n\n" if done else "")
    )


async def test_sse_text_and_fragmented_tool_calls(key):
    def handle(request):
        body = json.loads(request.content)
        assert body["stream"] is True and body["stream_options"] == {"include_usage": True}
        if not body.get("tools"):
            return sse(
                event({"role": "assistant"}),
                event({"content": "你"}),
                event({"content": "好"}),
                event({}, "stop"),
            )
        return sse(
            event({"role": "assistant"}),
            event(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "lookup", "arguments": ""},
                        }
                    ]
                }
            ),
            event({"tool_calls": [{"index": 0, "function": {"arguments": '{"n":'}}]}),
            event({"tool_calls": [{"index": 0, "function": {"arguments": "2}"}}]}),
            event({}, "tool_calls"),
            {"choices": [], "usage": USAGE},
        )

    c = client(handle)
    with capture_usage() as usage:
        assert await c.complete(MESSAGES, model="qoder-fast", stream=True) == "你好"
        output = await c.complete_message(MESSAGES, model="qoder-fast", stream=True, tools=[TOOL])
    assert output == {"role": "assistant", "content": None, "tool_calls": [CALL]}
    assert usage == [(0, 16)]


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (sse(event({"content": "private"}), done=False), "incomplete_stream"),
        (sse(event({"content": "private"})), "incomplete_stream"),
        (sse(event({"content": "private"}), {"error": {"message": "secret", "code": 429}}), "rate_limit"),
        (
            sse(event({"content": "private"}), {"error": {"message": "secret", "code": "raw"}}),
            "upstream_error",
        ),
    ],
)
async def test_never_accept_partial_sse(key, reply, code):
    with pytest.raises(QoderError) as caught:
        await client(lambda _: reply).complete(MESSAGES, model="qoder-fast", stream=True)
    assert str(caught.value) == caught.value.code == code


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (httpx.Response(307, headers={"Location": "https://private.test/key"}), "upstream_error"),
        (httpx.Response(401, text="fake-token"), "auth_error"),
        (httpx.Response(429, text="fake-token"), "rate_limit"),
        (httpx.Response(502, text="fake-token"), "upstream_error"),
        (httpx.ReadTimeout("fake-token"), "timeout"),
        (httpx.ConnectError("fake-token"), "connection_error"),
        (httpx.Response(200, text="fake-token"), "invalid_response"),
        (httpx.Response(200, json={"choices": []}), "invalid_response"),
        (response({"content": "  "}), "empty_response"),
    ],
)
async def test_fixed_errors_without_redirects_or_retries(key, failure, code):
    seen = []

    def handle(request):
        seen.append(str(request.url))
        if isinstance(failure, Exception):
            raise failure
        return failure

    with pytest.raises(LLMUnavailable) as caught:
        await client(handle).complete(MESSAGES, model="a")
    assert seen == [BASE + "/chat/completions"]
    assert str(caught.value) == caught.value.code == code


def picture(fmt="PNG", *, animated=False, size=(2, 2), pad=0):
    output = io.BytesIO()
    with Image.new("RGB", size, "red") as red, Image.new("RGB", size, "blue") as blue:
        red.save(output, fmt, **({"save_all": True, "append_images": [blue]} if animated else {}))
    data = output.getvalue().ljust(pad, b"\x00")
    return f"data:image/{fmt.lower()};base64," + base64.b64encode(data).decode()


def images(*urls):
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "这些图片里有什么？"},
                *[{"type": "image_url", "image_url": {"url": url}} for url in urls],
            ],
        }
    ]


async def test_only_static_inline_images_are_accepted(key):
    turns = images(*(picture(fmt) for fmt in ("PNG", "JPEG", "GIF", "WEBP") * 2))

    def handle(request):
        assert json.loads(request.content)["messages"] == turns
        return response()

    assert await client(handle).complete(turns, model="visual") == "好"


@pytest.mark.parametrize(
    "url",
    [
        "https://example.test/photo.png",
        "file:///private",
        "data:image/png;base64,broken",
        "data:image/png;base64,QQ==",
        "data:image/svg+xml;base64,QQ==",
        picture().replace("image/png", "image/jpeg"),
        picture("GIF", animated=True),
        picture("WEBP", animated=True),
    ],
)
async def test_reject_remote_invalid_and_animated_images_including_tool_results(key, url):
    with pytest.raises(QoderError, match="invalid_image"):
        await client(unexpected).complete(images(url), model="visual")
    result = {"role": "tool", "tool_call_id": "c1", "content": [{"type": "input_image", "image_url": url}]}
    with pytest.raises(QoderError, match="invalid_image"):
        await client(unexpected).complete(
            [*MESSAGES, {"role": "assistant", "tool_calls": [CALL]}, result], model="visual"
        )


async def test_request_and_image_limits_precede_network(key):
    c = client(unexpected)
    mib = 1024 * 1024
    with pytest.raises(QoderError, match="image_limit"):
        await c.complete(images(*[picture()] * 9), model="vision")
    with pytest.raises(QoderError, match="image_limit"):
        await c.complete(images(picture(pad=8 * mib + 1)), model="vision")
    with pytest.raises(QoderError, match="image_limit"):
        await c.complete(images(*[picture(pad=6 * mib + 1)] * 2), model="vision")
    with pytest.raises(QoderError, match="request_too_large"):
        await c.complete([{"role": "user", "content": "你" * (7 * mib)}], model="a")


async def test_model_capabilities_only_use_explicit_metadata(key):
    entries = [
        {"id": "vision-in-name-only"},
        {"id": "two", "vision": False, "input_modalities": ["image"]},
        {"id": "three", "architecture": {"input_modalities": ["text", "image"]}},
        {"id": "four", "input_modalities": ["text"]},
        {"id": "five", "input_modalities": [None]},
    ]
    c = client(lambda _: httpx.Response(200, json={"data": entries}))
    assert [m["vision"] for m in await c.catalog()] == [None, False, True, False, None]


async def test_never_publish_echoed_bearer_in_catalog(key):
    def handle(request):
        token = request.headers["authorization"].split()[1]
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": token},
                    {"id": "prefix-" + token},
                    {"id": "safe", "name": f"Bearer {token}", "qoder_id": "bad-" + token},
                    {"id": "other", "display_name": token, "owned_by": token},
                ]
            },
        )

    for rows in (
        await client(handle).catalog(),
        await compatible_catalog(
            "https://m.test/v1", SecretStr("other-token"), transport=httpx.MockTransport(handle)
        ),
    ):
        assert [(row["id"], row["name"]) for row in rows] == [("safe", "safe"), ("other", "other")]
        assert "token" not in json.dumps(rows)


@pytest.mark.parametrize("data", [{"data": {}}, {"data": [{"id": "fake-token"}]}, {"error": "fake-token"}])
async def test_unusable_catalog_is_a_safe_error(key, data):
    with pytest.raises(QoderError) as caught:
        await client(lambda _: httpx.Response(200, json=data)).catalog()
    assert str(caught.value) in {"invalid_catalog", "upstream_error"}


async def test_reject_image_over_32_megapixels(key):
    output = io.BytesIO()
    with Image.new("1", (8001, 4000)) as picture:
        picture.save(output, "PNG")
    uri = "data:image/png;base64," + base64.b64encode(output.getvalue()).decode()
    with pytest.raises(QoderError, match="image_limit"):
        await client(unexpected).complete(images(uri), model="vision")
