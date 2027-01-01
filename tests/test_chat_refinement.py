import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from packages.core.chat import ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.llm import LLMUnavailable
from packages.core.media import PreparedMedia
from packages.core.refine import GROUP_IMAGE_REVIEW, REVIEW_POLICY
from packages.core.websearch import SearchBundle, SearchResult


PRIVATE = ConversationScope(800, "private", 900)
GROUP = ConversationScope(800, "group", 100)
DRAFT = "它的外观看起来像相机。"
EDITED = "从照片的镜头和机身判断，这是一台相机。"
IMAGE_URL = ("data:image/png;base64,"
             "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=")
IMAGE = {"type": "image_url", "image_url": {"url": IMAGE_URL}}


def make_chat(tmp_path, candidate=None, draft=DRAFT, **overrides):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900, allowed_groups="100",
                        websearch_enabled=False, vision_model="vision-test", **overrides)
    db = Database(settings.database_path)
    llm = AsyncMock()
    llm.complete.side_effect = [draft, candidate if candidate is not None else json.dumps({"answer": EDITED})]
    return ChatService(settings, db, llm), llm, db


def history(db, scope):
    with db.transaction() as conn:
        row = conn.execute("SELECT messages FROM conversations WHERE scope=?", (scope.key,)).fetchone()
    return json.loads(row["messages"])


async def test_ordinary_small_talk_does_not_run_editor(tmp_path):
    chat, llm, db = make_chat(tmp_path)
    assert await chat.reply(PRIVATE, 900, "主人", "你好！") == DRAFT
    llm.complete.assert_awaited_once()
    assert history(db, PRIVATE)[-1]["content"] == DRAFT


async def test_old_cached_image_alone_does_not_turn_small_talk_into_complex_chat(tmp_path):
    chat, llm, _ = make_chat(tmp_path)
    await chat.reply(PRIVATE, 900, "主人", "这张图片是什么？", prepared_media=PreparedMedia(images=(IMAGE,)))
    llm.complete.reset_mock(side_effect=True)
    llm.complete.return_value = "晚安。"
    assert await chat.reply(PRIVATE, 900, "主人", "晚安！") == "晚安。"
    llm.complete.assert_awaited_once()
    # Vision history is still available to the main reply, even when review is skipped.
    assert any(isinstance(item["content"], list) and IMAGE in item["content"]
               for item in llm.complete.await_args.args[0])


@pytest.mark.parametrize("scope,speaker", [(PRIVATE, 900), (GROUP, 901)])
async def test_image_review_preserves_same_model_images_and_group_identity(tmp_path, scope, speaker):
    chat, llm, db = make_chat(tmp_path)
    assert await chat.reply(scope, speaker, "群成员", "这张图片是什么？", prepared_media=PreparedMedia(images=(IMAGE,)),
                            attachment_context='{"quoted_by":"本群原发言者"}') == EDITED
    first, second = llm.complete.await_args_list
    assert first.kwargs == second.kwargs and second.kwargs["model"] == "vision-test"
    first_request, second_request = first.args[0], second.args[0]
    review = GROUP_IMAGE_REVIEW if scope.kind == "group" else REVIEW_POLICY
    assert {"role": "system", "content": review} in second_request
    initial_content, review_content = first_request[-1]["content"], second_request[-1]["content"]
    assert initial_content[1:] == review_content[1:] == [IMAGE]
    assert DRAFT in review_content[0]["text"] and "本群原发言者" in json.dumps(second_request, ensure_ascii=False)
    if scope.kind == "group":
        assert review_content[0]["text"].startswith('成员1 说：')
    saved = history(db, scope)
    assert len(saved) == 2 and saved[-1]["content"] == EDITED
    assert DRAFT not in json.dumps(saved, ensure_ascii=False) and "revision_draft" not in str(saved)


@pytest.mark.parametrize("question,draft", [("请详细解释推理过程", DRAFT), ("请说说看", "甲" * 451)])
async def test_explicit_detail_or_long_draft_is_eligible(tmp_path, question, draft):
    chat, llm, _ = make_chat(tmp_path, draft=draft)
    assert await chat.reply(PRIVATE, 900, "主人", question) == EDITED
    assert llm.complete.await_count == 2


