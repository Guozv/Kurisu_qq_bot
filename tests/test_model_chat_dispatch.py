"""Exercise task IDs at the actual model boundary with offline service fixtures."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_autoreply import _make_router
from test_chat_refinement import GROUP, IMAGE, PRIVATE, make_chat
from test_gpt_chat_backend import _completed_sse
from test_group_agent import call, research_tools, scene as scene
from test_group_images import ask, get, images, photo, setup, url
from test_url_auto_summary import _ds_response, _page

from packages.core import (
    autoreply, chat, gpt_chat, gptlang, group_agent, knowledge, refine, stickers, url_auto_summary,
)
from packages.core.chat import ConversationScope
from packages.core.media import PreparedMedia
from packages.core.model_center.tasks import TASKS


@pytest.fixture
def trace(monkeypatch):
    calls = []

    def record(client, task, **kwargs):
        assert task in TASKS
        calls.append((task, kwargs))
        return client

    for module in (chat, gpt_chat, knowledge, group_agent, autoreply, refine, stickers, url_auto_summary):
        monkeypatch.setattr(module, "bind", record)
    return calls


@pytest.mark.parametrize("automatic", [True, False])
async def test_only_switch_after_model_selects_pixels(trace, tmp_path, automatic):
    replies = [_completed_sse("REPLY")] if automatic else []
    replies.extend([get("P1"), _completed_sse("看到了。")])
    env = setup(tmp_path, photo(4), replies=replies)
    env.router.autoreply.set_enabled(101, automatic)
    assert await env.router.handle(ask("这张呢？", addressed=not automatic)) == "看到了。"
    assert [task for task, _ in trace] == (
        ["chat.judge", "chat.automatic", "chat.vision"] if automatic else ["chat.direct", "chat.vision"]
    )
    assert all(scope == {"gid": 101} for _, scope in trace)
    assert not images(env.gpt_requests[-2])
    assert images(env.gpt_requests[-1]) == [url(4)]


async def test_group_planning_verification_and_writer_share_tool_receipts(scene, trace):
    tool = research_tools(scene)
    scene.replies.extend([
        call("ranking", "hltv_ranking", limit=1),
        '{"claims":[{"id":1,"fact":"North 领跑。","passages":[],"hltv":true}]}',
        "North 领跑。",
    ])
    assert await scene.send("榜首还是他们吗？") == "North 领跑。"
    tool.call.assert_awaited_once_with("hltv_ranking", {"limit": 1}, group_id=101)
    assert [task for task, _ in trace] == ["group.plan", "group.check", "chat.direct"]


@pytest.mark.parametrize("with_image", [False, True])
async def test_refinement_keeps_original_image_route(tmp_path, trace, with_image):
    service, llm, _ = make_chat(tmp_path)
    media = PreparedMedia(images=(IMAGE,)) if with_image else None
    await service.reply(GROUP, 901, "群成员", "请详细解释推理过程", prepared_media=media)
    assert [task for task, _ in trace] == (
        ["chat.vision", "chat.vision"] if with_image else ["chat.direct", "chat.refine"]
    )
    assert all(scope == {"gid": 100} for _, scope in trace)
    assert all((IMAGE["image_url"]["url"] in str(c.args[0])) == with_image for c in llm.complete.await_args_list)


@pytest.mark.parametrize("backend", ["gpt", "deepseek"])
async def test_judge_is_scoped_and_keeps_visual_task(tmp_path, trace, backend):
    router, _, _ = _make_router(tmp_path, llm_complete=lambda *a, **kw: "REPLY",
                                gpt_complete=lambda *a, **kw: "REPLY")
    router.settings.vision_model = "vision-test"
    router.chat.backends.set_group(101, backend)
    scope = ConversationScope(800, "group", 101)
    req = ask("这个呢？", addressed=False)
    assert await autoreply.should_auto_reply(router.chat, scope, req, images=(IMAGE,))
    assert trace == [("chat.judge_vision", {"gid": 101})]


async def test_one_shot_language_backend_wins_over_default(tmp_path, monkeypatch):
    router, _, llm = _make_router(tmp_path, llm_complete=lambda *a, **kw: "单次指定")
    alternate = SimpleNamespace(complete=AsyncMock(return_value="默认选择"))

    def choose(original, task):
        assert original is llm and task == "chat.gptlang"
        return alternate

    monkeypatch.setattr(gptlang, "bind", choose)
    assert await gptlang.generate(router, mode="reply", text="示例") == "默认选择"
    assert await gptlang.generate(router, mode="reply", text="示例", backend="deepseek") == "单次指定"
    alternate.complete.assert_awaited_once()
    llm.complete.assert_awaited_once()


async def test_summary_and_sticker_retain_distinct_models(monkeypatch, trace):
    model = SimpleNamespace(configured=True, complete=AsyncMock(side_effect=[
        _ds_response(), '{"usable": true, "mood": "开心"}',
    ]))
    settings = SimpleNamespace(llm_summary_model="summary", vision_model="vision")
    result = await url_auto_summary.summarize_url_with_deepseek(model, settings, _page(), gid=101)
    assert result
    monkeypatch.setattr(stickers, "_vision_preview", lambda _: IMAGE["image_url"]["url"])
    assert await stickers.StickerVision(settings, model).classify(b"sample") == (True, "开心")
    assert trace == [("link.summary", {"gid": 101}), ("sticker.classify", {})]
    assert [c.kwargs["model"] for c in model.complete.await_args_list] == ["summary", "vision"]


async def test_private_images_do_not_inherit_a_numeric_group_override(tmp_path, trace):
    service, _, _ = make_chat(tmp_path)
    await service.reply(PRIVATE, 900, "主人", "读一下这张图", prepared_media=PreparedMedia(images=(IMAGE,)))
    assert trace == [("chat.vision", {"scope": "private"}), ("chat.vision", {"scope": "private"})]


async def test_private_use_of_shared_research_code_preserves_scope(trace):
    model = SimpleNamespace(complete=AsyncMock(return_value='{"restricted":false}'))
    turn = SimpleNamespace(
        scope=PRIVATE, question="从哪来的", queries=set(), llm=model,
        evidence_allowed=lambda: True, tool_remaining=lambda limit=2: min(limit, 2),
    )
    rows = [{"source": 1, "title": "原始公告"}]
    assert await group_agent._requested_sources(turn, rows) == rows
    assert trace == [("group.sources", {"scope": "private"})]
