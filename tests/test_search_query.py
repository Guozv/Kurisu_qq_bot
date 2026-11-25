"""Search follow-ups resolve the intended topic before reaching a search engine."""
import copy
import json

import pytest

from apps.qqbot.router import Request, Router
from packages.core.chat import ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.llm import LLMUnavailable
from packages.core.group_history import GroupContext
from packages.core.message_images import MessageImageResolver
from packages.core.search_query import needs_search_context, query_from_context
from packages.core.websearch import SearchBundle, SearchResult, should_search

TOPIC = "无畏契约"
QUERY = "无畏契约 新手基础教学"


class Model:
    def __init__(self, answer=None):
        self.answer = answer if answer is not None else json.dumps({
            "topic": TOPIC, "query": QUERY, "needs_clarification": False,
        }, ensure_ascii=False)
        self.calls = []

    async def complete(self, messages, **kwargs):
        self.calls.append((copy.deepcopy(messages), kwargs))
        if "SEARCH_PLAN_V1" in messages[0]["content"]:
            if isinstance(self.answer, Exception):
                raise self.answer
            try:
                data = json.loads(self.answer)
            except (ValueError, TypeError):
                return self.answer
            if isinstance(data, dict) and data.get("needs_clarification") is False:
                return json.dumps({"action": "search", "topic": data.get("topic"),
                                   "queries": [data.get("query")], "reason": "explicit"})
            return json.dumps({"action": "clarify", "topic": None, "queries": [], "reason": "ambiguous"})
        if kwargs.get("max_tokens") == 384:
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer
        return "找到了一份与基础教学有关的资料。"


class Search:
    configured = True

    def __init__(self):
        self.calls = []

    async def search(self, scope, query):
        self.calls.append((scope.key, query))
        return SearchBundle(query, (SearchResult("基础教学", "https://example.com/game-guide", "练习基础操作。"),))


def setup(tmp_path, *, model=None, **updates):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
                        allowed_groups="100,200", refine_enabled=False, **updates)
    db, model, search = Database(settings.database_path), model or Model(), Search()
    chat = ChatService(settings, db, model, search=search)
    return settings, db, model, search, chat


def user(text, speaker=901):
    return {"role": "user", "content": json.dumps({
        "speaker_id": speaker, "speaker_name": "SYNTHETIC-NICKNAME", "message": text,
    }, ensure_ascii=False)}


def assistant(text, speaker=901):
    return {"role": "assistant", "content": text, "reply_to_speaker_id": speaker}


def seed(db, scope, history):
    with db.transaction() as conn:
        conn.execute("INSERT INTO conversations VALUES(?,?,?,?)", (scope.key, "", json.dumps(history), 1000))


@pytest.mark.parametrize("text", [
    "你不会自己上网搜吗？", "那你倒是搜一下啊", "你自己联网查一下吧", "搜一下", "搜索", "再查查", "你不会自己上网搜索吗",
    "它现在多少钱", "请帮我查一下它的最新价格", "这个最新版本是什么", "查一下这款的价格", "look it up", "search that yourself",
    "你就不会上网搜吗", "你就不会上网搜吗，懒狗", "你就不会上网搜吗, 懒狗？",
    "你就不会自己上网查一下吗，笨蛋", "那你倒是去搜一下啊，大佬", "你连上网搜都不会吗，兄弟",
    "你就不会上网搜吗，懒逼", "你咋不上网搜啊，废物", "你就不会上网搜 Python 吗，懒狗",
])
def test_followups_require_a_resolved_subject(text):
    assert needs_search_context(text)


@pytest.mark.parametrize("text", [
    "无畏契约基础教学", "帮我联网搜索 Python 最新版本", "上海今天天气", "查一下索尼 A7M4 最新价格", "Python 官方文档", "Python 其他库 官方文档",
    "懒狗", "搜索懒狗", "懒狗炸弹的历史",
])
def test_named_subjects_keep_the_existing_direct_search_path(text):
    assert not needs_search_context(text)


