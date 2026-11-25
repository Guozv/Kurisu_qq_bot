"""Smart search decisions cannot leak private scope data or fabricate verification."""
import asyncio
import copy
import json

import pytest

from packages.core.chat import ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_history import GroupContext
from packages.core.llm import LLMUnavailable
from packages.core.media import PreparedMedia
from packages.core.search_planner import _parse_plan, clean_source_footer, explicit_search_request, show_sources
from packages.core.websearch import SearchBundle, SearchResult, SearchUnavailable

PLAN = {"action": "search", "topic": "Python", "queries": ["Python 稳定版 官方发布", "Python release notes"], "reason": "temporal"}


class Model:
    def __init__(self, plan=PLAN, answer="核实后的自然回答。", failure=None):
        self.plan, self.answer, self.failure = plan, answer, failure
        self.calls = []

    async def complete(self, messages, **options):
        self.calls.append((copy.deepcopy(messages), options))
        if "SEARCH_PLAN_V1" in messages[0]["content"]:
            if self.failure == "timeout":
                await asyncio.sleep(1)
            if self.failure == "error":
                raise LLMUnavailable("safe error")
            return json.dumps(self.plan, ensure_ascii=False) if isinstance(self.plan, dict) else self.plan
        return self.answer


class Search:
    configured = True

    def __init__(self, errors=(), delay=0):
        self.calls, self.errors, self.delay = [], list(errors), delay

    async def search(self, scope, query):
        self.calls.append((scope.key, query))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.errors:
            error = self.errors.pop(0)
            if error:
                raise SearchUnavailable(error)
        return SearchBundle(query, (SearchResult("发布记录", "https://example.com/python", "UNTRUSTED-RAW-ONLY", "2020-01-01"),))


def setup(tmp_path, *, model=None, search=None, **updates):
    s = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
                 llm_model="test", llm_base_url="https://model.example/v1", **updates)
    db, model, search = Database(s.database_path), model or Model(), search or Search()
    return ChatService(s, db, model, search=search), model, search, db


@pytest.mark.parametrize("question,reason", [
    ("Python 稳定版是什么", "temporal"), ("Python 某个冷门实现的来源是什么", "uncertain"),
])
async def test_non_keyword_fact_questions_are_checked_and_sources_hidden(tmp_path, question, reason):
    chat, model, search, db = setup(tmp_path, model=Model({**PLAN, "reason": reason}))
    answer = await chat.reply(ConversationScope(800, "private", 900), 900, "PRIVATE-NICKNAME", question)
    assert search.calls == [("800:private:900", PLAN["queries"][0])]
    assert answer == "核实后的自然回答。" and "来源" not in answer
    planner = json.loads(model.calls[0][0][-1]["content"])
    assert planner["timezone"] == "Asia/Hong_Kong" and "T" in planner["current_time"]
    final = json.dumps(model.calls[-1][0], ensure_ascii=False)
    assert "UNTRUSTED-RAW-ONLY" in final and "过时" in final and "不展示来源" in final
    assert '"source": 1' not in final
    c = db.connect()
    saved = c.execute("SELECT messages FROM conversations").fetchone()[0]
    assert "UNTRUSTED-RAW-ONLY" not in saved and "SEARCH_PLAN_V1" not in saved
    assert "PRIVATE-NICKNAME" not in json.dumps(model.calls[0][0])


async def test_keywords_are_rewritten_without_exporting_private_details(tmp_path):
    chat, model, search, _ = setup(tmp_path)
    await chat.reply(ConversationScope(800, "private", 900), 900, "昵称",
                     "麻烦你帮我搜 Python 稳定版，笨蛋。我QQ是1602427689，邮箱是 secret@example.com")
    query = search.calls[0][1]
    assert query == PLAN["queries"][0]
    assert all(s not in query for s in ("笨蛋", "1602427689", "secret@example.com", "麻烦"))
    assert "1602427689" not in model.calls[0][0][-1]["content"]


@pytest.mark.parametrize("question", ["今天好累", "你好", "不要搜索，解释 Python", "without search explain Python"])
async def test_idle_chat_and_no_search_requests_skip_the_planner(tmp_path, question):
    chat, model, search, _ = setup(tmp_path)
    await chat.reply(ConversationScope(800, "private", 900), 900, "主人", question)
    assert len(model.calls) == 1 and not search.calls
    assert "没有联网核实资料" in json.dumps(model.calls[0][0], ensure_ascii=False)