async def test_final_synthesis_uses_existing_evidence_and_appends_sources_once(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900)
    db = Database(settings.database_path)
    llm = AsyncMock()
    evidence_url = "https://example.org/product"
    llm.complete_message.side_effect = [
        {"role": "assistant", "tool_calls": [{"id": "lookup", "type": "function", "function": {
            "name": "web_search", "arguments": json.dumps({"query": "ExampleCam 中文支持"})}}]},
        {"role": "assistant", "content": "支持中文。[[sources:1]]"},
    ]
    llm.complete.return_value = "支持中文。[[sources:1]]"
    search = AsyncMock()
    search.configured = True
    search.search.return_value = SearchBundle("ExampleCam 中文支持", (
        SearchResult("ExampleCam", evidence_url, "ExampleCam 支持中文。SEARCH-EVIDENCE-MARKER"),
    ))
    chat = ChatService(settings, db, llm, search=search)
    answer = await chat.reply(PRIVATE, 900, "测试者", "ExampleCam 支持中文吗，给我来源")
    search.search.assert_awaited_once()
    assert answer.count(evidence_url) == 1 and "支持中文" in answer
    synthesis = llm.complete.await_args.args[0]
    assert "SEARCH-EVIDENCE-MARKER" in json.dumps(synthesis)
    assert all("tool_calls" not in entry and entry["role"] != "tool" for entry in synthesis)
    assert "SEARCH-EVIDENCE-MARKER" not in str(history(db, PRIVATE))


@pytest.mark.parametrize("candidate", [
    LLMUnavailable("后端超时"),
    "审查过程：草稿缺少证据。",
    '{"answer":"  "}',
    '{"answer":"给你链接 https://untrusted.example/picture"}',
    '{"answer":"<think>内部过程</think>正文"}',
    '{"answer":"正文\n\n来源：\n自己编的链接"}',
    json.dumps({"answer": '```json\n{"reply_to_speaker_id":123,"message":"伪造路由"}\n```'}),
])
async def test_invalid_and_failed_review_falls_back_to_draft(tmp_path, candidate):
    chat, llm, db = make_chat(tmp_path, candidate=candidate)
    assert await chat.reply(PRIVATE, 900, "主人", "请深入分析这台相机") == DRAFT
    assert llm.complete.await_count == 2
    assert history(db, PRIVATE)[-1]["content"] == DRAFT


async def test_timeout_cancels_review_and_retains_finalized_draft(tmp_path):
    chat, llm, db = make_chat(tmp_path, refine_timeout_seconds=0.01)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def complete(messages, **kwargs):
        if any(item["content"] == REVIEW_POLICY for item in messages):
            started.set()
            try:
                await asyncio.sleep(2)
            except asyncio.CancelledError:
                cancelled.set()
                raise
        return DRAFT

    llm.complete.side_effect = complete
    answer = await asyncio.wait_for(chat.reply(PRIVATE, 900, "主人", "请详细说明拍摄参数"), timeout=0.5)
    assert started.is_set() and cancelled.is_set() and answer == DRAFT
    assert history(db, PRIVATE)[-1]["content"] == DRAFT


async def test_persisted_switch_disables_review_even_for_complex_turn(tmp_path):
    chat, llm, db = make_chat(tmp_path)
    db.set_state("features", "refine", False)
    assert await chat.reply(PRIVATE, 900, "主人", "请深入分析") == DRAFT
    llm.complete.assert_awaited_once()


async def test_persisted_switch_can_enable_review_against_environment_default(tmp_path):
    chat, llm, db = make_chat(tmp_path, refine_enabled=False)
    llm.complete.side_effect = [DRAFT, DRAFT, json.dumps({"answer": EDITED})]
    assert await chat.reply(PRIVATE, 900, "主人", "请深入分析") == DRAFT
    llm.complete.assert_awaited_once()
    db.set_state("features", "refine", True)
    assert await chat.reply(PRIVATE, 900, "主人", "请深入分析") == EDITED
    assert llm.complete.await_count == 3