@pytest.mark.parametrize("text", ["请帮我查一下它的最新价格", "它现在多少钱", "这个最新版本是什么"])
def test_contextual_routing_is_explicitly_enabled_by_chat(text):
    assert not should_search(text)
    assert should_search(text, allow_contextual=True)


@pytest.mark.parametrize("text", ["别再搜索了", "不要帮我查一下天气", "without search, explain recursion", "今天好累"])
def test_contextual_routing_preserves_negative_requests_and_idle_chat(text):
    assert not should_search(text, allow_contextual=True)


@pytest.mark.parametrize("kind,target,speaker", [("private", 900, 900), ("group", 100, 901)])
@pytest.mark.parametrize("followup", ["你不会自己上网搜吗？", "你就不会上网搜吗，懒狗"])
async def test_screenshot_followup_searches_game_topic_instead_of_the_retort(tmp_path, kind, target, speaker, followup):
    _, db, model, search, chat = setup(tmp_path)
    scope = ConversationScope(800, kind, target)
    history = ([user("我想了解无畏契约基础教学", speaker), assistant("你想先学哪部分？", speaker)] if kind == "group"
               else [{"role": "user", "content": "我想了解无畏契约基础教学"}, {"role": "assistant", "content": "你想先学哪部分？"}])
    seed(db, scope, history)
    answer = await chat.reply(scope, speaker, "SYNTHETIC-NICKNAME", followup)
    assert search.calls == [(scope.key, QUERY)]
    assert "来源：" not in answer and "https://example.com/game-guide" not in answer
    query_input = json.dumps(model.calls[0][0], ensure_ascii=False)
    assert TOPIC in query_input and "SYNTHETIC-NICKNAME" not in query_input
    assert len(model.calls) == 2
    generated_input = json.loads(model.calls[-1][0][-1]["content"]) if kind == "group" else None
    if generated_input:
        assert generated_input["speaker_id"] == speaker
        assert generated_input["web_search_results"]["query"] == QUERY


async def test_group_resolution_keeps_other_members_with_distinct_attribution(tmp_path):
    _, db, model, search, chat = setup(tmp_path)
    scope = ConversationScope(800, "group", 100)
    seed(db, scope, [
        user("我想了解无畏契约基础教学"), assistant("先练基础操作。"),
        user("另一位成员也在谈无畏契约的新手操作", 902), assistant("也可以先练习基础操作。", 902),
    ])
    await chat.reply(scope, 901, "当前人", "你不会自己上网搜吗？")
    payload = json.dumps(model.calls[0][0], ensure_ascii=False)
    assert "另一位成员" in payload and TOPIC in payload
    conversation = json.loads(model.calls[0][0][-1]["content"])["conversation"]
    assert conversation[0]["speaker"] == "current_member"
    assert conversation[1]["reply_to"] == "current_member"
    assert conversation[2]["speaker"] == "member_1"
    assert conversation[3]["reply_to"] == "member_1"
    assert search.calls == [(scope.key, QUERY)]


async def test_unrelated_private_and_other_group_threads_are_never_read(tmp_path):
    settings, db, model, search, chat = setup(tmp_path)
    seed(db, ConversationScope(800, "private", 900), [{"role": "user", "content": "PRIVATE-SECRET 无畏契约"}])
    seed(db, ConversationScope(800, "group", 200), [user("OTHER-GROUP-SECRET 无畏契约")])
    answer = await chat.reply(ConversationScope(800, "group", 100), 901, "当前人", "你不会自己上网搜吗？")
    assert "主题" in answer and "来源" not in answer
    assert model.calls == [] and search.calls == []


async def test_retort_without_a_topic_asks_for_clarification_before_search(tmp_path):
    _, _, model, search, chat = setup(tmp_path)
    answer = await chat.reply(ConversationScope(800, "group", 100), 901, "当前人", "你就不会上网搜吗，懒狗")
    assert "主题" in answer and "来源" not in answer
    assert len(model.calls) == 1 and search.calls == []