@pytest.mark.parametrize("question", ["解释勾股定理", "写一首情诗", "我不知道怎么安慰朋友"])
async def test_semantic_direct_decisions_do_not_search(tmp_path, question):
    chat, model, search, _ = setup(tmp_path, model=Model({"action": "direct", "topic": None, "queries": [], "reason": "stable"}))
    await chat.reply(ConversationScope(800, "private", 900), 900, "主人", question)
    assert len(model.calls) == 2 and not search.calls


async def test_ambiguous_subject_asks_without_generating_an_answer(tmp_path):
    chat, model, search, _ = setup(tmp_path, model=Model({"action": "clarify", "topic": None, "queries": [], "reason": "ambiguous"}))
    answer = await chat.reply(ConversationScope(800, "private", 900), 900, "主人", "那你去搜一下")
    assert "主题" in answer and not model.calls and not search.calls


CLARIFY = {"action": "clarify", "topic": None, "queries": [], "reason": "ambiguous"}


@pytest.mark.parametrize("question", ["我今天上网课", "你会上网吗？", "你觉得呢", "？", "它现在多少钱", "这个最新版本是什么"])
@pytest.mark.parametrize("kind,target", [("private", 900), ("group", 100)])
async def test_auto_clarification_never_interrupts_normal_chat(tmp_path, question, kind, target):
    chat, model, search, _ = setup(tmp_path, model=Model(CLARIFY, answer="正常回答"))
    assert await chat.reply(ConversationScope(800, kind, target), 900, "测试", question) == "正常回答"
    assert not search.calls
    assert "本轮没有联网核实资料" in json.dumps(model.calls[-1][0], ensure_ascii=False)


@pytest.mark.parametrize("question,explicit_arg", [
    ("帮我搜索 Python 官方文档", None), ("Python 官方文档", "Python 官方文档"),
])
async def test_named_request_falls_back_even_after_a_model_clarification(tmp_path, question, explicit_arg):
    chat, _, search, _ = setup(tmp_path, model=Model(CLARIFY))
    scope = ConversationScope(800, "private", 900)
    first = await chat.reply(scope, 900, "测试", "你倒是搜一下")
    assert "要查哪个主题" in first and not search.calls
    result = await chat.reply(scope, 900, "测试", question, search_query=explicit_arg)
    assert result == "核实后的自然回答。"
    assert search.calls == [(scope.key, "Python 官方文档")]


@pytest.mark.parametrize("text", ["上网课好无聊", "今天上网速度好慢", "那这怎么办", "搜索功能坏了吗",
                                  "我在解释怎么上网查资料", "帮我查一下我的DDL列表"])
def test_mentions_and_personal_queries_are_not_explicit_web_search(text):
    assert not explicit_search_request(text)


@pytest.mark.parametrize("text", ["/search Python token: synthetic-secret", "搜索我的日程", "查一下群友的联系方式"])
async def test_fallback_cannot_turn_a_clarification_into_a_private_search(tmp_path, text):
    chat, _, search, _ = setup(tmp_path, model=Model(CLARIFY))
    scope = ConversationScope(800, "private", 900)
    await chat.reply(scope, 900, "测试", text, search_query=text)
    assert not search.calls


@pytest.mark.parametrize("failure", ["timeout", "error", "invalid"])
async def test_planner_failure_falls_back_to_named_explicit_query(tmp_path, failure):
    model = Model(plan="bad JSON", failure=failure)
    chat, _, search, _ = setup(tmp_path, model=model, websearch_planner_timeout_seconds=.01)
    await chat.reply(ConversationScope(800, "private", 900), 900, "主人", "搜索 Python 官方文档")
    assert search.calls == [("800:private:900", "Python 官方文档")]


async def test_failed_optional_planner_cannot_claim_live_facts(tmp_path):
    chat, model, search, _ = setup(tmp_path, model=Model(plan="bad JSON"))
    await chat.reply(ConversationScope(800, "private", 900), 900, "主人", "Python 稳定版是什么")
    assert not search.calls and "不能编造" in json.dumps(model.calls[-1][0], ensure_ascii=False)


