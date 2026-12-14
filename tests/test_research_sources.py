"""Page verification is driven by issued search results, never a list of known subjects."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from packages.core.link_reader import LinkReadUnavailable, Page
from packages.core.research_sources import MAX_PAGES, verify_pages
from packages.core.search_evidence import canonical_url
from packages.core.websearch import SearchResult


def request(decisions=('{"read":[2,1]}',)):
    settings = SimpleNamespace(group_chat_thinking="enabled", websearch_enabled=True, linkreader_enabled=True)
    model = SimpleNamespace(complete=AsyncMock(side_effect=decisions))
    reader = SimpleNamespace(read=AsyncMock(side_effect=lambda url, **kw: Page(url, "index", "页面正文 " + url[-1])))
    sources = {i: SearchResult(f"第{i}本的标题", f"https://books.example/page/{i}", "") for i in range(1,6)}
    queries = {canonical_url(row.url): ("主题", f"关键词 {i}") for i,row in sources.items()}
    return SimpleNamespace(integrated_group=True, permitted=lambda: True, sources=sources, opened_pages=set(),
                           failed_pages=set(),
                           queries={"关键词"}, page_queries=queries, bundle=None, set_results=Mock(),
                           chat=SimpleNamespace(link_reader=reader, llm=model, settings=settings),
                           feature=lambda key, default: default, tool_remaining=lambda *a: 7)


async def test_only_fresh_public_ids_can_be_selected_and_the_model_gets_no_raw_urls():
    turn = request(('{"read":[99,"4",true,3,3,1,2]}',))
    await verify_pages(turn)
    prompt = turn.chat.llm.complete.await_args.args[0]
    assert "https://" not in str(prompt)
    assert "第3本" in str(prompt) and "第3本" not in prompt[0]["content"]
    assert json.loads(prompt[-1]["content"])["limit"] == 2
    assert turn.opened_pages == {3, 1}
    assert [c.args[0] for c in turn.chat.link_reader.read.await_args_list] == [turn.sources[i].url for i in (3,1)]
    assert turn.chat.link_reader.read.await_args_list[0].kwargs == {"query": "关键词 3"}
    topic, query, rows = turn.set_results.call_args.args
    assert (topic,query) == ("主题", "关键词 3")
    assert all(row.direct and row.text.startswith("页面正文") and not row.summary for row in rows)


@pytest.mark.parametrize("choice", ['{"read":[404,"https://invented.example/"]}', '{"read":[]}', "only a title", "[]"])
async def test_invalid_or_empty_selections_never_get_fabricated_bodies(choice):
    turn = request((choice,))
    await verify_pages(turn)
    turn.chat.link_reader.read.assert_not_awaited()
    turn.set_results.assert_not_called()


@pytest.mark.parametrize("denied", ["permission", "no_time", "websearch", "linkreader", "different_backend"])
async def test_never_read_when_not_authorized(denied):
    turn = request()
    turn.permitted = lambda: denied != "permission"
    turn.tool_remaining = lambda *args: 0 if denied == "no_time" else 5
    turn.integrated_group = denied != "different_backend"
    turn.feature = lambda key, default: key != denied
    await verify_pages(turn)
    turn.chat.llm.complete.assert_not_awaited()
    turn.chat.link_reader.read.assert_not_awaited()


@pytest.mark.parametrize("case", ["empty", "error", "revoked"])
async def test_no_evidence_from_title_or_failed_read(case):
    turn = request()
    async def read(url, **kw):
        if case == "error":
            raise LinkReadUnavailable("读取失败")
        if case == "revoked":
            turn.permitted = lambda: False
        return Page(url, "页面标题", "" if case == "empty" else "正文")
    turn.chat.link_reader.read.side_effect = read
    await verify_pages(turn)
    assert turn.failed_pages == turn.opened_pages == {1, 2}
    turn.set_results.assert_not_called()


async def test_one_turn_has_a_shared_limit_and_never_reads_the_same_page_twice():
    turn = request(('{"read":[3,1]}', '{"read":[1,2,4]}'))
    await verify_pages(turn)
    await verify_pages(turn)
    await verify_pages(turn)
    assert turn.opened_pages == {3,1,2}
    assert turn.chat.link_reader.read.await_count == MAX_PAGES
    assert turn.chat.llm.complete.await_count == 2


async def test_user_level_page_tool_shares_automatic_budget_and_failed_attempts(tmp_path):
    from packages.core.chat import ConversationScope, ChatService
    from packages.core.config import Settings
    from packages.core.cs_memory import CsCoverage
    from packages.core.db import Database
    from packages.core.knowledge import KnowledgeTurn
    from packages.core.websearch import SearchClient

    s = Settings(_env_file=None, data_dir=tmp_path, bot_qq=8, allowed_groups="10", websearch_enabled=True,
                 llm_model="deepseek-v4.1-flash-1017", llm_api_key="test", group_chat_thinking="enabled",
                 llm_base_url="https://ws-tests.cn-beijing.maas.aliyuncs.com/compatible-mode/v1")
    chat = ChatService(s, Database(s.database_path), request().chat.llm, search=SearchClient(s))
    chat.link_reader = SimpleNamespace(read=AsyncMock(side_effect=LinkReadUnavailable("未读到正文")))
    turn = KnowledgeTurn(chat, ConversationScope(8, "group", 10), "请查展览的时间", CsCoverage())
    turn.remember_pages(request().sources.values(), "展览", "展览 时间")
    await verify_pages(turn)
    assert turn.opened_pages == turn.failed_pages == {1, 2}
    with pytest.raises(LinkReadUnavailable):
        await turn.dispatch("read_webpage", {"source_id": 3})
    for number in (1, 4):
        result = await turn.dispatch("read_webpage", {"source_id": number})
        assert "gap" in result
    assert not any(s["function"]["name"] == "read_webpage" for s in turn.offer(await turn.schemas()))
    assert chat.link_reader.read.await_count == MAX_PAGES == len(turn.failed_pages)
