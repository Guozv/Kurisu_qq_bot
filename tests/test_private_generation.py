"""Private generation controls must not change other model requests."""
import json

import httpx
import pytest

from packages.core.chat import ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.llm import LLMClient, LLMUnavailable


def make_client(tmp_path, **overrides):
    settings = Settings(
        _env_file=None, data_dir=tmp_path, websearch_auto=False,
        llm_base_url="https://model.test/v1", llm_model="chosen-model", **overrides,
    )
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {
            "content": "final answer", "reasoning_content": "not returned to the caller",
        }}]})

    return settings, requests, LLMClient(settings, transport=httpx.MockTransport(respond))


async def test_default_request_leaves_provider_thinking_unspecified(tmp_path):
    _, requests, client = make_client(tmp_path)
    answer = await client.complete([{"role": "user", "content": "hello"}])

    assert answer == "final answer"
    assert requests[0]["model"] == "chosen-model"
    assert "thinking" not in requests[0]


@pytest.mark.parametrize("mode", ["enabled", "disabled"])
async def test_explicit_thinking_mode_uses_documented_wire_option(tmp_path, mode):
    _, requests, client = make_client(tmp_path)
    await client.complete([{"role": "user", "content": "hello"}], thinking=mode)

    assert requests[0]["thinking"] == {"type": mode}
    assert requests[0]["model"] == "chosen-model"


@pytest.mark.parametrize("invalid", ["auto", "provider_default", "", False, {}])
async def test_invalid_thinking_mode_fails_without_sending_request(tmp_path, invalid):
    _, requests, client = make_client(tmp_path)
    with pytest.raises(LLMUnavailable):
        await client.complete([{"role": "user", "content": "private text"}], thinking=invalid)
    assert requests == []


async def test_private_controls_do_not_leak_to_two_groups_or_utility_summaries(tmp_path):
    settings, requests, client = make_client(
        tmp_path, private_chat_temperature=0.95, private_chat_thinking="disabled", chat_keep_turns=1,
    )
    chat = ChatService(settings, Database(settings.database_path), client)
    private = ConversationScope(800, "private", 900)

    await chat.reply(private, 900, "owner", "first private turn")
    await chat.reply(ConversationScope(800, "group", 100), 901, "one", "group one")
    await chat.reply(ConversationScope(800, "group", 200), 902, "two", "group two")
    await chat.reply(private, 900, "owner", "second private turn")
    # The second private turn compacts the oldest turn, then Gmail gets its own
    # stateless summary call through the same client object.
    await client.summarize("mail body")

    assert len(requests) == 6
    for index in (0, 3):
        assert requests[index]["thinking"] == {"type": "disabled"}
        assert requests[index]["temperature"] == 0.95
    for index in (1, 2):
        assert "thinking" not in requests[index]
        assert requests[index]["temperature"] == 0.7
    for index in (4, 5):
        assert "thinking" not in requests[index]
        assert requests[index]["temperature"] == 0.2


async def test_private_provider_default_can_adjust_temperature_without_thinking_option(tmp_path):
    settings, requests, client = make_client(
        tmp_path, private_chat_temperature=0.85, private_chat_thinking="provider_default",
    )
    chat = ChatService(settings, Database(settings.database_path), client)
    await chat.reply(ConversationScope(800, "private", 900), 900, "owner", "hello")

    assert requests[0]["temperature"] == 0.85
    assert "thinking" not in requests[0]


async def test_group_controls_apply_only_to_groups_and_do_not_leak_to_private_or_summaries(tmp_path):
    settings, requests, client = make_client(
        tmp_path,
        private_chat_temperature=0.95,
        private_chat_thinking="provider_default",
        group_chat_temperature=0.9,
        group_chat_thinking="disabled",
        chat_keep_turns=1,
    )
    chat = ChatService(settings, Database(settings.database_path), client)
    group = ConversationScope(800, "group", 100)

    await chat.reply(ConversationScope(800, "private", 900), 900, "owner", "private hello")
    await chat.reply(group, 901, "one", "first group turn")
    await chat.reply(group, 901, "one", "second group turn")
    await client.summarize("mail body")

    assert len(requests) == 5
    # Index 0: private turn uses private controls only.
    assert requests[0]["temperature"] == 0.95
    assert "thinking" not in requests[0]
    # Index 1, 2: group turns use group controls.
    for index in (1, 2):
        assert requests[index]["temperature"] == 0.9
        assert requests[index]["thinking"] == {"type": "disabled"}
    # Compaction uses its own short-output setting; Gmail preserves provider behavior.
    assert requests[3]["temperature"] == requests[4]["temperature"] == 0.2
    assert requests[3]["thinking"] == {"type": "disabled"}
    assert "thinking" not in requests[4]
