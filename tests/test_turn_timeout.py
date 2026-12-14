import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from apps.qqbot.router import Request, Router
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.media import MediaRef, PreparedMedia
from packages.core.search_evidence import turn_deadline
from packages.core.websearch import SearchBundle, SearchResult


def setup(tmp_path, **options):
    config = Settings(_env_file=None, bot_qq=8, owner_qq=9, allowed_groups="10", data_dir=tmp_path,
                      refine_enabled=False, chatgpt_web_enabled=False, **options)
    db = Database(config.database_path)
    llm = AsyncMock()
    router = Router(config, db, llm=llm)
    router.chat.search = AsyncMock(configured=True)
    router.group_history = SimpleNamespace(configured=False)
    return router, llm


def request(**kwargs):
    args = {"text": "请评价这组游戏商店折扣", "addressed": True}
    return Request(bot_id=8, user_id=9, kind="group", target_id=10, **(args | kwargs))


def history(db):
    with db.transaction() as conn:
        return conn.execute("SELECT messages FROM conversations WHERE scope=?", ("8:group:10",)).fetchone()


def test_turn_budgets_reserve_generation_after_media_and_asr(tmp_path):
    router, _ = setup(tmp_path)
    assert router._turn_timeout(request()) == 35
    assert router._turn_timeout(request(attachments=(MediaRef("image"),))) == 60
    assert router._turn_timeout(request(attachments=(MediaRef("audio"),))) >= 15 + 60 + 20
    assert router._turn_timeout(request(reply_message_id=1)) >= 60
    assert router._turn_timeout(request(forward_ids=("fixture",))) >= 60
    assert router._turn_timeout(request(text="多方核实这个事实")) >= 60


async def test_slow_image_answer_survives_the_search_window(tmp_path):
    router, llm = setup(tmp_path, vision_model="vision-fixture")
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,aW1hZ2U="}}

    async def media(*args):
        await asyncio.sleep(0.1)
        return PreparedMedia(images=(image,))

    async def vision(messages, **kwargs):
        assert kwargs["model"] == "vision-fixture" and image in messages[-1]["content"]
        await asyncio.sleep(12.1)
        return {"role": "assistant", "content": "第三张卡的六折很划算。"}

    router.chat.media.prepare = media
    llm.complete_message.side_effect = vision
    llm.complete.return_value = "第三张卡的六折很划算。"
    started = time.monotonic()
    answer = await router.handle(request(attachments=(MediaRef("image", "fixture"),)))
    assert "六折" in str(answer) and time.monotonic() - started > 12
    assert llm.complete_message.await_count == 1 and not router.chat.search.search.await_count
    assert history(router.db)


async def test_soft_expiry_stops_batch_and_returns_controlled_gap(tmp_path):
    router, llm = setup(tmp_path, search_turn_seconds=0.17)
    from packages.core.chat import ConversationScope
    from packages.core.cs_memory import CsCoverage
    from packages.core.knowledge import KnowledgeTurn

    turn = KnowledgeTurn(router.chat, ConversationScope(8, "group", 10), "DemoCam 官方文档支持中文吗", CsCoverage())
    calls = [{"id": str(i), "type": "function",
              "function": {"name": "web_search", "arguments": '{"query":"DemoCam 官方文档"}'}} for i in range(2)]
    llm.complete_message.return_value = {"role": "assistant", "tool_calls": calls}

    async def delayed_search(*args, **kwargs):
        await asyncio.sleep(1)
        return SearchBundle("DemoCam", (SearchResult("DemoCam", "https://example.org", "支持中文"),))

    router.chat.search.search.side_effect = delayed_search
    llm.complete.return_value = "DemoCam 的中文支持还得看对应版本。"

    with turn_deadline(15):
        answer = await turn.run([{"role": "user", "content": "DemoCam 官方文档支持中文吗"}], {})
    assert answer.text and answer.state != "grounded"
    router.chat.search.search.assert_awaited_once()
    llm.complete.assert_awaited_once()
    assert answer.text == llm.complete.return_value


async def test_hard_timeout_cancels_work_and_does_not_commit_half_turn(tmp_path, monkeypatch):
    router, llm = setup(tmp_path, websearch_enabled=False)
    monkeypatch.setattr(router, "_turn_timeout", lambda req: 0.15)
    cancelled = asyncio.Event()

    async def hang(*args, **kwargs):
        try:
            await asyncio.sleep(5)
        finally:
            cancelled.set()

    llm.complete.side_effect = hang
    answer = await router.handle(request(text="早安"))
    assert "时限" in answer and cancelled.is_set()
    assert history(router.db) is None
    assert not router.request_locks["8:group:10"].locked()


def test_group_research_reserves_time_for_full_lookups_and_review_without_changing_private_budget(tmp_path):
    from packages.core.websearch import SearchClient
    router, _ = setup(tmp_path, group_chat_thinking="enabled", group_research_seconds=65,
                      llm_base_url="https://ws-test.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
                      llm_model="deepseek-v4.1-flash-1017", llm_api_key="test")
    router.chat.search = SearchClient(router.settings)
    assert router._turn_timeout(request()) == 90
    assert router._turn_timeout(request(reply_message_id=1)) >= 90 + 4*15
    assert router._turn_timeout(Request(8, 9, "private", 9, "你好")) == 35


async def test_waiting_for_another_speaker_does_not_spend_the_new_research_deadline(tmp_path, monkeypatch):
    from packages.core.websearch import SearchClient
    from packages.core.search_evidence import remaining
    router, _ = setup(tmp_path, group_chat_thinking="enabled",
                      llm_base_url="https://ws-test.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
                      llm_model="deepseek-v4.1-flash-1017", llm_api_key="test")
    router.chat.search = SearchClient(router.settings)
    monkeypatch.setattr(router, "_turn_timeout", lambda req: .5)
    windows = []
    async def answer(req):
        windows.append(remaining(1))
        return req.text
    monkeypatch.setattr(router, "_handle_authorized", answer)
    lock = router.request_locks.setdefault("8:group:10", asyncio.Lock())
    async with lock:
        task = asyncio.create_task(router.handle(request(text="第二个问题")))
        await asyncio.sleep(.17)
    assert await task == "第二个问题"
    assert len(windows) == 1 and windows[0] > .4
    assert not lock.locked()
