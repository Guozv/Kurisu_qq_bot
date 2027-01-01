import json
import time
from dataclasses import replace

import httpx
import pytest

from packages.core.chat import ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.search_evidence import (
    assess, canonical_url, history_projection, network_forbidden, ranked, remaining, turn_deadline,
)
from packages.core.knowledge import public_topic, simple_chat
from packages.core.vision_query import _safe_query, needs_image_search
from packages.core.websearch import SearchBundle, SearchClient, SearchResult, SearchUnavailable

MODEL = "Qwen3-Next-80B-A3B-Instruct"


@pytest.mark.parametrize("text", ["别搜，Python 现在的版本", "不用搜", "不要查", "别联网",
                                  "只在本地处理，查一下错别字", "don't search please"])
def test_hard_permission(text):
    assert network_forbidden(text)


@pytest.mark.parametrize("text", ["搜索一下这段话里的错别字：天气晴朗", "翻译下面这句话，打开链接核对原文"])
def test_editing_request_is_not_in_itself_a_network_denial(text):
    assert not network_forbidden(text)


def test_quoted_prohibition_is_not_a_current_command():
    assert not network_forbidden("请搜索书名“别搜”的出版日期")


@pytest.mark.parametrize("plain,qualified", [("今晚吃什么", "附近哪家餐馆今晚还营业"),
                                           ("明天早八", "明天早八的列车停运了吗"),
                                           ("刚下班好累", "刚下班好累，TGA 获奖了吗")])
def test_chat_bypass_only_matches_the_entire_turn(plain, qualified):
    assert simple_chat(plain) and not simple_chat(qualified)


def test_native_evidence_retains_exact_public_model_identifier():
    assert _safe_query(MODEL) == MODEL and not _safe_query("a" * 32)
    assert public_topic(MODEL + " 激活多少参数", MODEL + " active parameters") == MODEL


def test_image_acronyms_do_not_mask_entity():
    assert needs_image_search("查一下图中 UI 产品的官网")
    assert needs_image_search("图里的 PC 品牌现价多少")
    assert not needs_image_search("查图里 Sony A7 IV 的官网")


def test_source_budget_keeps_late_evidence_and_real_urls_out_of_prompt_headers():
    rows = tuple(SearchResult("测试", f"https://site{i}.example.org/a", "公开事实 " * 2000,
                              date="2026-12-01" if i == 3 else None, summary="相关摘要 " * 300)
                 for i in range(5))
    bundle = SearchBundle("测试", rows)
    for complex_request, budget in [(False, 8000), (True, 12000)]:
        raw = replace(bundle, complex_request=complex_request).context(include_source_ids=False)
        items = json.loads(raw)["results"]
        assert len(items) == 5 and all(item["source"] and item["text"] for item in items)
        assert items[3]["published_date"] == "2026-12-01" and items[3]["event_date"] is None
        assert len(raw) <= 18000 and sum(len(item["text"]) for item in items) <= budget
        assert all("url" not in item for item in items)
    assert rows[3].url in bundle.sources_text([4])
    assert rows[0].url not in bundle.sources_text([4])


def test_entity_attribute_conflict_and_publisher_limits():
    row = SearchResult("NightWatcher Q47", "https://example.org/x", "Something else")
    assert assess("NightWatch", "NightWatch Q47", [row]).state == "unverified"
    row = replace(row, title="NightWatch Q47")
    assert assess("NightWatch", "NightWatch Q47 哪天", [row]).state == "partial"
    first = replace(row, event_date="2026-10-01", text="正式发布日期 2026-10-01")
    other = replace(row, event_date="2026-10-02", text="正式发布日期 2026-10-02")
    assert assess("NightWatch", "NightWatch Q47 哪天", [first, other]).state == "conflicting"
    clones = [replace(row, url=f"https://news.example.org/{i}") for i in range(5)]
    assert len(ranked(clones, "NightWatch", "介绍")) == 2
    assert canonical_url("https://example.org/a?lang=zh&utm_source=a#b") == "https://example.org/a?lang=zh"