async def test_only_no_results_tries_a_distinct_backup_query(tmp_path):
    chat, _, search, _ = setup(tmp_path, search=Search(["no_results", None]))
    await chat.reply(ConversationScope(800, "private", 900), 900, "主人", "Python 稳定版是什么")
    assert [query for _, query in search.calls] == PLAN["queries"]


@pytest.mark.parametrize("error", ["unauthorized", "balance", "denied", "busy", "timeout", "unavailable"])
async def test_service_errors_do_not_change_keywords_or_generate_fake_answers(tmp_path, error):
    chat, model, search, _ = setup(tmp_path, search=Search([error]))
    with pytest.raises(SearchUnavailable, match=".+"):
        await chat.reply(ConversationScope(800, "private", 900), 900, "主人", "Python 稳定版是什么")
    assert len(search.calls) == len(model.calls) == 1


async def test_total_preparation_budget_covers_search(tmp_path):
    chat, model, search, _ = setup(tmp_path, search=Search(delay=1), websearch_prepare_timeout_seconds=.02)
    with pytest.raises(SearchUnavailable) as exc:
        await chat.reply(ConversationScope(800, "private", 900), 900, "主人", "Python 稳定版是什么")
    assert exc.value.code == "timeout" and len(model.calls) == len(search.calls) == 1


async def test_image_identification_is_not_cut_to_the_text_planner_timeout(tmp_path, monkeypatch):
    async def identify(*args):
        await asyncio.sleep(.02)
        return "Python 当前稳定版本"
    monkeypatch.setattr("packages.core.chat.query_from_images", identify)
    chat, _, search, _ = setup(tmp_path, websearch_planner_timeout_seconds=.01, websearch_prepare_timeout_seconds=1)
    bundle, clarification = await chat._prepare_search(
        ConversationScope(800, "private", 900), 900, "图里这款现在多少钱", [], images=({},),
    )
    assert bundle and not clarification and len(search.calls) == 1


async def test_user_can_request_sources_and_preserve_an_answer_url(tmp_path):
    chat, _, _, _ = setup(tmp_path, model=Model(answer="下载地址：https://example.com/download"))
    answer = await chat.reply(ConversationScope(800, "private", 900), 900, "主人", "Python 稳定版是什么，给我来源链接")
    assert "来源：" in answer and "https://example.com/python" in answer
    assert "https://example.com/download" in answer


async def test_auto_switch_skips_planner_but_manual_command_still_searches(tmp_path):
    chat, model, search, _ = setup(tmp_path, websearch_auto=False)
    scope = ConversationScope(800, "private", 900)
    await chat.reply(scope, 900, "主人", "Python 稳定版是什么")
    assert len(model.calls) == 1 and not search.calls
    await chat.reply(scope, 900, "主人", "Python 稳定版是什么", search_query="Python 稳定版是什么")
    assert len(search.calls) == 1


async def test_shared_group_topic_keeps_members_but_never_reads_other_scopes(tmp_path):
    chat, model, search, db = setup(tmp_path)
    scope = ConversationScope(800, "group", 100)
    with db.transaction() as c:
        c.execute("INSERT INTO conversations VALUES(?,?,?,?)", ("800:private:900", "PRIVATE-SECRET", "[]", 1))
        c.execute("INSERT INTO conversations VALUES(?,?,?,?)", ("800:group:200", "OTHER-GROUP", "[]", 1))
    context = GroupContext(scope.key, ({"role": "user", "speaker_id": 902, "text": "Python 版本问题", "time": 1},
                                      {"role": "user", "speaker_id": 901, "text": "我也想了解", "time": 2}))
    await chat.reply(scope, 901, "CURRENT-NAME", "它的稳定版是什么", group_context=context)
    payload = json.loads(model.calls[0][0][-1]["content"])
    assert payload["current_speaker"] == "current_member"
    assert payload["recent_group_discussion"][0]["speaker"] == "member_1"
    assert payload["recent_group_discussion"][1]["speaker"] == "current_member"
    assert "PRIVATE-SECRET" not in json.dumps(payload) and "OTHER-GROUP" not in json.dumps(payload)
    assert search.calls[0][0] == scope.key


