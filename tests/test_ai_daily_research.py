import json
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.core.ai_daily import NoImportantNews
from packages.core.ai_daily_research import ResearchCollector, verified_date
from packages.core.ai_daily_sources import Edition, FeedUnavailable, Story
from packages.core.config import Settings
from packages.core.link_reader import LinkReadUnavailable, Page
from packages.core.llm import LLMUnavailable

DAY = date(2031,1,5)
NOW = datetime(2031,1,5,2,0,tzinfo=timezone.utc)
TEXT = "The publisher announced a substantially improved model and explained its availability and limitations. " * 3


def entry(name, *, event=None, **changes):
    return {"title":name,"url":"https://news.example.org/"+name,"published_date":"2031-01-05",
            "date_evidence":"January 4, 2031","event_key":event or name+"-release","section":"模型",**changes}


def make(tmp_path, entries, *, sources=None):
    settings = Settings(_env_file=None,data_dir=tmp_path)
    llm = SimpleNamespace(configured=True,complete_message=AsyncMock(return_value={
        "web_search_used":True,"web_sources":[{"url":url} for url in (sources or [item["url"] for item in entries])],
        "content":json.dumps({"stories":entries}),
    }))
    reader = SimpleNamespace(read=AsyncMock(side_effect=lambda url: Page(url,"Actual publisher title",TEXT,published_at="2031-01-04T10:00:00Z")))
    fallback = AsyncMock(return_value=Edition(DAY,(Story("行业","备用新闻",TEXT,"https://fallback.example.org/news"),),("fallback",)))
    collector = ResearchCollector(settings,llm,reader=reader,fallback=fallback,clock=lambda:NOW.timestamp())
    return collector,llm,reader,fallback


async def test_research_uses_actual_retrieved_urls_body_and_publication_date(tmp_path):
    entries = [entry("model-a",related="https://docs.example.org/model-a")]
    collector,llm,reader,fallback = make(tmp_path,entries,sources=[entries[0]["url"],entries[0]["related"]])
    result = await collector(DAY,previous_titles=("已报道的旧事件",))
    assert len(result.stories) == 1
    story = result.stories[0]
    assert story.title == "Actual publisher title" and story.text == TEXT
    assert story.published_date == "2031-01-04" and story.related == entries[0]["related"]
    assert story.event_key == "model-a-release"
    kwargs = llm.complete_message.await_args.kwargs
    assert kwargs["web_search"] and kwargs["include_web_sources"] and kwargs["reasoning_effort"] == "high"
    payload = json.loads(llm.complete_message.await_args.args[0][1]["content"])
    assert payload["previous_titles"] == ["已报道的旧事件"]
    fallback.assert_not_awaited()
    reader.read.assert_awaited_once_with(entries[0]["url"])


async def test_fabricated_private_duplicate_and_previous_sources_are_not_read(tmp_path):
    entries = [entry("one",event="same-event"),entry("two",event=" SAME-EVENT "),entry("old"),
               entry("fake"),entry("private",url="http://127.0.0.1/secret")]
    collector,_,reader,_ = make(tmp_path,entries,sources=[item["url"] for item in entries if item["title"] != "fake"])
    result = await collector.research(DAY,{entries[2]["url"]})
    assert [story.url for story in result.stories] == [entries[0]["url"]]
    reader.read.assert_awaited_once_with(entries[0]["url"])


async def test_old_future_and_undated_articles_cannot_be_laundered_by_model_date(tmp_path):
    entries = [entry(name) for name in ("fresh","old","future","undated")]
    collector,_,reader,_ = make(tmp_path,entries)
    published = {"fresh":"2031-01-04", "old":"2030-10-01", "future":"2031-01-06T00:00:00Z", "undated":""}
    reader.read.side_effect = lambda url: Page(url,"标题",TEXT,published_at=published[url.rsplit("/",1)[1]])
    result = await collector.research(DAY)
    assert len(result.stories) == 1 and result.stories[0].url.endswith("fresh")


async def test_one_unavailable_page_does_not_discard_other_verified_news(tmp_path):
    entries = [entry("a"),entry("b")]
    collector,_,reader,fallback = make(tmp_path,entries)
    reader.read.side_effect = [LinkReadUnavailable("blocked"),Page(entries[1]["url"],"标题",TEXT,published_at="2031-01-04")]
    result = await collector(DAY)
    assert len(result.stories) == 1 and result.stories[0].url.endswith("b")
    fallback.assert_not_awaited()


async def test_no_search_or_network_failure_uses_explicit_fallback(tmp_path):
    collector,llm,reader,fallback = make(tmp_path,[entry("a")])
    llm.complete_message.return_value["web_search_used"] = False
    result = await collector(DAY)
    assert "备用资讯源" in result.attribution and collector.stats["fallback"]
    reader.read.assert_not_awaited()
    llm.complete_message.side_effect = LLMUnavailable("network")
    assert (await collector(DAY)).stories
    assert fallback.await_count == 2


async def test_no_important_news_is_not_replaced_with_filler(tmp_path):
    collector,llm,_,fallback = make(tmp_path,[entry("a")])
    llm.complete_message.return_value["content"] = '{"stories":[]}'
    with pytest.raises(NoImportantNews):
        await collector(DAY)
    fallback.assert_not_awaited()


async def test_exhausted_daily_budget_uses_fallback_without_calling_gpt(tmp_path):
    collector,llm,reader,fallback = make(tmp_path,[entry("a")])
    result = await collector(DAY,allow_research=False,previous_titles=("已报道的旧事件",))
    assert result.stories and "备用资讯源" in result.attribution
    assert collector.stats["fallback"]
    llm.complete_message.assert_not_awaited()
    reader.read.assert_not_awaited()
    fallback.assert_awaited_once_with(DAY,(),partial=True,previous_titles=("已报道的旧事件",))


async def test_revocation_prevents_further_reads_and_fallback(tmp_path):
    collector,llm,reader,fallback = make(tmp_path,[entry("a")])
    permitted = [True]
    original = llm.complete_message.return_value
    async def discover(*args,**kwargs):
        permitted[0] = False
        return original
    collector.allowed = lambda: permitted[0]
    llm.complete_message.side_effect = discover
    with pytest.raises(FeedUnavailable):
        await collector(DAY)
    reader.read.assert_not_awaited()
    fallback.assert_not_awaited()


def test_visible_publication_date_must_be_present_and_parseable():
    page = Page("https://example.org/news","标题","Published January 4, 2031\n"+TEXT)
    assert verified_date(page,"January 4, 2031",NOW) == date(2031,1,4)
    assert verified_date(page,"January 5, 2031",NOW) is None
    assert verified_date(page,"yesterday",NOW) is None
    assert verified_date(Page(page.url,page.title,TEXT,published_at="2031-01-05T02:10:00Z"),"",NOW) is None