async def test_named_subject_in_a_retort_can_be_resolved_without_previous_messages(tmp_path):
    model = Model(json.dumps({"topic": "Python", "query": "Python 官方文档", "needs_clarification": False}))
    _, _, _, search, chat = setup(tmp_path, model=model)
    scope = ConversationScope(800, "private", 900)
    answer = await chat.reply(scope, 900, "主人", "你就不会上网搜 Python 官方文档吗，懒狗")
    assert search.calls == [(scope.key, "Python 官方文档")]
    assert "来源：" not in answer and len(model.calls) == 2


async def test_new_group_member_can_continue_another_members_shared_topic(tmp_path):
    _, db, model, search, chat = setup(tmp_path)
    scope = ConversationScope(800, "group", 100)
    seed(db, scope, [user("无畏契约基础教学", 902), assistant("基础知识。", 902)])
    answer = await chat.reply(scope, 901, "当前人", "你不会自己上网搜吗？")
    assert "来源：" not in answer and search.calls == [(scope.key, QUERY)]
    payload = json.loads(model.calls[0][0][-1]["content"])
    assert payload["current_speaker"] == "current_member"
    assert payload["conversation"][0]["speaker"] == "member_1"


async def test_same_scope_quoted_text_can_supply_the_topic_from_another_member(tmp_path):
    settings, db, model, search, _ = setup(tmp_path)
    router = Router(settings, db, llm=model)
    router.chat.search = search

    class QQ:
        async def call(self, action, parameters):
            assert action == "get_msg" and parameters == {"message_id": "123"}
            return {"self_id": 800, "message_type": "group", "group_id": 100, "message_id": 123,
                    "sender": {"user_id": 902, "nickname": "QUOTED-NICKNAME"},
                    "message": [{"type": "text", "data": {"text": "无畏契约基础教学"}}]}

    router.message_images = MessageImageResolver(settings, napcat=QQ())
    answer = await router.handle(Request(800, 901, "group", 100, "你不会自己上网搜吗？", reply_message_id=123))
    assert "来源：" not in answer and search.calls == [("800:group:100", QUERY)]
    assert "QUOTED-NICKNAME" not in json.dumps(model.calls[0][0])


@pytest.mark.parametrize("answer", [
    "not JSON", "{}", '[]', '{"topic":null,"query":null,"needs_clarification":true}',
    '{"topic":"原神","query":"原神 新手教程","needs_clarification":false}',
    '{"topic":"无畏契约","query":"Python 最新版本","needs_clarification":false}',
    '{"topic":"你不会自己上网搜吗","query":"你不会自己上网搜吗","needs_clarification":false}',
    '{"topic":"无畏契约","query":"无畏契约 123456789","needs_clarification":false}',
    '{"topic":"无畏契约","query":"无畏契约 secret@example.com","needs_clarification":false}',
])
async def test_invalid_or_ungrounded_rewrites_never_reach_search(tmp_path, answer):
    _, db, model, search, chat = setup(tmp_path, model=Model(answer))
    scope = ConversationScope(800, "group", 100)
    seed(db, scope, [user("无畏契约基础教学")])
    response = await chat.reply(scope, 901, "当前人", "你不会自己上网搜吗？")
    assert "主题" in response and search.calls == [] and len(model.calls) == 1


async def test_query_can_separate_a_quoted_chinese_topic_with_search_keyword_spaces(tmp_path):
    model = Model(json.dumps({"topic": "无畏契约新手基础教学", "query": "无畏契约 新手 基础教学", "needs_clarification": False}))
    settings, _, _, _, _ = setup(tmp_path, model=model)
    quoted = json.dumps({"shared_message_context": [{"text": "我问的是无畏契约新手基础教学。"}]})
    query = await query_from_context(model, settings, "那你去搜一下", [user("Python最新版本")],
                                    kind="group", user_id=901, attachment_context=quoted)
    assert query == "无畏契约 新手 基础教学"