def test_history_is_projected_without_mutating_stored_answer():
    stored = [{"role": "assistant", "content": "3.15.1", "reply_to_speaker_id": 12,
               "evidence_meta": {"topic": "Python", "as_of": "2026-10-01"}}]
    projected = history_projection(stored)
    assert "3.15.1" not in projected[0]["content"] and "2026-10-01" in projected[0]["content"]
    assert projected[0]["reply_to_speaker_id"] == 12
    assert history_projection(stored, recall=True)[0]["content"] == stored[0]["content"] == "3.15.1"


@pytest.mark.asyncio
async def test_cache_is_scoped_bounded_and_does_not_cache_errors(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, websearch_api_key="fixture")
    requests = []
    def respond(req):
        requests.append(req)
        if len(requests) == 1:
            return httpx.Response(200, json={"results": []})
        return httpx.Response(200, json={"results": [{"title": "Python", "content": "公开资料",
                                                      "url": "https://www.python.org/"}]})
    client = SearchClient(settings, httpx.MockTransport(respond))
    a, b = ConversationScope(1, "private", 10), ConversationScope(1, "group", 10)
    with pytest.raises(SearchUnavailable):
        await client.search(a, "Python")
    first = await client.search(a, "Python")
    assert await client.search(a, "Python") is first
    await client.search(b, "Python")
    await client.search(a, "Python", refresh=True)
    client.invalidate(a)
    await client.search(a, "Python")
    assert len(requests) == 5
    assert len(client._cache) == 2


@pytest.mark.asyncio
async def test_forbidden_precedes_cache_and_tool_discovery(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, llm_model="test")
    class LLM:
        async def complete(self, messages, **kwargs):
            return "本轮没有核实。"
    class Forbidden:
        enabled = True
        async def tools(self):
            pytest.fail("forbidden tool discovery")
        async def search(self, *args, **kwargs):
            pytest.fail("forbidden search")
    chat = ChatService(settings, Database(settings.database_path), LLM(), search=Forbidden(), hltv_mcp=Forbidden())
    ans = await chat.reply(ConversationScope(1, "group", 2), 3, "测试", "别搜，HLTV 现在排第一的是谁")
    assert ("核实" in ans or "说不准" in ans) and "evidence_meta" not in ans


def test_name_is_extracted_from_the_referenced_evidence_once():
    from packages.core.search_evidence import supported_name
    row = SearchResult("官方译名", "https://example.org/game", "简体中文名称叫作空洞骑士：丝之歌。")
    bundle = SearchBundle("作品", (row,), support=(1,))
    data = dict(name="空洞骑士：丝之歌", source=1, quote=row.text)
    assert supported_name(json.dumps(data), bundle, "中文名叫什么") == ("空洞骑士：丝之歌。", (1,))
    name_row = SearchResult("范例秘书长梅某·测试 (范例秘书长)", "https://example.org/info", "梅某·测试参加会议。")
    names = SearchBundle("范例秘书长", (name_row,), support=(1,), topic="范例秘书长")
    assert supported_name("梅某·测试，明年就会换人。", names, "现任范例秘书长叫什么") == ("梅某·测试。", (1,))
    assert supported_name("凭空的名字，已经确定。", names, "现任范例秘书长叫什么") == ("", ())
    for bad in (dict(name="其他作品"), dict(quote="官网并不存在的句子"), dict(source=2)):
        assert supported_name(json.dumps(data | bad), bundle, "中文名叫什么") == ("", ())


def test_catalog_confirms_an_actual_release_on_the_requested_branch():
    from datetime import date
    from types import SimpleNamespace
    from packages.core.search_evidence import released_version
    page = SimpleNamespace(url="https://www.python.org/doc/versions/",
                           text="Python 3.18.4, released on 8 March 2030\nPython 3.18.9, planned\n"
                                "Python 3.17.8, released on 2 March 2030\nPython 3.17.9, released on 2 March 2031")
    assert released_version(page, "Python 3.17 最新补丁", date(2030, 4, 1)) == ("3.17.8", "2030-03-02")
    assert released_version(page, "Python 3.18 最新补丁", date(2030, 4, 1)) == ("3.18.4", "2030-03-08")
    page.url = "https://example.org/doc/versions/"
    assert released_version(page, "Python 3.18 最新补丁") is None


def test_turn_budget_is_monotonic_and_restored():
    with turn_deadline(1):
        assert 0 < remaining(8) <= 1
        time.sleep(.005)
        with turn_deadline(20):
            assert remaining(8) < 1
    assert remaining(8) == 8
