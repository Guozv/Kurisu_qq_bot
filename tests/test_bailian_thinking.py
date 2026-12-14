import json

import httpx
import pytest

from packages.core.config import Settings
from packages.core.llm import LLMClient, LLMUnavailable

MODEL = "deepseek-v4.1-flash-1017"
HOST = "ws-test.cn-beijing.maas.aliyuncs.com"
BASE = f"https://{HOST}/compatible-mode/v1"
MESSAGES = [{"role": "user", "content": "hello"}]


def make_client(base=BASE, model=MODEL, reply=None):
    settings = Settings(
        _env_file=None, llm_base_url=base, llm_model=model, llm_api_key="test-key",
        llm_token_parameter="max_completion_tokens", llm_temperature_enabled=True,
    )
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"choices": [{"message": reply or {"content": "ok"}}]})

    return LLMClient(settings, transport=httpx.MockTransport(respond)), requests


@pytest.mark.parametrize(("base", "mode", "expected"), [
    (BASE, "enabled", True),
    (BASE + "/", "disabled", False),
    ("https://WS-demo-1.ap-southeast-1.maas.aliyuncs.com:443/compatible-mode/v1", "disabled", False),
])
async def test_workspace_sends_top_level_boolean(base, mode, expected):
    client, requests = make_client(base)
    assert await client.complete(MESSAGES, thinking=mode) == "ok"

    (request,) = requests
    assert request.method == "POST" and request.url == base.rstrip("/") + "/chat/completions"
    payload = json.loads(request.content)
    assert payload["enable_thinking"] is expected
    assert "thinking" not in payload


async def test_workspace_default_omits_both_options():
    client, requests = make_client()
    await client.complete(MESSAGES)
    payload = json.loads(requests[0].content)
    assert "enable_thinking" not in payload and "thinking" not in payload


@pytest.mark.parametrize("mode", ["provider_default", "auto", False, {}])
async def test_invalid_mode_fails_before_sending(mode):
    client, requests = make_client()
    with pytest.raises(LLMUnavailable):
        await client.complete(MESSAGES, thinking=mode)
    assert not requests


@pytest.mark.parametrize(("base", "override"), [
    (BASE, "deepseek-v4.1-flash-1017-preview"),
    (BASE, "qwen-plus"),
    ("https://api.deepseek.com/v1", None),
    ("https://dashscope.aliyuncs.com/compatible-mode/v1", None),
    (BASE.replace("ws-test", "other"), None),
    (BASE.replace(HOST, "proxy." + HOST), None),
    (BASE.replace(HOST, HOST + ".example.org"), None),
    (BASE.replace(HOST, HOST + "@example.org"), None),
    (BASE.replace(HOST, "user@" + HOST), None),
    (BASE.replace(HOST, HOST + ":8443"), None),
    (BASE.replace("https:", "http:"), None),
    (BASE.replace("compatible-mode", "COMPATIBLE-MODE"), None),
    (BASE + "/other", None),
    (BASE + "?query=1", None),
    (BASE + "#fragment", None),
])
async def test_other_models_and_endpoints_keep_thinking_type(base, override):
    client, requests = make_client(base)
    await client.complete(MESSAGES, model=override, thinking="disabled")
    payload = json.loads(requests[0].content)
    assert payload["model"] == (override or MODEL)
    assert payload["thinking"] == {"type": "disabled"}
    assert "enable_thinking" not in payload


@pytest.mark.parametrize(("mode", "expected", "choice"), [
    ("enabled", True, None),
    ("disabled", False, {"type": "function", "function": {"name": "lookup"}}),
])
async def test_workspace_model_override_preserves_tool_protocol(mode, expected, choice):
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
    reply = {
        "role": "assistant", "content": None, "reasoning_content": "tool context",
        "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}],
    }
    client, requests = make_client(model="other-model", reply=reply)
    message = await client.complete_message(
        MESSAGES, model=MODEL, thinking=mode, tools=tools, tool_choice=choice,
        max_tokens=256, temperature=0.3,
    )
    assert message == reply
    assert json.loads(requests[0].content) == {
        "model": MODEL, "messages": MESSAGES, "stream": False, "max_completion_tokens": 256,
        "temperature": 0.3, "enable_thinking": expected, "tools": tools, "tool_choice": choice or "auto",
    }
