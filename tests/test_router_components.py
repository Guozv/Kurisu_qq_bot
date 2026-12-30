"""Existing integrations can still replace the router's providers and media hooks after construction."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from apps.qqbot import router
from packages.core.chat import ConversationScope
from packages.core.media import MediaRef, MediaUnavailable
from packages.core.url_auto_summary import UrlSummary
from test_autoreply import _make_router
from test_url_auto_summary import _page

GROUP = ConversationScope(800, "group", 101)


async def test_automatic_routes_use_current_provider_and_transport_hooks(tmp_path, monkeypatch):
    app, _, llm = _make_router(tmp_path)
    app.autoreply.set_enabled(101, True)
    app.url_auto_summary.update(101, {"enabled": True})
    app.link_reader.read = AsyncMock(return_value=_page())
    app._chat_turn = AsyncMock(return_value="群聊接话")
    judge = AsyncMock(return_value=True)
    summarize = AsyncMock(return_value=UrlSummary("标题", "摘要", ("文章",)))
    report = SimpleNamespace(state="sent", receipts=[], parts_sent=1)
    deliver = AsyncMock(return_value=report)
    monkeypatch.setattr(router, "should_auto_reply", judge)
    monkeypatch.setattr(router, "summarize_url_with_deepseek", summarize)
    monkeypatch.setattr(router, "send_reply", deliver)
    send = AsyncMock()
    chat = router.Request(800, 201, "group", 101, "周末要不要去爬山", addressed=False, message_id=1)
    link = router.Request(800, 201, "group", 101, "https://example.org/post", addressed=False, message_id=2)
    assert await app.handle(chat, send=send) is report
    assert await app.handle(link, send=send) is report
    judge.assert_awaited_once()
    summarize.assert_awaited_once()
    assert [call.kwargs["quote_reply"] for call in deliver.await_args_list] == [False, True]
    for call, req in zip(deliver.await_args_list, (chat, link), strict=True):
        assert call.args[1:3] == (GROUP, req) and call.args[4] is send
    send.assert_not_awaited()
    llm.complete.assert_not_awaited()


async def test_media_failure_preserves_public_hook_and_skips_generation(tmp_path):
    app, _, llm = _make_router(tmp_path)
    app.prepare_request_media = AsyncMock(side_effect=MediaUnavailable("请重新发图"))
    req = router.Request(800, 201, "group", 101, "看看这张图", attachments=(MediaRef("image", "7"),))
    assert await app.handle(req) == "请重新发图"
    app.prepare_request_media.assert_awaited_once_with(req, GROUP)
    llm.complete.assert_not_awaited()