async def test_aliyun_deepseek_query_resolution_disables_reasoning(tmp_path):
    settings, _, model, _, _ = setup(
        tmp_path, llm_base_url="https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        llm_model="deepseek-v4.1-flash-1017",
    )
    query = await query_from_context(model, settings, "你就不会上网搜吗，懒狗",
                                     [user("无畏契约基础教学")], kind="group", user_id=901)
    assert query == QUERY
    assert model.calls[0][1]["thinking"] == "disabled"


async def test_explicit_named_query_still_exports_only_current_query(tmp_path):
    _, db, model, search, chat = setup(tmp_path)
    scope = ConversationScope(800, "private", 900)
    seed(db, scope, [{"role": "user", "content": "PRIVATE-BACKGROUND"}])
    await chat.reply(scope, 900, "主人", "Python 官方文档", search_query="Python 官方文档")
    assert search.calls == [(scope.key, "Python 官方文档")]
    assert len(model.calls) == 2 and model.calls[-1][1]["max_tokens"] == 2048


async def test_no_subject_after_reset_does_not_invent_a_search(tmp_path):
    _, _, model, search, chat = setup(tmp_path)
    scope = ConversationScope(800, "private", 900)
    await chat.clear(scope)
    answer = await chat.reply(scope, 900, "主人", "搜一下", search_query="搜一下")
    assert "主题" in answer and model.calls == search.calls == []


async def test_query_input_strips_identity_source_urls_and_obvious_secrets(tmp_path):
    settings, _, model, _, _ = setup(tmp_path)
    history = [user("无畏契约基础教学 联系 synthetic@example.com QQ 123456789 /home/private/test"),
               assistant("基础教程\n\n来源：\nhttps://example.com/private-link?token=synthetic")]
    query = await query_from_context(model, settings, "你不会自己上网搜吗", history, kind="group", user_id=901)
    assert query == QUERY
    payload = json.dumps(model.calls[0][0], ensure_ascii=False)
    for value in ("synthetic@example.com", "123456789", "/home/private/test", "private-link", "SYNTHETIC-NICKNAME"):
        assert value not in payload


async def test_query_model_failure_is_reported_without_searching_the_raw_followup(tmp_path):
    settings, _, model, search, _ = setup(tmp_path, model=Model(LLMUnavailable("合成模型暂不可用")))
    with pytest.raises(LLMUnavailable, match="模型暂不可用"):
        await query_from_context(model, settings, "你不会自己上网搜吗", [user("无畏契约基础教学")], kind="group", user_id=901)
    assert search.calls == []


async def test_live_group_topic_takes_priority_over_old_single_member_context(tmp_path):
    settings, _, model, _, _ = setup(tmp_path)
    live = GroupContext("800:group:100", ({"role": "user", "speaker_id": 902, "time": 1000,
                                         "text": "大家在聊无畏契约的新手基础教学"},))
    query = await query_from_context(model, settings, "你不会自己上网搜吗？",
                                    [user("OLD-OWN-TOPIC Python版本")], kind="group", user_id=901,
                                    group_context=live)
    assert query == QUERY
    payload = json.loads(model.calls[0][0][-1]["content"])
    assert payload["conversation"] == []
    assert payload["recent_group_discussion"][0]["speaker"] == "member_1"
    assert "OLD-OWN-TOPIC" not in json.dumps(payload)


async def test_explicit_reference_to_own_earlier_question_keeps_its_attributed_history(tmp_path):
    model = Model(json.dumps({"topic": "Python", "query": "Python 当前版本", "needs_clarification": False}))
    settings, _, _, _, _ = setup(tmp_path, model=model)
    live = GroupContext("800:group:100", ({"role": "user", "speaker_id": 902, "time": 1000,
                                         "text": "别人正在聊无畏契约"},))
    query = await query_from_context(model, settings, "查一下我之前提到的软件当前版本",
                                    [user("我想了解Python的发行版本")], kind="group", user_id=901,
                                    group_context=live)
    assert query == "Python 当前版本"
    payload = json.loads(model.calls[0][0][-1]["content"])
    assert payload["conversation"][0]["speaker"] == "current_member"
    assert payload["recent_group_discussion"][0]["speaker"] == "member_1"