@pytest.mark.parametrize("plan", [
    {**PLAN, "action": []}, {**PLAN, "reason": {}}, {**PLAN, "queries": ["Python 1602427689"]},
    {**PLAN, "topic": "Rust", "queries": ["Rust release"]}, {**PLAN, "queries": ["Python secret@example.com"]},
    {**PLAN, "queries": ["Python " + "x" * 130]}, {**PLAN, "queries": PLAN["queries"] * 2},
])
def test_untrusted_plans_fail_closed(plan):
    assert _parse_plan(json.dumps(plan), ["Python"], False) is None


def test_translated_backup_keeps_valid_primary_and_adds_original_entity_anchor():
    plan = {"action": "search", "topic": "英国首相", "queries": ["英国首相 现任", "current UK prime minister"], "reason": "temporal"}
    parsed = _parse_plan(json.dumps(plan), ["英国首相是谁"], False)
    assert parsed.queries == ("英国首相 现任", "英国首相 current UK prime minister")
    unsafe = _parse_plan(json.dumps({**PLAN, "queries": ["Python 版本", "Python secret@example.com"]}), ["Python"], False)
    assert unsafe.queries == ("Python 版本",)


def test_topic_words_may_have_short_modifiers_but_must_share_one_evidence_record():
    plan = {**PLAN, "topic": "Python 稳定版本", "queries": ["Python 当前稳定版本", "Python latest stable release"]}
    parsed = _parse_plan(json.dumps(plan), ["大家想知道 Python 当前的稳定版本是多少"], False)
    assert parsed and parsed.queries[0] == "Python 当前稳定版本"
    assert _parse_plan(json.dumps({**plan, "topic": "Python 当前稳定版本"}), ["Python 当前的稳定版本"], False)
    mixed = {**plan, "topic": "Python Rust", "queries": ["Python Rust 互操作"]}
    assert _parse_plan(json.dumps(mixed), ["Python", "Rust"], False) is None
    assert _parse_plan(json.dumps(mixed), ["Python " + "无关" * 20 + "Rust"], False) is None


async def test_uncertain_identifier_is_not_replaced_with_a_similar_search_hit(tmp_path):
    plan = {"action": "search", "topic": "FluxionX27", "queries": ["FluxionX27 方法", "FluxionX27 research"], "reason": "uncertain"}
    chat, model, search, _ = setup(tmp_path, model=Model(plan))
    answer = await chat.reply(ConversationScope(800, "private", 900), 900, "主人", "FluxionX27 是什么方法")
    assert "原文" in answer and "无法可靠确认" in answer
    assert len(search.calls) == 2 and len(model.calls) == 1


@pytest.mark.parametrize("question,explicit", [
    ("图片里的 Python 版本新闻是真的吗？", False),
    ("Python 稳定版是什么", False),
    ("图片说了什么", True),
])
async def test_images_preserve_external_fact_and_explicit_search_planning(tmp_path, question, explicit):
    plan = ({"action": "clarify", "topic": None, "queries": [], "reason": "ambiguous"}
            if explicit else PLAN)
    chat, model, search, _ = setup(tmp_path, model=Model(plan))
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,c3ludGhldGlj"}}
    answer = await chat.reply(ConversationScope(800, "private", 900), 900, "主人", question,
                              prepared_media=PreparedMedia(images=(image,)),
                              search_query=question if explicit else None)
    decisions = [messages for messages, _ in model.calls if "SEARCH_PLAN_V1" in messages[0]["content"]]
    assert len(decisions) == 1
    payload = json.loads(decisions[0][-1]["content"])
    assert payload["image_count"] == 1 and payload["force_search"] == explicit
    assert "data:image" not in json.dumps(payload)
    if explicit:
        assert "要查哪个主题" in answer and not search.calls
    else:
        assert search.calls


def test_source_presentation_and_legacy_footer_cleanup_do_not_destroy_links():
    assert not show_sources("Python，别列来源", True)
    assert show_sources("Python，给我原文")
    assert show_sources("这不对，请给我来源")
    assert not show_sources("Python, no sources please", True)
    assert not show_sources("Python 是什么")
    text = "文档：https://example.com/docs\n\n来源：\n[1] 测试\nhttps://example.com/source"
    assert clean_source_footer(text) == "文档：https://example.com/docs"
