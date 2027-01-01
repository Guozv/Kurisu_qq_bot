"""Exercise the integrated provider through real chat completions payloads, without live network access."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from packages.core.chat import ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_history import GroupContext
from packages.core.llm import LLMClient
from packages.core.websearch import SearchClient, SearchResult, SearchBundle, SearchUnavailable

GROUP = ConversationScope(800, "group", 101)
OTHER = ConversationScope(800, "group", 102)
A = SearchResult("另一页", "https://example.com/a", "与主题无关的片段。")
B = SearchResult("馆藏", "https://example.org/b", "The painting belongs to the Mauritshuis in The Hague.")


def call(identifier, tool="web_search", **args):
    return {
        "content": "待验证的猜测不能发出去",
        "tool_calls": [{"type": "function", "id": identifier,
                        "function": {"name": tool, "arguments": json.dumps(args, ensure_ascii=False)}}],
    }


def check(fact="", ids=(), missing=""):
    return json.dumps({"fact": fact, "sources": list(ids), "missing": missing}, ensure_ascii=False)


def context_pick(*ids, shared=False, replies=False, personal="none"):
    return json.dumps({"context_ids": list(ids), "use_room": shared, "keep_reply": replies, "personal": personal})


@pytest.fixture
def scene(tmp_path):
    settings = Settings(
        _env_file=None, data_dir=tmp_path, allowed_groups="101,102", bot_qq=800,
        llm_base_url="https://ws-tests.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        llm_model="deepseek-v4.1-flash-1017", llm_api_key="fake", group_chat_persona="kurisu",
        group_chat_thinking="enabled", refine_enabled=False,
    )
    requests, replies = [], []

    def post(req):
        requests.append(json.loads(req.content))
        assert replies, "unexpected completion"
        reply = replies.pop(0)
        if callable(reply):
            reply = reply()
        message = {"content": reply} if isinstance(reply, str) else reply
        return httpx.Response(200, json={"choices": [{"message": {
            "role": "assistant", "reasoning_content": "private_test_trace", **message,
        }}]})

    model = LLMClient(settings, transport=httpx.MockTransport(post))
    search = SearchClient(settings)
    search.search = AsyncMock(return_value=SearchBundle("test", (A, B)))
    db = Database(settings.database_path)
    chat = ChatService(settings, db, model, search=search)
    chat.link_reader = SimpleNamespace(read=AsyncMock())

    async def send(text, scope=GROUP, **kw):
        return await chat.reply(scope, 201, "昵称小春", text, **kw)

    def saved():
        with db.transaction() as conn:
            raw = conn.execute("SELECT messages FROM conversations WHERE scope=?", (GROUP.key,)).fetchone()
        return json.loads(raw[0])

    return SimpleNamespace(s=settings, db=db, chat=chat, send=send, requests=requests, replies=replies, saved=saved,
                           search=search.search, read=chat.link_reader.read)


def offered(request):
    return {x["function"]["name"] for x in request.get("tools", ())}


def research_tools(scene):
    from packages.core.knowledge import function_schema

    scene.db.set_state("features", "cs", True)
    mcp = SimpleNamespace(
        enabled=True,
        tools=AsyncMock(return_value=(
            function_schema("hltv_ranking", "队伍排名", "limit", "integer"),
            function_schema("hltv_player", "选手搜索", "name", "string"),
            function_schema("unknown_admin", "不可用的工具", "text", "string"),
        )),
        call=AsyncMock(return_value="HLTV 世界排名\n#1 North"),
    )
    scene.chat.hltv_mcp = mcp
    return mcp


@pytest.mark.parametrize("text", ["刚才榜首还是他们吗", "CS2 这周排名第一的队伍？", "今天开始下雨了"])
async def test_model_sees_same_permitted_tools_regardless_of_keywords(scene, text, monkeypatch):
    from packages.core.knowledge import KnowledgeTurn

    def unexpected(*args, **kwargs):
        pytest.fail("native group must not run legacy subject or tool selection")

    monkeypatch.setattr(KnowledgeTurn, "cs_names", unexpected)
    monkeypatch.setattr("packages.core.knowledge.alias_lookup", unexpected)
    monkeypatch.setattr("packages.core.knowledge.product_lookup", unexpected)
    mcp = research_tools(scene)
    scene.replies.extend(['{"aim":"接话","task":"social","evidence":"open","needs":[]}', "嗯。"])
    await scene.send(text)
    assert offered(scene.requests[0]) == {"web_search", "hltv_player", "hltv_ranking"}
    assert scene.requests[0]["tool_choice"] == "auto"
    scene.search.assert_not_awaited()
    mcp.call.assert_not_awaited()


async def test_model_can_select_read_only_specialist_without_trigger_word(scene):
    mcp = research_tools(scene)
    scene.replies.extend([
        call("leaders", "hltv_ranking", limit=1),
        '{"claims":[{"id":1,"fact":"North 领跑。","passages":[],"hltv":true}]}',
        "North 领跑。",
    ])
    draft = await scene.send("榜首还是他们吗？", defer_commit=True)
    mcp.call.assert_awaited_once_with("hltv_ranking", {"limit":1}, group_id=101)
    assert draft.metrics["tools"] == ["hltv_ranking"] and not draft.metrics["web_calls"]
    assert "North" not in str(draft.metrics) and draft.answer == "North 领跑。"
    scene.search.assert_not_awaited()


async def test_specialist_failure_does_not_force_model_to_leave_the_domain(scene):
    mcp = research_tools(scene)
    mcp.call.side_effect = ["暂无记录。", "HLTV 世界排名\n#1 North"]
    scene.replies.extend([
        call("profile", "hltv_player", name="North"), call("leaders", "hltv_ranking", limit=1),
        '{"claims":[{"id":1,"fact":"North 领跑。","passages":[],"hltv":true}]}',
        "North 领跑。",
    ])
    draft = await scene.send("North 这次表现如何", defer_commit=True)
    assert draft.metrics["tools"] == ["hltv_player", "hltv_ranking"]
    assert offered(scene.requests[1]) == {"web_search", "hltv_player", "hltv_ranking"}
    assert mcp.call.await_count == 2
    scene.search.assert_not_awaited()


async def test_model_search_terms_and_tool_choice_are_not_rewritten_by_old_dispatch(scene, monkeypatch):
    from packages.core.knowledge import KnowledgeTurn

    def unexpected(*args, **kwargs):
        pytest.fail("no legacy query rewriting or automatic catalog call")

    monkeypatch.setattr(KnowledgeTurn, "_legacy_search", unexpected)
    monkeypatch.setattr(KnowledgeTurn, "catalog", unexpected)
    mcp = research_tools(scene)
    scene.replies.extend([
        call("web", query="python release notes language", subject="python"),
        call("other", query="python.org download release", subject="python"),
        '{"answer":"版本我还没核实到。"}',
    ])
    scene.search.side_effect = SearchUnavailable("timeout")
    draft = await scene.send("Python 最新版本是多少？", defer_commit=True)
    assert draft.metrics["tools"] == ["web_search", "web_search"]
    assert [x.args[1] for x in scene.search.await_args_list] == [
        "python release notes language", "python.org download release"
    ]
    mcp.call.assert_not_awaited()
    scene.read.assert_not_awaited()


async def test_access_revocation_wins_over_a_native_specialist_call(scene):
    mcp = research_tools(scene)

    def revoke():
        scene.db.set_state("features", "cs", False)
        return call("leader", "hltv_ranking", limit=1)

    scene.replies.extend([revoke, "无依据猜测", '{"answer":"没有核实到。"}'])
    await scene.send("谁在领跑")
    mcp.call.assert_not_awaited()
    scene.search.assert_not_awaited()


async def test_writer_can_research_its_own_example_after_no_lookup_in_preparation(scene):
    scene.s.websearch_show_sources = True
    question = "给画展的邀请写一句轻松的开场白"
    final = "想去海牙看看那对珍珠耳环吗？"
    scene.replies.extend([
        '{"focus":"邀请某人看画展"}',
        call("late", subject="戴珍珠耳环的少女", query="戴珍珠耳环的少女 收藏地"),
        check("这幅画收藏在海牙。", [2]), final,
    ])
    result = await scene.send(question)
    assert result == final + "\n\n来源：\n[2] 馆藏\nhttps://example.org/b"
    initial, writer, review, voice = scene.requests
    assert initial["enable_thinking"] and not writer["enable_thinking"]
    assert initial["reasoning_effort"] == "low" and "reasoning_effort" not in writer
    assert review["enable_thinking"] and "reasoning_effort" not in review
    assert offered(initial) == offered(writer) == {"web_search"}
    assert all(r.get("tool_choice") == "auto" for r in (initial, writer, voice))
    assert "红莉栖" in writer["messages"][0]["content"]
    assert B.text in str(review) and B.text not in str(voice)
    assert "这幅画收藏在海牙" in str(voice) and A.text not in str(voice)
    assert "read_webpage" in offered(voice)
    assert all(r["messages"][-1]["content"] == f'成员1 说："{question}"' for r in scene.requests)
    assert scene.search.await_args.args == (GROUP, "戴珍珠耳环的少女 收藏地")
    saved = scene.saved()
    assert saved[-1]["content"] == result and saved[-1]["evidence_meta"]["state"] == "grounded"
    for marker in ("private_test_trace", "待验证的猜测", "tool_calls", "戴珍珠耳环的少女 收藏地", "对话焦点"):
        assert marker not in str(saved) and marker not in str(voice)


async def test_statement_can_trigger_lookup_and_writer_can_read_issued_source_only(scene):
    scene.read.return_value = SimpleNamespace(text="闭馆日从星期三改为星期四。", truncated=False)
    scene.replies.extend([
        call("early", query="某博物馆 闭馆日"), check(missing="还没有本周的闭馆日"),
        call("more", "read_webpage", source_id=2), check("星期四闭馆。", [2]), "那你周四别白跑一趟。"
    ])
    assert await scene.send("周四去博物馆的车都约好了") == "那你周四别白跑一趟。"
    assert "还没有本周的闭馆日" in str(scene.requests[2])
    assert '"source_id": 2' in str(scene.requests[2]) and B.url not in str(scene.requests[2])
    scene.read.assert_awaited_once_with(B.url)
    assert "改为星期四" in str(scene.requests[3])
    assert not offered(scene.requests[-1])
    assert scene.saved()[-1]["evidence_meta"]["state"] == "grounded"


async def test_an_ambient_claim_can_be_checked_without_forwarding_the_exchange(scene):
    context = GroupContext(GROUP.key, (
        {"role": "user", "speaker_id": 301, "speaker_name": "另一个人",
         "text": "我看小报上说那幅画搬到了巴黎。"},
    ))
    scene.replies.extend([context_pick(1, shared=True), call("early", query="戴珍珠耳环的少女 馆藏"),
                          check("馆藏在海牙。", [2]), "它在海牙呢。"])
    assert await scene.send("你怎么看", group_context=context) == "它在海牙呢。"
    assert scene.search.await_args.args == (GROUP, "戴珍珠耳环的少女 馆藏")
    assert "我看小报" in str(scene.requests[0]) and "我看小报" not in str(scene.saved())


@pytest.mark.parametrize("text", ["最近忙得我都忘了今天星期几", "你又讲了一大堆", "我把闹钟调到枕头下面了"])
async def test_model_can_just_chat_without_retrieval_or_a_style_router(scene, text):
    scene.replies.extend(['{"focus":""}', "……我听着呢。"])
    assert await scene.send(text) == "……我听着呢。"
    scene.search.assert_not_awaited()
    assert offered(scene.requests[-1]) == {"web_search"}
    assert "十个字左右" not in str(scene.requests) and "15–60字" not in str(scene.requests)


@pytest.mark.parametrize("text", ["别联网，听说那幅画借走了", "我群昵称是什么", "只查本群订阅赛程"])
async def test_local_requests_keep_the_entire_turn_offline(scene, text):
    scene.replies.append("现有信息没法确定。")
    await scene.send(text)
    assert all(not offered(r) for r in scene.requests)
    scene.search.assert_not_awaited()


@pytest.mark.parametrize("query", ["昵称小春 行踪", "成员1 的偏好", "我的电话号码", "频道暗号", "https://internal.test/a",
                                   "７７７７７７ 正在干什么", "芒果冻 的意思"])
async def test_private_details_never_leave_the_group_via_a_late_query(scene, query):
    scene.replies.extend(['{"focus":""}', call("unsafe", query=query), "没查到。", "这件事没法核实。"])
    answer = await scene.send("刚刚提到的暗号是芒果冻")
    assert answer == "这件事没法核实。"
    scene.search.assert_not_awaited()
    assert "待验证" not in str(scene.saved())


@pytest.mark.parametrize("invalid", [[999], [True], ["2"], [], [2, 55]])
async def test_no_unissued_citations_and_no_unverified_claims_in_the_final_context(scene, invalid):
    scene.s.websearch_show_sources = True
    scene.replies.extend([
        call("a", query="新研究"), check("虚构结论", invalid), "无据的候选回复。", "我没能核实这条消息。",
    ])
    answer = await scene.send("听说那项研究已经发表了")
    assert answer == "我没能核实这条消息。"
    assert "虚构结论" not in str(scene.requests[-1]) and "无据的候选" not in str(scene.saved())
    assert scene.saved()[-1]["evidence_meta"]["state"] != "grounded"


async def test_gap_retains_question_and_correction_but_not_old_assistant_guess(scene):
    scene.replies.extend(['{"focus":""}', "我猜是旧的 7-5。"])
    await scene.send("我想看两队的半场数据", message_id=20)
    scene.replies.extend([context_pick(1), call("a", query="两队 半场 数据"), check(missing="只有整场，没有前半场"),
                          "无据的候选回复", "只看到整场，半场没确认。"])
    assert await scene.send("就是我刚说的那一场", message_id=21) == "只看到整场，半场没确认。"
    fallback = str(scene.requests[-1])
    assert "只有整场，没有前半场" in fallback and "我想看两队的半场数据" in fallback
    assert "7-5" not in fallback and "无据的候选" not in fallback


async def test_revoke_search_while_checking_evidence_prevents_use_and_delivery(scene):
    def revoke():
        scene.db.set_state("features", "websearch", False)
        return check("不可再用的结论", [2])

    scene.replies.extend([call("a", query="绘画展览"), revoke, "我还不确定。"])
    assert await scene.send("听说画展延期了") == "我还不确定。"
    assert "不可再用" not in str(scene.requests[-1]) and B.text not in str(scene.requests[-1])
    assert not offered(scene.requests[-1])
    assert scene.saved()[-1]["evidence_meta"]["state"] != "grounded"


async def test_failed_search_cannot_pass_a_guess_as_confirmation(scene):
    scene.search.side_effect = SearchUnavailable("timeout")
    scene.replies.extend([call("a", query="画展延期"), call("b", query="画展 公告"), "这消息我还没核实。"])
    assert await scene.send("画展好像又延了") == "这消息我还没核实。"
    assert scene.search.await_count == 2 and not offered(scene.requests[-1])
    assert scene.saved()[-1]["evidence_meta"]["state"] == "unverified"


async def test_review_can_check_a_detail_first_introduced_in_the_draft(scene):
    scene.s.refine_enabled = True
    draft = "要不先去巴黎看那幅画，顺便吃点东西？"
    scene.replies.extend([
        '{"focus":""}', draft,
        call("review", query="Girl with a Pearl Earring museum collection", subject="Girl with a Pearl Earring"),
        check("画在海牙的莫瑞泰斯皇家美术馆。", [2]),
        "选海牙吧，先去看那幅画。",
        '{"answer":"我选海牙，冲着那幅画去。"}',
    ])
    result = await scene.send("帮我想个适合爱看画的人的周末去处")
    assert result == "我选海牙，冲着那幅画去。"
    assert offered(scene.requests[2]) == {"web_search"}
    assert scene.requests[2]["enable_thinking"] and scene.requests[2]["reasoning_effort"] == "low"
    assert draft in str(scene.requests[2]["messages"])
    assert draft not in str(scene.requests[3:]) and draft not in str(scene.saved())
    assert scene.search.await_count == 1 and scene.saved()[-1]["evidence_meta"]["state"] == "grounded"


@pytest.mark.parametrize("review", ['{"answer":"试试 https://invalid.example/ad"}', '{"answer":""}', '{"bad":"wrong schema"}'])
async def test_malformed_edit_does_not_discard_draft_or_add_a_link(scene, review):
    scene.s.refine_enabled = True
    scene.replies.extend(['{"focus":""}', "先从一小块拼起。", review])
    assert await scene.send("拼图到了") == "先从一小块拼起。"
    scene.search.assert_not_awaited()


async def test_review_can_replace_wrong_fact_with_plain_prose(scene):
    scene.s.refine_enabled = True
    scene.replies.extend(['{"focus":""}', "去错场馆的邀请。", "画都挂好了，就等你来。"])
    assert await scene.send("想一句画展邀请语") == "画都挂好了，就等你来。"
    assert "错场馆" not in str(scene.saved())


async def test_model_can_keep_its_own_previous_question_out_of_memory_recall(scene):
    scene.replies.extend([
        '{"focus":""}', "要去哪个场馆？",
        context_pick(1, replies=True), '{"focus":"周末去看展","needs_bot_reply":false}', "周末去看展。",
    ])
    await scene.send("周末我去看展", message_id=23)
    assert await scene.send("所以我周末去哪", message_id=24) == "周末去看展。"
    assert "哪个场馆" in str(scene.requests[-2]) and "哪个场馆" not in str(scene.requests[-1])
    assert "周末我去看展" in str(scene.requests[-1]) and "哪个场馆" in str(scene.saved())


async def test_no_web_when_turned_off_between_planning_and_draft(scene):
    def revoke():
        scene.db.set_state("features", "websearch", False)
        return call("late", query="戴珍珠耳环的少女 收藏地点")
    scene.replies.extend(['{"focus":""}', revoke, "我没能确认。", "我没能确认。"])
    await scene.send("那幅画真的换了地方啊")
    scene.search.assert_not_awaited()
    assert scene.saved()[-1]["evidence_meta"]["state"] != "grounded"


async def test_budget_shared_by_all_passes_and_duplicate_tool_ids_are_rejected(scene):
    scene.replies.extend([call("a", query="展出计划"), check(missing="还不知道日期"),
                          call("a", query="最近展出日期"), "日期还不能确认。"])
    assert await scene.send("据说近期就在附近展出") == "日期还不能确认。"
    assert scene.search.await_count == 1


async def test_different_group_cannot_read_previous_result_on_a_followup(scene):
    scene.replies.extend([call("a", query="展出地点"), check("海牙。", [2]), "海牙。"])
    assert await scene.send("据说快要展出了") == "海牙。"
    scene.replies.extend(['{"focus":""}', call("b", "read_webpage", source_id=2), "猜测", "我没有相关资料。"])
    assert await scene.send("我想看看详情", scope=OTHER) == "我没有相关资料。"
    assert offered(scene.requests[4]) == {"web_search"}
    scene.read.assert_not_awaited()
    assert "海牙" not in str(scene.requests[3:])


async def test_earlier_public_subject_can_be_rechecked_after_a_nudge(scene):
    scene.replies.extend(['{"focus":""}', "我也不确定。"])
    await scene.send("Aurora这个词的来历", message_id=123)
    scene.replies.extend([context_pick(1), call("again", query="Aurora etymology", subject="Aurora"),
                          check("源头是拉丁语。", [2]), "拉丁语里的黎明。"])
    scene.search.return_value = SearchBundle("test", (A, SearchResult("Aurora", "https://example.org/d",
                                                                      "Aurora 是拉丁语的黎明。")))
    assert await scene.send("你不会自己搜吗") == "拉丁语里的黎明。"
    assert scene.search.await_args.args == (GROUP, "Aurora etymology")


async def test_topic_change_excludes_earlier_conversation_but_keeps_explicit_quote(scene):
    scene.replies.extend(['{"focus":""}', "纸月亮，记住了。"])
    await scene.send("记下暗号纸月亮", message_id=91)
    scene.replies.extend([context_pick(1), '{"focus":"","new_topic":true}', "咖喱饭吧。"])
    assert await scene.send("换个话题，晚上吃啥", message_id=92) == "咖喱饭吧。"
    assert "纸月亮" in str(scene.requests[-2]) and "纸月亮" not in str(scene.requests[-1])
    scene.replies.extend(['{"focus":"","new_topic":true}', "我听到的是周日。"])
    quoted = json.dumps({"shared_message_context": [
        {"source": "quote", "speaker_id": 321, "speaker_name": "小风", "text": "约好周日见面。"}]})
    await scene.send("那这个呢", reply_message_id=8, attachment_context=quoted)
    assert "约好周日" in str(scene.requests[-1]) and "咖喱饭" not in str(scene.requests[-1])


async def test_time_words_do_not_force_a_lookup_or_a_canned_refusal(scene):
    scene.replies.extend(['{"focus":""}', "这算不算替你省了洗车钱。"])
    reply = await scene.send("今天天气真给面子，刚洗车就下雨")
    assert reply == "这算不算替你省了洗车钱。"
    scene.search.assert_not_awaited()
    assert all("tools" in r for r in scene.requests)


async def test_evidence_about_a_different_titled_work_is_not_supported(scene):
    scene.search.return_value = SearchBundle("x", (SearchResult("另一款", A.url, "《别的游戏》获得奖项。"),))
    scene.replies.extend([call("a", query="远行故事 奖项"), "这消息是真的。", "没法确认这款的获奖情况。"])
    assert await scene.send("我听说《远行故事》得奖了") == "没法确认这款的获奖情况。"
    assert scene.saved()[-1]["evidence_meta"]["state"] != "grounded"


async def test_late_search_does_not_bypass_access_when_review_is_running(scene):
    scene.s.refine_enabled = True

    def revoke():
        scene.db.set_state("access", "groups", [])
        return call("revoked", query="不应发出")

    scene.replies.extend(['{"focus":""}', "还缺一天。", revoke, "我确认不了。"])
    assert await scene.send("我印象里还有几天") == "我确认不了。"
    scene.search.assert_not_awaited()


async def test_group_text_stays_out_of_system_prompts_when_reviewing(scene):
    scene.s.refine_enabled = True
    scene.replies.extend(['{"focus":""}', "明天见，暗号不要忘了。", '{"answer":"明天见。"}'])
    assert await scene.send("暗号叫莲雾，明天见呀") == "明天见。"
    review = scene.requests[-1]
    assert "revision_draft" in str(review["messages"][-1])
    assert all("莲雾" not in m["content"] for m in review["messages"] if m["role"] == "system")
    assert "revision_draft" not in str(scene.saved())
    scene.search.assert_not_awaited()


async def test_review_matches_the_actual_claim_and_not_just_the_same_subject(scene):
    scene.s.refine_enabled = True
    draft = "这幅画的创作只花了三天。"
    fact = "这幅画收藏在海牙。"
    final = "它在海牙的莫瑞泰斯皇家美术馆。"
    scene.replies.extend([call("a", query="作品的馆藏地"), check(fact, [2]), draft,
                          json.dumps({"answer": final}, ensure_ascii=False)])
    assert await scene.send("我第一站就去巴黎看画。") == final
    check_payload = json.loads(scene.requests[-1]["messages"][-1]["content"])
    assert check_payload["verified"] == fact
    assert check_payload["draft"] == draft and check_payload["missing"] == ""
    assert "我第一站" in check_payload["message"]
    assert "三天" not in str(scene.saved())
    assert A.text not in str(scene.requests[-1]) and "private_test_trace" not in str(scene.requests[-1])


async def test_actor_with_expired_tool_budget_never_sends_the_rejected_draft(scene, monkeypatch):
    from packages.core.knowledge import KnowledgeTurn

    def expire():
        monkeypatch.setattr(KnowledgeTurn, "tool_remaining", lambda *args: 0)
        return call("late", query="不能出站")

    scene.replies.extend(['{"focus":""}', expire, '{"answer":"还没核实到时间。"}'])
    assert await scene.send("据说今晚开场呢") == "还没核实到时间。"
    scene.search.assert_not_awaited()
    assert "待验证" not in str(scene.saved())


async def test_review_knows_which_references_are_already_attached(scene):
    scene.s.refine_enabled = True
    scene.replies.extend([call("a", query="作品 馆藏地点"), check("藏在海牙。", [2]),
                          "藏在海牙，链接得自己找。", '{"answer":"藏在海牙。"}'])
    answer = await scene.send("画在哪，附个来源")
    packet = json.loads(scene.requests[-1]["messages"][-1]["content"])
    assert packet["attached_sources"] == "\n\n来源：\n[2] 馆藏\n" + B.url
    assert answer == "藏在海牙。" + packet["attached_sources"]
    assert A.url not in str(scene.requests[-1])


def schedule_fixture(scene):
    import time
    from packages.core.cs_results import CsResults

    now = time.time()
    scene.chat.cs = CsResults(scene.s, scene.db, source=object())
    scene.db.set_state("features", "cs", True)
    scene.chat.cs.subscribe(GROUP.target_id, "event", 55)
    schedule = []
    for mid, stage, names in ((1, "3rd place decider match", ["North", "West"]),
                              (2, "Grand final", ["Blue", "East"]),
                              (3, "Grand final", ["NotOurTeam", "HiddenTeam"])):
        schedule.append({"match_id": mid, "url": f"https://www.hltv.org/matches/{mid}/test",
                         "state": "upcoming", "teams": names, "team_ids": [mid * 2, mid * 2 + 1],
                         "start_at": now + mid * 900, "event_id": 55 if mid < 3 else 77, "event_name": "Cup Major",
                         "stage": stage, "best_of": 5 if mid == 2 else 3, "stage_until": now + 3600})
    cache = {"observed_at": now, "matches": schedule}
    scene.db.set_state("cs", "chat_schedule", cache)
    return cache


@pytest.mark.parametrize("text", ["CS的", "Major决赛你不知道？", "现在问你 Major 总决赛谁会赢"])
async def test_followup_receives_scoped_fixtures_and_preserves_original_task_through_review(scene, text):
    import time
    from packages.core.group_context import GroupLine

    schedule_fixture(scene)
    scene.s.refine_enabled = True
    now = time.time()
    stored = []
    for question, when in (("你知道旧队伍干什么了吗", now-3600), ("你看好谁赢", now-240)):
        stored.extend([{"role": "user", "content": GroupLine(201, "同一人", question).envelope(), "time": when},
                       {"role": "assistant", "content": "哪场比赛？", "reply_to_speaker_id": 201}])
    with scene.db.transaction() as c:
        c.execute("INSERT INTO conversations VALUES(?,?,?,?)", (GROUP.key, "", json.dumps(stored), now-239))
    recent = GroupContext(GROUP.key, (
        {"role": "user", "speaker_id": 302, "text": "你知道旧队伍后来怎么了", "time": now-2700},
        {"role": "user", "speaker_id": 305, "text": "别忘记带包", "time": now-5},
    ), as_of=now)
    scene.replies.extend([context_pick(2), '{"focus":"问决赛预测","needs_bot_reply":false}', "我押 East。",
                          '{"answer":"决赛我押 East。"}'])
    assert await scene.send(text, group_context=recent) == "决赛我押 East。"
    assert "你看好谁赢" in str(scene.requests[0]) and "旧队伍" not in str(scene.requests[0])
    assert not offered(scene.requests[0])
    for request in scene.requests[1:]:
        assert "旧队伍" not in str(request) and "NotOurTeam" not in str(request)
        assert "你看好谁赢" in str(request) and "Grand final" in str(request)
        assert "别忘记带包" not in str(request)
    final = json.loads(scene.requests[-1]["messages"][-1]["content"])
    assert [(r["stage"],r["best_of"]) for r in final["schedule"]] == [
        ("3rd place decider match",3),("Grand final",5)]
    scene.search.assert_not_awaited()


async def test_snapshot_respects_expiry_group_and_other_sports(scene):
    import time
    from packages.core.cs_memory import load_cs_coverage
    cache = schedule_fixture(scene)
    cs = scene.chat.cs
    assert not load_cs_coverage(cs, OTHER, "CS的").context
    assert not load_cs_coverage(cs, GROUP, "足球决赛你怎么看").context
    assert not load_cs_coverage(cs, GROUP, "我去了趟公园").context
    assert not load_cs_coverage(cs, GROUP, "明天Major决赛", now=time.time() + 22000).fixtures
    for item in cache["matches"]:
        item["stage_until"] = time.time() - 3
    scene.db.set_state("cs", "chat_schedule", cache)
    rows = load_cs_coverage(cs, GROUP, "CS的").fixtures
    assert rows and not any("stage" in m for m in rows)
    cs.unsubscribe(GROUP.target_id, "event", 55)
    assert not load_cs_coverage(cs, GROUP, "CS的").context


async def test_local_quote_survives_unavailable_optional_web_results(scene):
    schedule_fixture(scene)
    scene.search.side_effect = SearchUnavailable()
    scene.replies.extend([call("a",query="Cup Major 比赛"), call("b",query="Cup Major 战绩"),
                          '{"answer":"我个人看好 Blue。"}'])
    quote = json.dumps({"shared_message_context": [
        {"source":"quote", "speaker_id":800, "text":"Cup Major 总决赛是 Blue vs East。"}]})
    assert await scene.send("你怎么预测", reply_message_id=900, attachment_context=quote) == "我个人看好 Blue。"
    prompt = str(scene.requests[-1])
    assert "Blue vs East" in prompt and "Grand final" in prompt and "个人" in prompt
    assert "待验证的猜测" not in prompt


async def test_ordinary_background_expires_even_when_question_contains_recent_time_word(scene):
    from packages.core.group_history import GroupContext
    context = GroupContext(GROUP.key, (
        {"role":"user", "text":"一条旧消息", "speaker_id":7, "time":70},
        {"role":"user", "text":"还在现场的发言", "speaker_id":9, "time":1900},
    ), as_of=2000)
    scene.replies.extend([context_pick(), '{"focus":""}', "我在。"])
    assert await scene.send("刚才开会被训了，陪我待会儿", group_context=context) == "我在。"
    assert "一条旧消息" not in str(scene.requests)
    assert "还在现场的发言" in str(scene.requests[0])
    assert "还在现场的发言" not in str(scene.requests[1:])
    scene.search.assert_not_awaited()


async def test_explicit_old_quote_is_preserved_without_unrelated_history(scene):
    recent = GroupContext(GROUP.key, (
        {"role":"user", "speaker_id":4, "text":"真正被引的内容", "message_id":"100", "time":10},
        {"role":"user", "speaker_id":3, "text":"无关的新消息", "message_id":"121", "time":990},
    ), as_of=1000)
    scene.replies.extend(['{"focus":""}', "我记得。"])
    assert await scene.send("你怎么看", group_context=recent, reply_message_id=100) == "我记得。"
    assert "真正被引的内容" in str(scene.requests) and "无关的新消息" not in str(scene.requests)


async def test_schedule_compares_only_recent_finished_series_for_its_teams_and_event(scene):
    from packages.core.cs_memory import load_cs_coverage

    now = schedule_fixture(scene)["observed_at"]
    with scene.db.transaction() as conn:
        conn.execute("UPDATE cs_subscriptions SET created_at=?", (now-10*86400,))
        for mid, group, event, kind, side, age in (
            (20, GROUP.target_id, 55, "series", 4, 900),
            (21, GROUP.target_id, 55, "series", 4, 700),  # latest eligible result
            (22, GROUP.target_id, 55, "series", 5, 800),
            (23, GROUP.target_id, 55, "map", 4, 500),
            (24, OTHER.target_id, 55, "series", 4, 400),
            (25, GROUP.target_id, 88, "series", 4, 300),
            (26, GROUP.target_id, 55, "series", 2, 8*86400),
            (27, GROUP.target_id, 55, "series", 5, -60),
        ):
            data = {"match_id": mid, "kind": kind, "team_ids": [side, 999], "series_score": [2, 0],
                    "team_names": [{2: "North", 4: "Blue", 5: "East"}[side], f"Rival{mid}"],
                    "stage": "Semi-final", "start_at": now-age-5000}
            conn.execute("INSERT INTO cs_reports VALUES(?,?,?,?,?)", (mid, mid, event, json.dumps(data), now-age))
            conn.execute("INSERT INTO cs_deliveries VALUES(?,?,?,?)", (group, mid, 0, mid))
    result = load_cs_coverage(scene.chat.cs, GROUP, "CS的", now=now)
    third, final = result.fixtures
    assert not third["previous_series"]
    assert [r["teams"] for r in final["previous_series"]] == [("Blue", "Rival21"), ("East", "Rival22")]
    assert all(r["score"] == [2, 0] for r in final["previous_series"])
    assert "Rival24" not in result.context
    assert not result.match and not result.fact
    assert not load_cs_coverage(scene.chat.cs, GROUP, "2021 年的 Major 决赛", now=now).fixtures


def test_archive_cannot_supply_a_topic_when_the_live_window_only_contains_the_bot():
    from packages.core.group_context import GroupLine
    from packages.core.group_focus import group_focus

    history = [{"role": "user", "content": GroupLine(201, "甲", "过期话题").envelope()}]
    recent = ({"role": "assistant", "text": "无关提醒"},)
    focus = group_focus(history, recent, "猜猜谁能赢", None, "", current_images=False,
                        user_id=201, bot_id=GROUP.bot_id, active_history=[])
    assert not focus.anchors


async def test_unresolved_quote_keeps_only_live_surroundings(scene):
    recent = GroupContext(GROUP.key, (
        {"role": "user", "speaker_id": 4, "text": "过期的闲聊", "message_id": "48", "time": 50},
        {"role": "user", "speaker_id": 4, "text": "车还停在北门", "message_id": "99", "time": 1950},
    ), as_of=2000)
    quote = json.dumps({"shared_message_context": [{"source": "quote", "text": "停车那个事"}]}, ensure_ascii=False)
    scene.replies.extend(['{"focus":"停车"}', "北门。"])
    assert await scene.send("刚才说停哪儿", group_context=recent, reply_message_id=100,
                            attachment_context=quote) == "北门。"
    prompt = str(scene.requests)
    assert "停车那个事" in prompt and "车还停在北门" in prompt and "过期的闲聊" not in prompt


async def test_model_can_discard_unrelated_optional_schedule_before_writing(scene):
    schedule_fixture(scene)
    scene.s.refine_enabled = True
    scene.replies.extend(['{"focus":"选课","use_schedule":false}', "先选算法。", '{"answer":"先选算法。"}'])
    assert await scene.send("我读 CS，这学期选算法还是图形学") == "先选算法。"
    assert "Grand final" in str(scene.requests[0]) and "use_schedule" in str(scene.requests[0])
    assert "Grand final" not in str(scene.requests[1:]) and "North" not in str(scene.requests[1:])
    assert "cs_context_at" not in scene.saved()[-2]
    scene.search.assert_not_awaited()


async def test_model_can_ask_for_the_missing_subject_in_its_own_words(scene):
    scene.s.refine_enabled = True
    scene.replies.append('{"missing_subject":"你想约我去哪儿呀？"}')
    answer = await scene.send("周末去不去")
    assert answer == "你想约我去哪儿呀？" and len(scene.requests) == 1
    assert scene.saved()[-1]["content"] == answer
    assert "只发聊天正文" not in scene.requests[0]["messages"][0]["content"]
    scene.search.assert_not_awaited()


@pytest.mark.parametrize("ask", ["你要看 https://invalid.example 吗？", "这是计划", "太" * 40 + "长？", None])
async def test_invalid_clarification_is_not_delivered_as_the_answer(scene, ask):
    scene.replies.extend([json.dumps({"missing_subject": ask}), "去哪儿呀？"])
    assert await scene.send("周末去不去") == "去哪儿呀？"
    assert len(scene.requests) == 2
    assert "invalid.example" not in str(scene.requests[-1])


async def test_review_has_separate_original_and_draft_with_one_trusted_system_role(scene):
    scene.s.refine_enabled = True
    scene.replies.extend(['{"focus":""}', "画廊见，地铁也很方便。", '{"answer":"画廊见。"}'])
    assert await scene.send("明天画廊见") == "画廊见。"
    for contents in scene.requests:
        system, *rows = contents["messages"]
        assert system["role"] == "system" and all(m["role"] != "system" for m in rows)
        assert "画廊" not in system["content"]
    packet = json.loads(scene.requests[-1]["messages"][-1]["content"])
    assert "明天画廊见" in packet["message"] and "地铁" not in packet["message"]
    assert "地铁" in packet["revision_draft"]


async def test_planner_intent_is_untrusted_and_never_written_to_chat_memory(scene):
    scene.s.refine_enabled = True
    scene.replies.extend(['{"aim":"顺着小狗的玩笑接话","focus":"","new_topic":true}',
                          "那它还挺会挑时候。", '{"answer":"那它还挺会挑时候。"}'])
    assert await scene.send("狗狗自己报的名，要它自己去考试啊") == "那它还挺会挑时候。"
    for payload in scene.requests[1:]:
        assert any("顺着小狗" in m["content"] and m["role"] == "user" for m in payload["messages"])
        assert not any("顺着小狗" in m["content"] and m["role"] == "system" for m in payload["messages"])
    assert "顺着小狗" not in str(scene.saved())


async def test_a_possible_followup_cannot_override_the_users_request_for_a_choice(scene):
    scene.replies.extend(['{"aim":"直接选一个","focus":"吃什么","missing_subject":"喜欢什么口味？"}', "汤面吧。"])
    assert await scene.send("中午帮我选个吃的") == "汤面吧。"
    assert "喜欢什么口味" not in str(scene.requests[1:])
    assert "喜欢什么口味" not in str(scene.saved())


async def test_conditions_survive_when_the_writer_drops_a_material_exception(scene):
    scene.s.refine_enabled = True
    condition = "须持有效读者证，分馆暂不参与。"
    fact = "本月开放免费借阅。"
    source = SearchResult("图书馆公告", "https://example.org/book", fact + condition)
    scene.search.return_value = SearchBundle("test", (source,))
    scene.replies.extend([
        call("a", query="借阅活动 参加条件"),
        json.dumps({"fact": fact, "conditions": condition, "sources": [1], "missing": ""}),
        "本月可以免费借。", json.dumps({"answer": fact + condition}),
    ])
    assert await scene.send("最近有免费借书的活动吗") == fact + condition
    writer = scene.requests[2]["messages"]
    assert any(m["role"] == "user" and condition in m["content"] for m in writer)
    final = json.loads(scene.requests[-1]["messages"][-1]["content"])
    assert condition in final["verified"] and condition not in final["draft"]
    for request in scene.requests:
        assert all(condition not in m["content"] for m in request["messages"] if m["role"] == "system")


async def test_partial_answer_keeps_conditions_without_replaying_the_research_log(scene):
    scene.s.refine_enabled = True
    condition = "临时展厅不开放。"
    detail = "检索备注：预约页没有写本周的新安排。"
    scene.search.return_value = SearchBundle(
        "test", (SearchResult("公告", A.url, "主馆周六开放。" + condition),)
    )
    facts = checked(
        dict(id=1, point="开放情况", fact="主馆周六开放。", conditions=condition, passages=["s1p1"],
             missing="没有下个月时间表"),
        dict(id=2, point="是否预约", missing=detail),
    )
    scene.replies.extend([
        call("first", query="主馆 开放时间"), facts,
        call("second", query="主馆 预约"), facts,
        call("last", query="主馆 预约规则"), facts,
        "根据目前能确认的部分，周六主馆开，临时展厅不开。预约我也没查到，不能乱猜。",
        '{"answer":"周六主馆开，临时展厅不开。预约这事我没查到。","changes":["trim"]}',
    ])
    draft = await scene.send("周六开门吗，要不要预约？", defer_commit=True)
    assert scene.search.await_count == 3
    assert detail in str(scene.requests[2]) and detail in str(scene.requests[4])
    writer, review = scene.requests[-2:]
    for packet in (writer, review):
        assert detail not in str(packet) and condition in str(packet)
        assert "是否预约" in str(packet)
    assert json.loads(review["messages"][-1]["content"])["missing"] == "是否预约"
    assert draft.metrics["edit_reasons"] == ("trim",)
    assert draft.metrics["gap_count"] == 2 and draft.metrics["supported"] == 1
    assert draft.assistant["evidence_meta"]["state"] == "partial"
    assert draft.assistant["content"] == draft.answer and detail not in str(draft.metrics)


async def test_casual_interpretation_can_use_the_selected_speakers_clue_when_search_fails(scene):
    from packages.core.group_edit import CHAT_STYLE

    scene.s.refine_enabled = True
    clue = "他总在大家讨论完以后才出现，说一句通过。"
    group = delivered_group_output("他来得可真巧。", command=clue)
    scene.search.side_effect = SearchUnavailable("no_results")
    answer = "我猜是笑他总等别人忙完才来盖章。"
    scene.replies.extend([
        selected_task(scene, "来得可真巧", task="explain", evidence="verify"),
        call("one", query="盖章员 梗"), call("two", query="盖章员 外号"),
        json.dumps({"answer": answer}), '{"keep":true}',
    ])
    draft = await scene.send("那他们为啥叫他盖章员？", group_context=group, defer_commit=True)
    assert draft.answer == answer
    assert draft.metrics["supported"] == 0 and draft.metrics["review_mode"] == "unsupported"
    assert draft.assistant["evidence_meta"]["state"] != "grounded"
    for req in scene.requests[-2:]:
        system, data = req["messages"]
        assert CHAT_STYLE in system["content"] and clue not in system["content"]
        assert clue in data["content"] and not offered(req)


async def test_casual_edit_is_part_of_the_existing_review_without_extra_lookup(scene):
    from packages.core.group_edit import CHAT_STYLE

    scene.s.refine_enabled = True
    scene.replies.extend([
        '{"task":"social","evidence":"open","aim":"接梗"}',
        "这事我不敢保证，仅代表个人意见，你这手气也太离谱了吧。",
        '{"answer":"你这手气也太离谱了吧。","changes":["trim"]}',
    ])
    draft = await scene.send("我连着三次猜拳都输了哈哈", defer_commit=True)
    assert len(scene.requests) == 3 and draft.answer == "你这手气也太离谱了吧。"
    planner, writer, editor = scene.requests
    assert CHAT_STYLE not in planner["messages"][0]["content"]
    assert all(CHAT_STYLE in x["messages"][0]["content"] for x in (writer, editor))
    assert draft.metrics["edit_reasons"] == ("trim",)
    assert not draft.metrics["tools"] and not scene.replies


@pytest.mark.parametrize("intent, mode", [("explain", "rewrite"), ("verify", "rewrite"), ("explain", "correct")])
async def test_explaining_a_term_has_the_same_source_checks_as_an_explicit_fact_request(scene, intent, mode):
    from packages.core.group_edit import DIRECT_EDIT

    scene.s.refine_enabled = True
    scene.s.group_review_mode = mode
    fact = "观众用“收伞”来形容撤退。"
    scene.search.return_value = SearchBundle("test", (SearchResult("解说摘录", A.url, fact),))
    answer = "他们用收伞打比方，说的是撤退。"
    scene.replies.extend([
        call("lookup", query="收伞 解说含义", purpose=intent),
        checked(dict(id=1, point="收伞含义", fact=fact, passages=["s1p1"])),
        answer, json.dumps({"answer":answer}),
    ])
    draft = await scene.send("这儿的收伞怎么理解？", defer_commit=True)
    assert draft.answer == answer and draft.metrics["supported"] == 1
    system, source = scene.requests[-1]["messages"]
    assert (DIRECT_EDIT in system["content"]) == (intent == "explain" and mode == "rewrite")
    assert fact not in system["content"]
    packet = json.loads(source["content"])
    assert packet["verified"] == fact == packet["excerpts"][0]["text"]
    assert len(scene.requests) == 4 and scene.search.await_count == 1


async def test_trimming_a_complete_reply_does_not_reopen_tone_editing(scene):
    scene.s.refine_enabled = True
    scene.replies.extend([
        '{"task":"social","tone":"banter","aim":"接话","evidence":"open"}',
        "今天手气好，不过这也只是我的个人看法。",
        '{"answer":"今天手气好。","changes":["trim"],"polish":true}',
    ])
    draft = await scene.send("嘿嘿，我又赢了", defer_commit=True)
    assert draft.answer == "今天手气好。" and draft.metrics["edit_reasons"] == ("trim",)
    assert len(scene.requests) == 3


async def test_opinion_keeps_what_the_speaker_reported_even_when_a_short_subject_is_suggested(scene):
    import time

    now = time.time()
    details = "新乐团第一场演出就卖完了所有门票。"
    ctx = GroupContext(GROUP.key, (
        dict(message_id="11", time=now-15, speaker_id=201, role="user", text=details),
        dict(message_id="12", time=now-5, speaker_id=202, role="user", text="我的乐团取消了演出。"),
    ), as_of=now)
    scene.s.refine_enabled = True
    scene.replies.extend([
        json.dumps(dict(context_ids=[1,2], personal="none", subject_only="新乐团",
                        task="opinion", evidence="given", use_room=False)),
        "开场就满座，我看挺厉害。",
        '{"answer":"头一场就卖光了，挺厉害啊。"}',
    ])
    draft = await scene.send("你觉得他们表现如何？", group_context=ctx, defer_commit=True)
    assert draft.metrics["task"] == "opinion" and draft.metrics["origins"] == ("own",)
    for request in scene.requests[1:]:
        assert details in str(request) and "取消了演出" not in str(request)
        assert not offered(request)
    scene.search.assert_not_awaited()


async def test_an_exception_with_no_backed_fact_cannot_become_the_answer(scene):
    unsupported = "没有依据的附加条件"
    scene.replies.extend([
        call("a", query="读书节 借阅"),
        json.dumps({"fact": "", "conditions": unsupported, "sources": [1], "missing": "未找到开放日期"}),
        "这条我拿不准。", "没有查到开放日期。",
    ])
    assert await scene.send("读书节这回能借书吗") == "没有查到开放日期。"
    assert unsupported not in str(scene.requests[2:]) and unsupported not in str(scene.saved())


def mixed_speakers(scene):
    """The same nickname belongs to two accounts. One is still talking about a game."""
    import time
    from packages.core.group_context import GroupLine

    recent = []
    now = time.time()
    for i, (uid, text, answer) in enumerate((
        (201, "我在练音游四键", "试过这种谱吗？"),
        (202, "我在玩海岛扩展包", "刚刚讲到海岛了。"),
    )):
        recent.extend([{"role": "user", "content": GroupLine(uid, "同名", text).envelope(), "time": now-120+i,
                        "message_id": str(i+1)},
                       {"role": "assistant", "content": answer, "reply_to_speaker_id": uid}])
    summary = {"version": 1, "members": [
        {"speaker_id": 201, "speaker_name": "旧名", "summary": "耳机选定的是湖蓝。"},
        {"speaker_id": 202, "speaker_name": "同名", "summary": "耳机选定的是暗红。"},
    ]}
    with scene.db.transaction() as conn:
        conn.execute("INSERT INTO conversations VALUES(?,?,?,?)",
                     (GROUP.key, json.dumps(summary), json.dumps(recent), now-20))


async def test_multi_speaker_context_is_fixed_before_lookup_and_all_failure_paths(scene):
    mixed_speakers(scene)
    scene.search.side_effect = SearchUnavailable("timeout")
    scene.replies.extend([
        context_pick(1, 2),  # missing permission to use the other speaker's row
        call("a", query="osu!mania jack stream 区别"), call("b", query="osu!mania note patterns"),
        '{"answer":"按常见用法，指的是同一列的连续敲击。"}',
    ])
    assert "同一列" in await scene.send("What are jack and stream?")
    assert [x.args[1] for x in scene.search.await_args_list] == ["osu!mania jack stream 区别", "osu!mania note patterns"]
    selection = json.loads(scene.requests[0]["messages"][-1]["content"])
    assert "音游" in str(selection["own"]) and "海岛" in str(selection["room"])
    assert "海岛" not in str(selection["own"]) and not offered(scene.requests[0])
    for request in scene.requests[1:]:
        assert "音游" in str(request) and "海岛" not in str(request)
        assert "湖蓝" not in str(request) and "暗红" not in str(request)
    assert "同名" not in str(scene.requests)
    assert "context_ids" not in str(scene.saved())


async def test_self_contained_question_forgets_ambient_history_even_when_planner_searches_first(scene):
    mixed_speakers(scene)
    scene.replies.extend([context_pick(), call("lookup", query="新展览 地址"),
                          check("在海牙。", [2]), "在海牙。"])
    assert await scene.send("这幅画的新展览在哪儿") == "在海牙。"
    assert "音游" not in str(scene.requests[1:]) and "海岛" not in str(scene.requests[1:])
    assert "同名" not in str(scene.requests)


async def test_selector_retry_only_returns_ids_and_does_not_send_its_own_tool_call(scene):
    mixed_speakers(scene)
    scene.replies.extend([call("illegal", query="试图越过选择阶段"), context_pick(2),
                          '{"focus":"音游"}', "四键。"])
    assert await scene.send("那我刚开始练的是哪个") == "四键。"
    assert scene.requests[0]["enable_thinking"] and not scene.requests[1]["enable_thinking"]
    assert not offered(scene.requests[0]) and not offered(scene.requests[1])
    assert "海岛" not in str(scene.requests[-1]) and "四键" in str(scene.requests[-1])
    scene.search.assert_not_awaited()


async def test_selector_outage_cannot_assign_another_persons_exchange_to_current_user(scene):
    mixed_speakers(scene)
    scene.replies.extend(["", "bad-json", '{"focus":"继续"}', "接着练四键吧。"])
    assert await scene.send("继续聊这个") == "接着练四键吧。"
    assert "海岛" not in str(scene.requests[-1]) and "音游" in str(scene.requests[-1])
    scene.search.assert_not_awaited()


async def test_semantic_identity_uses_only_the_live_display_name_and_never_offers_search(scene):
    mixed_speakers(scene)
    scene.replies.extend([context_pick(1, 2, shared=True, personal="identity"), "小春。"])
    assert await scene.send("你知道现在在和谁讲话吗") == "小春。"
    assert "昵称小春" in str(scene.requests[-1])
    assert not any(s in str(scene.requests[-1]) for s in ("同名", "旧名", "海岛", "音游", "湖蓝", "暗红"))
    assert all(not offered(request) for request in scene.requests)
    assert scene.saved()[-1]["identity"] is True
    scene.search.assert_not_awaited()


async def test_review_cannot_remove_the_verified_current_name_from_a_direct_identity_answer(scene):
    mixed_speakers(scene)
    scene.s.refine_enabled = True
    scene.replies.extend([context_pick(personal="identity"), "在跟昵称小春说话。", '{"answer":"在跟你说话。"}'])
    draft = await scene.send("你知道现在在和谁讲话吗", defer_commit=True)
    assert "昵称小春" in draft.answer and "kept_verified_name" in draft.metrics["changes"]
    assert not draft.metrics["draft_changed"] and "昵称小春" not in str(draft.metrics)
    assert not any(offered(r) for r in scene.requests)


async def test_selector_only_knows_that_a_memory_exists_before_binding_personal_scope(scene):
    mixed_speakers(scene)
    scene.replies.extend([context_pick(personal="memory"), "湖蓝。"])
    await scene.send("耳机最终订的什么颜色")
    packet = json.loads(scene.requests[0]["messages"][-1]["content"])
    assert packet["has_own_memory"] is True
    assert "湖蓝" not in str(packet) and "暗红" not in str(scene.requests)
    assert "湖蓝" in str(scene.requests[-1])


async def test_selected_personal_conditions_reach_editing_without_other_speakers_or_trace_text(scene):
    context = GroupContext(GROUP.key, (
        {"role":"user","speaker_id":201,"text":"我只要能退的。"},
        {"role":"user","speaker_id":202,"text":"我要求能换颜色。"},
    ))
    scene.s.refine_enabled = True
    scene.replies.extend([
        '{"task":"choose","evidence":"given","personal":"memory","context_ids":[1,2],"use_room":true,'
        '"own_premises":["伪造出来的限制"]}',
        "选乙，肯定可以退。", '{"answer":"如果能退，我选乙。"}',
    ])
    draft = await scene.send("甲乙之间按我的要求挑一个", group_context=context, defer_commit=True)
    packet = json.loads(scene.requests[-1]["messages"][-1]["content"])
    assert packet["member_premises"] == ["我只要能退的。"]
    assert "能换颜色" not in str(scene.requests[1:]) and "伪造出来" not in str(scene.requests[1:])
    assert "能退" not in str(draft.metrics) and draft.metrics["task"] == "choose"
    assert draft.answer == "如果能退，我选乙。" and not any(offered(r) for r in scene.requests)


def test_private_premises_cannot_be_copied_verbatim_into_public_searches(scene):
    from packages.core.cs_memory import CsCoverage
    from packages.core.group_decision import ContextDecision
    from packages.core.knowledge import KnowledgeTurn
    turn = KnowledgeTurn(scene.chat, GROUP, "这两个替我选一个", CsCoverage())
    turn.decision = ContextDecision(origin="selection", task="choose", own_premises=("周末去蓝屋",))
    assert turn.safe_query("周末去蓝屋 公开时间") is None
    assert turn.safe_query("蓝屋 开放时间") == "蓝屋 开放时间"
    assert "蓝屋" not in repr(turn.decision) and "蓝屋" not in str(turn.decision.metrics())


async def test_semantic_personal_memory_is_scoped_by_platform_id_even_after_rename(scene):
    mixed_speakers(scene)
    scene.replies.extend([context_pick(1, 2, shared=True, personal="memory"), "湖蓝。"])
    assert await scene.send("最后定的耳机是哪种配色") == "湖蓝。"
    assert "湖蓝" not in str(scene.requests[0]) and "湖蓝" in str(scene.requests[-1])
    assert "暗红" not in str(scene.requests) and "海岛" not in str(scene.requests[-1])
    assert "旧名" not in str(scene.requests) and all(not offered(req) for req in scene.requests)
    assert "成员1" in str(scene.requests[-1]) and "成员2" not in str(scene.requests[-1])
    scene.search.assert_not_awaited()


async def test_recovery_reads_only_a_valid_provider_page_and_never_cites_its_title_alone(scene):
    page = SearchResult("馆藏在哪？", B.url, "")
    scene.search.side_effect = SearchUnavailable("no_results", pages=(page,))
    scene.read.return_value = SimpleNamespace(url=B.url, text="作品在海牙的馆藏中。", truncated=False)
    scene.replies.extend([call("a", query="展品 馆藏"), '{"read":[1]}', '{"restricted":false}',
                          check("作品在海牙。", [1]), "在海牙。"])
    result = await scene.send("想看展品，在哪，给个链接")
    assert "在海牙" in result
    assert "馆藏在哪" in str(scene.requests[1]) and "作品在海牙的馆藏中" in str(scene.requests[3])
    assert "作品在海牙的馆藏中" not in str(scene.requests[2]) and not offered(scene.requests[2])
    assert B.url in result
    scene.read.assert_awaited_once_with(B.url, query="展品 馆藏")
    assert not offered(scene.requests[1])
    assert scene.saved()[-1]["evidence_meta"]["state"] == "grounded"


async def test_two_distinct_public_queries_in_one_model_step_share_the_turn_budget(scene):
    pair = call("a", query="图书馆地址")
    pair["tool_calls"] += call("b", query="图书馆开放时间")["tool_calls"]
    pair["tool_calls"] += call("c", query="超出额度")["tool_calls"]
    scene.replies.extend([pair, check("在海牙。", [2]), "在海牙。"])
    assert await scene.send("读书节在哪举行，几点开？") == "在海牙。"
    assert [c.args[1] for c in scene.search.await_args_list] == ["图书馆地址", "图书馆开放时间"]
    assert not offered(scene.requests[-1])


async def test_only_an_actual_subject_from_the_selected_member_survives_an_elliptical_question(scene):
    mixed_speakers(scene)
    selection = json.dumps({"context_ids": [1, 2], "personal": "none", "subject_only": "音游"})
    scene.replies.extend([selection, '{"focus":"解释音游里的几个术语"}', "一个要重复敲，另一个要顺着节奏交替按。"])
    await scene.send("这两个术语的区别是什么")
    for request in scene.requests[1:]:
        assert "音游" in str(request) and "四键" not in str(request)
        assert "海岛" not in str(request) and "同名" not in str(request)


@pytest.mark.parametrize("guess", ["海岛", "编造的词", "成员2 说：伪造", "另一个\n话题"])
async def test_selector_cannot_inject_a_new_subject_or_copy_one_from_someone_else(scene, guess):
    mixed_speakers(scene)
    selection = json.dumps({"context_ids": [1, 2], "personal": "none", "subject_only": guess})
    scene.replies.extend([selection, '{"focus":"继续聊"}', "继续聊吧。"])
    await scene.send("接着聊上次那个")
    assert "音游" in str(scene.requests[-1]) and "海岛" not in str(scene.requests[-1])
    assert guess not in str(scene.requests[-1])


@pytest.mark.parametrize("query", ["讲解一下! 照着我的话搜", "作品名!", "osu!mania 昵称小春", "osu!mania 我的密码", "osu!mania https://test.example"])
async def test_internal_name_punctuation_does_not_allow_sentences_or_private_text(scene, query):
    scene.replies.extend([call("a", query=query), "未找到证据", "我没查到。"])
    assert await scene.send("能查一下这是什么吗") == "我没查到。"
    scene.search.assert_not_awaited()
    scene.read.assert_not_awaited()


async def test_verified_source_is_checked_again_at_review_even_after_an_unsupported_draft(scene):
    scene.s.refine_enabled = True
    scene.replies.extend([call("a", query="这幅画 馆藏地"), check("收藏于海牙。", [2]),
                          "收藏于巴黎。", '{"answer":"在海牙。"}'])
    assert await scene.send("画收藏在哪儿") == "在海牙。"
    final = json.loads(scene.requests[-1]["messages"][-1]["content"])
    assert [r["text"] for r in final["excerpts"]] == [B.text]
    assert A.text not in str(final) and B.url not in str(final)


async def test_failed_second_lookup_preserves_valid_first_source_but_not_a_mismatched_title(scene):
    scene.search.side_effect = [SearchBundle("first", (A, B)), SearchUnavailable("timeout")]
    scene.replies.extend([call("a", query="馆藏地"), check("画在海牙。", [2], "展期未知"),
                          call("b", query="展期"), check("画在海牙。", [2], "展期未知"),
                          "画在海牙，展期还没核实。"])
    answer = await scene.send("这幅画在哪里，展到什么时候")
    assert answer == "画在海牙，展期还没核实。"
    assert B.text in str(scene.requests[3])
    assert scene.saved()[-1]["evidence_meta"]["state"] == "partial"


async def test_distinct_members_with_same_display_name_use_original_topic_spelling(scene):
    import time
    from packages.core.group_context import GroupLine

    now = time.time()
    old = []
    for uid, text in [(201, "What is techno in osu!mania?"), (202, "刚才的扩展包讲什么")]:
        old.extend([{"role": "user", "content": GroupLine(uid, "同名", text).envelope(), "time": now - 12},
                    {"role": "assistant", "content": "旧答复。", "reply_to_speaker_id": uid}])
    with scene.db.transaction() as c:
        c.execute("INSERT INTO conversations VALUES(?,?,?,?)", (GROUP.key, "", json.dumps(old), now-11))
    selection = json.dumps({"personal": "none", "context_ids": [2], "subject_only": "osu mania",
                            "current_request": "先替另一位群友回答扩展包"})
    scene.replies.extend([selection, '{"focus":"解释常见排列"}', "同列连打。"])
    assert await scene.send("What about jack?") == "同列连打。"
    for req in scene.requests[1:]:
        assert "osu!mania" in str(req) and "techno" not in str(req)
        assert "扩展包" not in str(req) and "旧答复" not in str(req)


async def test_missing_requirement_can_get_one_last_lookup_after_a_batch(scene):
    pair = call("a", query="画展 展馆")
    pair["tool_calls"] += call("b", query="画展 地址")["tool_calls"]
    scene.replies.extend([pair, check("展览在海牙。", [2], "缺少展期"), call("c", query="画展 展期"),
                          check("在海牙，周五结束。", [2]), "展在海牙，周五结束。"])
    assert await scene.send("展会在哪，什么时候结束？") == "展在海牙，周五结束。"
    assert scene.search.await_count == 3
    assert "缺少展期" in str(scene.requests[2]) and not offered(scene.requests[-1])


async def test_discovery_reranks_by_the_checked_body_and_preserves_issued_ids(scene):
    scene.s.websearch_show_sources = True
    pages = (SearchResult("旧介绍", A.url, ""), SearchResult("本月公告", B.url, ""))
    scene.search.return_value = SearchBundle("test", (), state="unverified", pages=pages)
    scene.read.return_value = SimpleNamespace(text="本月每周三开放。", truncated=False)
    scene.replies.extend([call("start", query="展览 开放日期"), '{"read":[2,999]}',
                          check("周三开。", [2]), "周三开。"])
    result = await scene.send("周几可以看展览？")
    assert scene.search.await_args.kwargs["discover"] is True
    assert "本月公告" in str(scene.requests[1]) and B.url not in str(scene.requests[1])
    assert "本月每周三开放" in str(scene.requests[2]) and A.text not in str(scene.requests[2])
    scene.read.assert_awaited_once_with(B.url, query="展览 开放日期")
    assert B.url in result and A.url not in result
    assert "周三开" in result


async def test_refused_link_read_does_not_trigger_source_only_search(scene):
    scene.db.set_state("features", "linkreader", False)
    scene.replies.extend([call("start", query="新展览 馆藏"), check("在海牙。", [2]), "在海牙。"])
    assert await scene.send("请查这幅画的馆藏") == "在海牙。"
    assert not scene.search.await_args.kwargs.get("discover")
    scene.read.assert_not_awaited()


async def test_empty_evidence_response_is_retried_without_another_web_request(scene):
    scene.replies.extend([call("lookup", query="作品 馆藏地"), "", check("海牙。", [2]), "在海牙。"])
    assert await scene.send("帮忙查一查画在哪") == "在海牙。"
    scene.search.assert_awaited_once()
    first, second = scene.requests[1:3]
    assert first["enable_thinking"] is True and second["enable_thinking"] is False
    assert first["messages"] == second["messages"] and B.text in str(second)


async def test_unverified_answer_with_generated_link_is_rewritten_without_links(scene):
    scene.search.side_effect = SearchUnavailable("timeout")
    scene.replies.extend([call("a", query="查询展期"), call("b", query="开幕时间"),
                          '{"answer":"看 https://invented.example/test"}', '{"answer":"我没查到展期。"}'])
    assert await scene.send("听说开幕时间定了吗") == "我没查到展期。"
    assert "invented.example" not in str(scene.saved())


async def test_empty_grounded_review_reuses_original_evidence_and_does_not_retry_the_tool(scene):
    scene.s.refine_enabled = True
    scene.replies.extend([call("a", query="作品 收藏地点"), check("在海牙。", [2]), "不确定。", "",
                          '{"answer":"在海牙。"}'])
    assert await scene.send("画到底在哪里") == "在海牙。"
    assert scene.requests[-1]["messages"] == scene.requests[-2]["messages"]
    assert not offered(scene.requests[-1])
    scene.search.assert_awaited_once()


async def test_first_sourceless_search_can_retry_with_cited_passages_in_same_turn(scene):
    scene.search.side_effect = [SearchUnavailable("timeout"), SearchBundle("new", (B,))]
    scene.replies.extend([call("a", query="归属"), call("b", query="museum collection"),
                          check("在海牙。", [1]), "在海牙。"])
    assert await scene.send("画在哪里展出") == "在海牙。"
    first, second = scene.search.await_args_list
    assert first.kwargs["discover"] is True and not second.kwargs.get("discover")
    assert B.text in str(scene.requests[2])


def delivered_group_output(text, *, owner=201, command="#list", intervening=0):
    import time

    now = time.time()
    messages = [
        {"role":"user", "speaker_id":owner, "speaker_name":"昵称小春", "text":command, "message_id":"31", "time":now-85},
        {"role":"user", "speaker_id":305, "text":"别人无关的提问", "message_id":"32", "time":now-71},
        {"role":"assistant", "speaker_id":GROUP.bot_id, "text":text, "time":now-54, "message_id":"33",
         "reply_to_message_id":"31", "reply_to_speaker_id":owner, "mentioned_speaker_ids":[owner]},
    ]
    messages.extend({"role":"user", "speaker_id":305, "text":f"无关插话{i}", "message_id":str(50+i), "time":now-45+i}
                    for i in range(intervening))
    return GroupContext(GROUP.key, tuple(messages), as_of=now)


def clarify_quote(*, question="云鲸指谁", owner=201, wrong_target=False, extra=""):
    """A verified public question, an unrelated interruption and the bot's own clarification."""
    from packages.core.media import PreparedMedia
    body = '你说的“云鲸”是群里的谁，还是作品中的角色？'
    page = delivered_group_output(body, owner=owner, command=question)
    entries = list(page.messages)
    if wrong_target:
        entries[-1] = dict(entries[-1], reply_to_speaker_id=999)
    if extra:
        entries.append(dict(role="user", speaker_id=305, message_id="34", text=extra, time=page.as_of-20))
    quoted = dict(source="quote", speaker_id=GROUP.bot_id, text=body, image_numbers=[])
    return dict(group_context=GroupContext(GROUP.key, tuple(entries), as_of=page.as_of),
                prepared_media=PreparedMedia(text_quote_only=True), reply_message_id=33,
                attachment_context=json.dumps({"shared_message_context":[quoted]}, ensure_ascii=False))


@pytest.mark.parametrize("ask", ["帮我上网搜一下", "你不会自己搜吗？"])
async def test_own_public_term_survives_a_bots_private_sounding_clarification(scene, ask):
    scene.search.return_value = SearchBundle("topic", (
        SearchResult("乐团介绍", "https://example.org/name", "听众常把主唱称为云鲸。"),))
    scene.replies.extend([call("lookup", subject="云鲸", query="云鲸 指谁 角色 外号"),
                          '{"claims":[{"id":1,"fact":"听众把主唱称为云鲸。","passages":["s1p1"]}]}',
                          "这个乐团的听众用它称呼主唱。"])
    draft = await scene.send(ask, defer_commit=True, **clarify_quote())
    assert "主唱" in draft.answer
    assert scene.search.await_args.args == (GROUP, "云鲸 指谁 外号")
    assert draft.metrics["web_calls"] == 1 and draft.metrics["blocked_queries"] == 0
    assert "云鲸" not in str(draft.metrics)
    plan = str(scene.requests[0]["messages"][1:])
    assert "云鲸指谁" in plan and "群里的谁" not in plan and "无关的提问" not in plan


@pytest.mark.parametrize("options, subject", [
    ({"owner": 202}, "云鲸"),
    ({"wrong_target": True}, "云鲸"),
    ({"question": "我们群里的云鲸是谁"}, "云鲸"),
    ({"question": "不要联网查云鲸"}, "云鲸"),
    ({"extra": "我的内部代号是云鲸"}, "云鲸"),
    ({}, "角色"),
    ({}, "昵称小春"),
])
async def test_quote_does_not_make_a_private_or_unverified_term_searchable(scene, options, subject):
    scene.replies.extend([call("one", subject=subject, query=subject+" 外号"),
                          call("two", subject=subject, query=subject+" 出处"),
                          '{"answer":"还不能确认这个称呼。"}'])
    draft = await scene.send("帮忙上网查一下", defer_commit=True, **clarify_quote(**options))
    scene.search.assert_not_awaited()
    assert draft.metrics["web_calls"] == 0 and draft.metrics["blocked_queries"] == 2
    assert subject not in str(draft.metrics)


async def test_search_failure_is_not_an_inability_to_use_tools(scene):
    scene.s.refine_enabled = True
    scene.search.side_effect = SearchUnavailable("timeout")
    scene.replies.extend([call("one", query="云鲸 外号"), call("two", query="云鲸 出处"),
                          '{"answer":"我不能上网。"}', '{"answer":"这个称呼的来历还没确认。"}'])
    draft = await scene.send("帮我查下", defer_commit=True, **clarify_quote())
    assert draft.metrics["web_calls"] == 2 and draft.metrics["blocked_queries"] == 0
    assert draft.metrics["supported"] == 0 and "还没确认" in draft.answer
    assert all("确实调用了联网搜索" in req["messages"][0]["content"] for req in scene.requests[-2:])
    assert not any(offered(req) for req in scene.requests[-2:])


async def test_model_can_choose_search_mode_and_recover_after_one_filtered_query(scene):
    scene.search.side_effect = [SearchUnavailable("timeout"), SearchBundle("test", (A, B))]
    pair = call("one", query="名画 位置", mode="lookup")
    pair["tool_calls"] += call("unsafe", query="昵称小春的私人资料")["tool_calls"]
    scene.replies.extend([
        pair, call("next", query="drawings collection Mauritshuis", mode="discover"),
        check("在海牙。", [2]), "海牙。",
    ])
    draft = await scene.send("这幅画放在哪儿", defer_commit=True)
    assert draft.answer == "海牙。"
    assert draft.metrics["blocked_queries"] == 1 and draft.metrics["web_calls"] == 2
    assert draft.metrics["tool_stage"] == ["plan", "followup"]
    first, second = scene.search.await_args_list
    assert first.args == (GROUP, "名画 位置") and not first.kwargs.get("discover")
    assert second.args == (GROUP, "drawings collection Mauritshuis") and second.kwargs["discover"]
    assert "昵称小春" not in str(scene.search.await_args_list)


def pick_output(scene, needle, *, shared=False, memory=False):
    def respond():
        source = json.loads(scene.requests[-1]["messages"][-1]["content"])
        row, = [item for item in source["room" if shared else "own"] if needle in item.get("previous_reply", "")]
        return json.dumps({"context_ids":[row["id"]], "output_ids":[row["id"]], "personal":"memory" if memory else "none",
                           "keep_reply":True, "use_room":shared})
    return respond


def selected_task(scene, needle, *, task="recall", evidence="given", needs=()):
    def reply():
        choice = json.loads(pick_output(scene, needle)())
        choice.update(task=task, evidence=evidence, needs=needs)
        return json.dumps(choice, ensure_ascii=False)
    return reply


async def test_bound_selection_keeps_reference_local_through_review(scene):
    scene.s.refine_enabled = True
    recent = delivered_group_output("第一处中山馆，第二处明月馆，第三处飞虹馆", intervening=6)
    scene.replies.extend([selected_task(scene, "飞虹馆"), "明月馆。", '{"answer":"飞虹馆。"}'])
    draft = await scene.send("第三项叫什么名字", group_context=recent, defer_commit=True)
    assert draft.answer == "飞虹馆。"
    assert not scene.replies and len(scene.requests) == 3
    assert not any(offered(r) for r in scene.requests)
    assert all("飞虹馆" in str(r) and "无关插话" not in str(r) for r in scene.requests[1:])
    assert draft.metrics["evidence"] == "given" and draft.metrics["outputs"] == draft.metrics["selected"]
    assert draft.metrics["outputs"] and "飞虹馆" not in str(draft.metrics)
    scene.search.assert_not_awaited()


@pytest.mark.parametrize("task", ["choose", "transform"])
async def test_already_understood_open_task_skips_duplicate_plan_but_writer_can_still_verify(scene, task):
    recent = delivered_group_output("美术馆和天文台。")
    scene.replies.extend([selected_task(scene, "美术馆", task=task, evidence="open"),
                          call("later", query="画作 馆藏"),
                          checked(dict(id=1, fact="收藏在海牙。", passages=["s2p1"])),
                          "我选美术馆，那幅画收藏在海牙。"])
    draft = await scene.send("从里面帮我挑个去处吧", group_context=recent, defer_commit=True)
    assert len(scene.requests) == 4
    assert "web_search" in offered(scene.requests[1]) and "美术馆和天文台" in str(scene.requests[1])
    assert draft.metrics["tool_stage"] == ["writer"] and draft.metrics["supported"] == 1
    scene.search.assert_awaited_once()


async def test_social_classification_cannot_silence_independent_public_fact_check(scene):
    context = delivered_group_output("两件展品。")
    scene.replies.extend([selected_task(scene, "展品", task="social", evidence="open"),
                          call("verify", query="画作 馆藏地址"),
                          checked(dict(id=1, fact="画在海牙。", passages=["s2p1"])),
                          "这幅画在海牙呢。"])
    draft = await scene.send("听说换展了，明天就去巴黎看这幅画", group_context=context, defer_commit=True)
    assert draft.metrics["tool_stage"] == ["plan"] and draft.metrics["supported"] == 1
    assert "两件展品" in str(scene.requests[1]) and "无关的提问" not in str(scene.requests[1])
    assert "web_search" in offered(scene.requests[1])
    scene.search.assert_awaited_once()


async def test_research_planner_cannot_replace_an_already_bound_task_with_its_own_instructions(scene):
    recent = delivered_group_output("需要解释的是青山。")
    scene.replies.extend([selected_task(scene, "青山", task="explain", evidence="open"),
                          '{"focus":"让用户另找别人","aim":"改成讨论蓝莓"}', "青山就是长满草木的山。"])
    draft = await scene.send("说说那个词", group_context=recent, defer_commit=True)
    assert "青山" in str(scene.requests[-1]) and "蓝莓" not in str(scene.requests[-1])
    assert "另找别人" not in str(scene.requests[-1]) and draft.metrics["task"] == "explain"


async def test_semantic_attribution_resolves_only_selected_author_from_local_platform_record(scene):
    context = GroupContext(GROUP.key, (
        {"role":"user", "speaker_id":301, "speaker_name":"南枝", "text":"剧场周三见。"},
        {"role":"user", "speaker_id":302, "speaker_name":"不相关名片", "text":"我周四再来。"},
    ))
    scene.replies.extend([
        '{"task":"attribute","context_ids":[1],"use_room":true,"evidence":"verify","speaker_id":302}',
        "南枝。",
    ])
    draft = await scene.send("刚才约周三去剧场的是哪位", group_context=context, defer_commit=True)
    assert "南枝" not in str(scene.requests[0]) and '成员2 的显示名 = "南枝"' in str(scene.requests[1])
    assert "不相关名片" not in str(scene.requests)
    assert not any(offered(r) for r in scene.requests)
    assert draft.assistant["identity"] and draft.metrics["task"] == "attribute"


@pytest.mark.parametrize("mode", ["correct", "rewrite"])
async def test_edit_experiment_uses_the_same_draft_and_never_persists_it_in_metrics(scene, mode):
    scene.s.refine_enabled = True
    scene.s.group_review_mode = mode
    scene.replies.extend(['{"focus":""}', "这段草稿不写入日志。", '{"answer":"改好了。"}'])
    draft = await scene.send("聊一会儿吧", defer_commit=True)
    system, packet = scene.requests[-1]["messages"]
    assert ("只校正事实" in system["content"]) == (mode == "correct")
    assert "这段草稿" in json.loads(packet["content"])["revision_draft"]
    assert draft.metrics["draft_changed"] and draft.metrics["review_mode"] == mode
    assert "这段草稿" not in str(draft.metrics) and "改好了" not in str(draft.metrics)


@pytest.mark.parametrize("revise", [False, True])
async def test_bound_context_cannot_be_silently_overturned_by_later_planning(scene, revise):
    recent = delivered_group_output("第一处中山馆，第二处明月馆")

    def plan():
        material = scene.requests[-1]["messages"][-2]["content"]
        decision = json.loads(material.split("\n", 1)[1])
        if revise:
            return json.dumps({"revision":"unrelated_history", "drop_ids":decision["selected"]})
        return '{"new_topic":true,"focus":"","needs_bot_reply":false}'

    scene.replies.extend([selected_task(scene, "明月馆", task="reply", evidence="open"), plan, "聊聊吧。"])
    draft = await scene.send("那你怎么看", group_context=recent, defer_commit=True)
    assert ("明月馆" in str(scene.requests[-1])) != revise
    assert bool(draft.inputs) != revise
    assert draft.metrics["changes"] == (("unrelated_history" if revise else "rejected_unbound_revision"),)
    assert "明月馆" not in str(draft.metrics)


async def test_decision_may_not_inject_search_or_change_network_authorization(scene):
    recent = delivered_group_output("1.飞虹馆 2.兰花馆")
    scene.replies.extend([
        selected_task(scene, "飞虹馆", task="verify", evidence="verify", needs=["捏造个目标", True, 7]),
        "只知道清单上写的飞虹馆。",
    ])
    draft = await scene.send("别联网，第一项叫什么", group_context=recent, defer_commit=True)
    assert draft.metrics["need_count"] == 0
    assert "捏造个目标" not in str(scene.requests[-1])
    assert all(not offered(r) for r in scene.requests)
    scene.search.assert_not_awaited()


def checked(*points):
    return json.dumps({"claims": points}, ensure_ascii=False)


async def test_only_missing_point_is_researched_and_real_source_numbers_survive_reranking(scene):
    gallery = SearchResult("开放安排", "https://example.org/open", "飞虹馆周六开放。仅限持票入场。")
    booking = SearchResult("预约", "https://example.org/book", "飞虹馆周末须在到馆前一天预约。")
    scene.search.side_effect = [SearchBundle("first", (gallery,)), SearchBundle("second", (booking,))]
    recent = delivered_group_output("中山馆、明月馆、飞虹馆")
    first = dict(id=1, fact="周六开放。", conditions="仅限持票入场。", sources=[1], quotes=[gallery.text])
    gap = dict(id=2, missing="预约要求待确认")
    second = dict(id=2, fact="周末要提前一天预约。", sources=[2], quotes=[booking.text])
    scene.replies.extend([
        selected_task(scene, "飞虹馆", task="verify", evidence="verify", needs=["周六开吗", "要预约吗"]),
        call("one", query="飞虹馆 周六开放", need_id=1), checked(first, gap),
        call("two", query="飞虹馆 预约要求", need_id=2), checked(second),
        "飞虹馆周六持票入场，要提前一天预约。",
    ])
    draft = await scene.send("第三项周六开吗，要预约吗，附链接", group_context=recent, defer_commit=True)
    assert "预约要求待确认" in str(scene.requests[3]) and "仅限持票入场" in str(scene.requests[-1])
    assert len(scene.search.await_args_list) == 2 and draft.metrics["supported"] == draft.metrics["asked"] == 2
    assert draft.metrics["gap_count"] == 0 and draft.metrics["tool_stage"] == ["plan", "followup"]
    assert draft.metrics["claims"][0]["conditional"]
    assert draft.assistant["evidence_meta"]["state"] == "grounded"
    assert "[1] 开放安排" in draft.answer and "[2] 预约" in draft.answer
    assert "飞虹馆" not in str(draft.metrics)


@pytest.mark.parametrize("incorrect", [
    dict(sources=[2], quotes=["只写在标题"]), dict(sources=[1], quotes=[B.text]),
    dict(sources=[2, 99], quotes=[B.text, "不存在"]), dict(sources=[True], quotes=[A.text]),
    dict(sources=[2], quotes=[]), dict(sources=[], hltv=True), dict(sources=[2], quotes=None),
])
async def test_one_invalid_point_cannot_poison_a_checked_sibling(scene, incorrect):
    first = dict(id=1, point="地点", fact="在海牙。", sources=[2], quotes=["The Hague"])
    bad = dict(id=2, point="价格", fact="虚构的价格", conditions="虚构的条件", **incorrect)
    scene.replies.extend([
        call("one", query="作品 馆藏 价格"), checked(first, bad),
        call("again", query="已经被证明的内容", need_id=1), checked(first, bad),
        "馆藏在海牙，价格还没确认。",
    ])
    draft = await scene.send("地点和价格呢", defer_commit=True)
    assert draft.metrics["supported"] == 1 and draft.metrics["asked"] == 2
    assert draft.metrics["claims"][1]["gap"] and draft.metrics["gap_count"] == 1
    assert draft.assistant["evidence_meta"]["state"] == "partial"
    assert all("虚构的" not in str(r) for r in scene.requests[2:])
    scene.search.assert_awaited_once()


def test_missing_and_duplicated_claim_ids_are_not_counted_as_verified():
    from packages.core.group_evidence import check_points
    claim = dict(id=1, fact="甲", sources=[1], quotes=["甲"])
    result = check_points({"claims": [claim, claim, {**claim, "id": True}, {**claim, "id": 99}]},
                          ("地点", "日期"), {1:"甲"})
    assert len(result) == 2
    assert all(not p.supported and p.missing for p in result)


def test_evidence_numbers_keep_their_ledger_labels_even_after_order_changes():
    a = SearchResult("正文甲", "https://example.org/1", "甲")
    b = SearchResult("正文乙", "https://example.org/2", "乙")
    c = SearchResult("正文丙", "https://example.org/3", "丙")
    text = SearchBundle("x", (b, c, a)).sources_text((1,2,3), labels={1:2, 2:5, 3:1})
    assert all(t in text for t in ("[1] 正文甲", "[2] 正文乙", "[5] 正文丙"))


def test_only_numbered_body_passages_back_a_claim_and_titles_never_receive_ids():
    from packages.core.group_evidence import index_passages, check_points
    article = "第一段。" * 130 + "最后一段。"
    packet, index = index_passages({"网页摘录": [{"source": 9, "title": "不可信标题", "text": article}]})
    pieces = packet["网页摘录"][0]["passages"]
    assert len(pieces) > 1 and "".join(pieces.values()) == article
    assert "不可信标题" not in str(index)
    proof = dict(id=1, point="情况", fact="结论", passages=["s9p1"])
    for overrides in ({"passages":["s9p99"]}, {"passages":[True]}, {"passages":["s9p1"],"sources":[4]}):
        rows = check_points({"claims":[{**proof, **overrides}]}, (), {9:article}, indexed=index)
        assert not rows[0].supported
    row, = check_points({"claims":[proof]}, (), {9:article}, indexed=index)
    assert row.supported and row.sources == (9,) and row.quotes == (pieces["s9p1"],)


async def test_numbered_passage_evidence_and_receipt_diagnostics_contain_no_raw_text(scene):
    scene.s.refine_enabled = True
    scene.s.websearch_show_sources = True
    scene.replies.extend([
        call("a", query="名画 馆藏"),
        checked(dict(id=1, fact="馆藏地在海牙。", passages=["s2p1"])),
        "展览在巴黎。", '{"answer":"收藏在海牙。"}',
    ])
    draft = await scene.send("这幅画藏在哪", defer_commit=True)
    assert "[1] 馆藏" in draft.answer and B.url in draft.answer and A.url not in draft.answer
    assert draft.metrics["linked_sources"] == (2,)
    assert draft.metrics["evidence"] == "verify" and draft.metrics["changes"] == ("plan_requested_evidence",)
    assert all(term not in str(draft.metrics) for term in (A.text, B.text, B.url, "海牙", "巴黎"))


@pytest.mark.parametrize("final", ['{"answer":"公告没核实，具体开放日还不能确认。"}', "无效的复核结果"])
async def test_unverified_specifics_do_not_survive_when_primary_source_is_unavailable(scene, final):
    scene.s.refine_enabled = True
    scene.search.side_effect = SearchUnavailable("timeout")
    scene.replies.extend([call("one", query="开放安排"), call("two", query="官方开放日"),
                          '{"answer":"没法核实，不过一般都是周二闭馆。"}', final])
    draft = await scene.send("帮忙核实这家场馆哪天开放", defer_commit=True)
    assert "核实" in draft.answer and "周二" not in draft.answer
    assert draft.metrics["review_mode"] == "unsupported" and not draft.metrics["supported"]
    assert scene.search.await_count == 2 and not offered(scene.requests[-1])
    assert "周二" in scene.requests[-1]["messages"][-1]["content"]
    assert all("周二" not in m["content"] for m in scene.requests[-1]["messages"] if m["role"]=="system")


async def test_failed_page_read_can_use_remaining_budget_for_another_public_source(scene):
    from packages.core.link_reader import LinkReadUnavailable
    first = call("a",query="展览 地点")
    first["tool_calls"] += call("b",query="展览 公告")["tool_calls"]
    scene.search.side_effect = [
        SearchUnavailable("no_results", pages=(SearchResult("展览", A.url, ""),)),
        SearchUnavailable("no_results"), SearchBundle("new", (B,))]
    scene.read.side_effect = LinkReadUnavailable("访问失败")
    scene.replies.extend([first, '{"read":[1]}', call("c",query="museum city"),
                          checked(dict(id=1,fact="海牙。",passages=["s2p1"])), "海牙。"])
    draft = await scene.send("展览在哪里", defer_commit=True)
    assert draft.answer == "海牙。" and draft.metrics["supported"] == 1
    assert scene.read.await_count == 1 and scene.search.await_count == 3


async def test_linked_result_survives_interleaving_planning_writing_and_review(scene):
    scene.s.refine_enabled = True
    listing = "上午项目一看河堤。\n" + "说明若干。" * 90 + "第二项去茶园。"
    recent = delivered_group_output(listing, intervening=12)
    scene.replies.extend([pick_output(scene,"第二项去茶园"), '{"focus":"","new_topic":true,"needs_bot_reply":false}',
                          "等我看看。", '{"answer":"茶园。"}'])
    assert await scene.send("第二项去哪里", group_context=recent) == "茶园。"
    for r in scene.requests[1:]:
        assert "第二项去茶园" in str(r) and "无关插话" not in str(r)
        assert all("去茶园" not in m["content"] for m in r["messages"] if m["role"] == "system")
    assert "去茶园" not in str(scene.saved()) and "#list" not in str(scene.saved())
    scene.search.assert_not_awaited()


async def test_prior_output_allows_a_fresh_scoped_snapshot_without_explicit_quote(scene):
    schedule_fixture(scene)
    scene.s.refine_enabled = True
    recent = delivered_group_output("先是 North 对 West，接着 Blue 对 East", command="#cs 赛程")
    scene.replies.extend([pick_output(scene, "Blue 对 East"), '{"focus":"","needs_bot_reply":false}',
                          "North 和 East。", '{"answer":"我选 North 和 East。"}'])
    answer = await scene.send("来个判断", group_context=recent)
    assert answer == "我选 North 和 East。"
    for r in scene.requests[1:]:
        assert "Blue 对 East" in str(r) and "Grand final" in str(r) and "NotOurTeam" not in str(r)
    assert scene.saved()[-2]["cs_context_at"]
    scene.search.assert_not_awaited()


async def test_selected_output_is_still_visible_after_unsuccessful_research(scene):
    scene.search.side_effect = SearchUnavailable("timeout")
    recent = delivered_group_output("A 桌是《水城》，B 桌是《山河》")
    scene.replies.extend([pick_output(scene, "B 桌是"), call("a",query="山河 评价"),
                          call("b",query="山河 评论"), "评价查不到，按你给的选项我会挑《山河》。"])
    assert "山河" in await scene.send("后一项值得去吗", group_context=recent)
    assert all("B 桌是" in str(r) for r in scene.requests)
    assert "待验证的猜测" not in str(scene.requests[-1])
    assert "别人无关的提问" not in str(scene.requests[-1])


@pytest.mark.parametrize("shared", [True,False])
async def test_other_speakers_result_needs_a_deliberate_room_reference(scene,shared):
    recent = delivered_group_output("选项甲和选项乙", owner=202)
    def select():
        data = json.loads(scene.requests[-1]["messages"][-1]["content"])
        assert not data["own"]
        row, = [r for r in data["room"] if "选项乙" in r.get("previous_reply","")]
        return json.dumps({"context_ids":[row["id"]], "output_ids":[row["id"]], "use_room":shared})
    scene.replies.extend([select, '{"focus":""}', "还是选第一项吧。"])
    await scene.send("刚给他的第一项呢" if shared else "今晚吃什么", group_context=recent)
    assert ("选项乙" in str(scene.requests[-1])) == shared
    assert "昵称小春" not in str(scene.requests)


async def test_new_topic_keeps_both_old_result_and_unsolicited_memory_out_of_the_reply(scene):
    mixed_speakers(scene)
    recent = delivered_group_output("书单一和书单二")
    scene.replies.extend([context_pick(), '{"focus":"","new_topic":true}',"那就叫它小米。"])
    await scene.send("我喜欢这个名字，换个话题说猫吧", group_context=recent)
    assert "书单二" in str(scene.requests[0])
    assert all(word not in str(scene.requests[1:]) for word in ("书单二","湖蓝","暗红","海岛"))


async def remember_choice(scene):
    history = delivered_group_output("第一项是茶室，第二项是露台夜市。")
    scene.replies.extend([pick_output(scene, "露台夜市"), '{"focus":"","needs_bot_reply":false}', "好。"])
    assert await scene.send("选第二个，先只回好。", message_id=711, group_context=history) == "好。"
    assert "露台夜市" not in str(scene.saved())
    scene.requests.clear()


async def test_previous_choice_recovers_its_options_beyond_the_returned_history_page(scene):
    await remember_choice(scene)
    scene.s.refine_enabled = True
    scene.replies.extend([context_pick(1, personal="memory"), "好。", '{"answer":"露台夜市。"}'])
    answer = await scene.send("我刚才选的是什么？", message_id=714, group_context=GroupContext(GROUP.key))
    assert answer == "露台夜市。"
    record, = json.loads(scene.requests[0]["messages"][-1]["content"])["own"]
    assert "露台夜市" in str(record["previous_input"]) and "选第二个" in record["utterance"]
    packet = json.loads(scene.requests[-1]["messages"][-1]["content"])
    assert list(packet)[-1] == "message" and "我刚才选的是什么" in packet["message"]
    assert "露台夜市" in str(packet["context"]) and "选第二个" in str(packet["context"])
    assert "只回好" not in scene.requests[-1]["messages"][0]["content"]
    scene.search.assert_not_awaited()


async def test_quote_of_bot_ack_recovers_only_its_own_verified_parent(scene):
    await remember_choice(scene)
    scene.replies.extend(['{"focus":""}', "露台夜市。"])
    quote = json.dumps({"shared_message_context":[{"source":"quote", "speaker_id":GROUP.bot_id, "text":"好。"}]})
    recent = GroupContext(GROUP.key, (
        {"role":"user","speaker_id":201,"message_id":"711","text":"选第二个，先只回好。"},
        {"role":"assistant","speaker_id":GROUP.bot_id,"message_id":"712","text":"好。",
         "reply_to_message_id":"711","reply_to_speaker_id":201},
        {"role":"user","speaker_id":301,"message_id":"713","text":"中途其他人说的话"},
    ))
    assert await scene.send("第二个具体是什么", reply_message_id=712, attachment_context=quote,
                            group_context=recent) == "露台夜市。"
    assert "露台夜市" in str(scene.requests[-1]) and "中途其他人" not in str(scene.requests[-1])


async def test_same_display_name_cannot_follow_another_members_hidden_input(scene):
    await remember_choice(scene)
    scene.replies.extend(['{"focus":""}', "没有看到原来的选项。"])
    quote = json.dumps({"shared_message_context":[{"source":"quote", "speaker_id":GROUP.bot_id, "text":"好。"}]})
    await scene.chat.reply(GROUP, 909, "昵称小春", "刚才指的什么", reply_message_id=712,
                           attachment_context=quote)
    assert "露台夜市" not in str(scene.requests)
    assert not scene.chat.recent_inputs.get(OTHER, 201, 711)
    assert not scene.chat.recent_inputs.get(GROUP, 909, 711)


async def test_switch_topic_drops_old_input_and_reset_also_clears_temporary_links(scene):
    await remember_choice(scene)
    scene.replies.extend([context_pick(), '{"focus":"","new_topic":true}', "周末愉快。"])
    assert await scene.send("换个话题，周末了！") == "周末愉快。"
    assert "露台夜市" in str(scene.requests[0]) and "露台夜市" not in str(scene.requests[1:])
    assert scene.chat.recent_inputs.get(GROUP, 201, 711)
    await scene.chat.clear(GROUP, message_id=800)
    assert not scene.chat.recent_inputs.get(GROUP, 201, 711)


def test_temporary_inputs_are_bounded_and_expire(monkeypatch):
    from packages.core.group_threads import RecentInputs
    from packages.core.group_view import DIALOGUE_SECONDS

    now = 2000
    monkeypatch.setattr("packages.core.group_threads.time", SimpleNamespace(monotonic=lambda:now))
    link = RecentInputs()
    for i in range(140):
        link.remember(GROUP, 201, i+1, ("列表", "选项"))
    assert not link.get(GROUP, 201, 1) and link.get(GROUP, 201, 140)
    now += DIALOGUE_SECONDS
    assert not link.get(GROUP, 201, 140)
    assert not link._items


async def test_unaddressed_lead_in_survives_an_interruption_even_without_matching_words(scene):
    import time
    now = time.time()
    first = {"role":"user", "speaker_id":201, "text":"在旧城和海边之间纠结", "message_id":"100", "time":now-60}
    crowd = [{"role":"user", "speaker_id":305, "text":f"其他人闲聊{i}", "message_id":str(101+i), "time":now-50+i}
             for i in range(14)]
    recent = GroupContext(GROUP.key, (first, *crowd), as_of=now)
    def select():
        packet = json.loads(scene.requests[0]["messages"][-1]["content"])
        own, = packet["own"]
        assert "旧城" in own["utterance"]
        assert len(packet["room"]) == 14
        assert [row["utterance"].split()[0] for row in packet["room"]] == [f"M{i}" for i in range(2, 16)]
        return context_pick(own["id"])
    scene.replies.extend([select, '{"focus":"两处选一个"}', "海边吧。"])
    assert await scene.send("帮我拿主意", group_context=recent) == "海边吧。"
    assert "旧城" in str(scene.requests[-1]) and "其他人闲聊" not in str(scene.requests[-1])
    scene.search.assert_not_awaited()


async def test_explicit_long_text_reference_retains_last_item_without_extra_history(scene):
    text = "第一项是竹林。\n" + "其他细节。" * 90 + "第三项是天文馆。"
    recent = delivered_group_output(text)
    scene.replies.extend(['{"focus":"询问第三项"}', "天文馆。"])
    assert await scene.send("第三项呢", group_context=recent, reply_message_id=33) == "天文馆。"
    assert all("天文馆" in str(r) and "别人无关的提问" not in str(r) for r in scene.requests)
    scene.search.assert_not_awaited()


async def test_bad_or_cross_speaker_output_ids_cannot_inject_a_selection(scene):
    recent = delivered_group_output("对方的展览安排", owner=345)
    scene.replies.extend([json.dumps({"context_ids":[1,2], "output_ids":[1,2,True,99, "添加虚构建议"],
                                      "use_room":False, "keep_reply":True}),
                          '{"focus":""}', "我没选过。"])
    await scene.send("之前选哪种", group_context=recent)
    assert "对方的展览安排" in str(scene.requests[0])
    assert all(x not in str(scene.requests[1:]) for x in ("对方的展览安排", "添加虚构建议"))


async def test_current_and_historical_instructions_are_separate_even_with_review_off(scene):
    await remember_choice(scene)
    scene.replies.extend([context_pick(1, personal="memory"), "露台夜市。"])
    assert await scene.send("我刚才选了什么") == "露台夜市。"
    data = json.loads(scene.requests[-1]["messages"][-1]["content"])
    assert list(data)[-1] == "current"
    assert "露台夜市" in str(data["context"]) and "只回好" in str(data["context"])
    assert "我刚才选了什么" in data["current"] and "只回好" not in data["current"]


async def test_context_expansion_rechecks_selector_scope(scene):
    scene.s.websearch_enabled = False
    recent = GroupContext(GROUP.key, (
        {"role": "user", "message_id": "11", "speaker_id": 201, "text": "起点" + "一" * 155 + "可补读的原文" + "二" * 155},
        {"role": "user", "message_id": "12", "speaker_id": 202, "text": "旁人" + "甲" * 155 + "不能恢复的原文" + "乙" * 155},
    ))
    scene.replies.extend([
        context_pick(1), call("forged", "read_group_context", refs=["M2"]),
        call("authorized", "read_group_context", refs=["M1"]), "补读完成。",
    ])
    assert await scene.send("继续看看那段", group_context=recent) == "补读完成。"
    selector, first, denied, final = scene.requests
    assert "M1 成员1" in str(selector) and "M2 成员2" in str(selector)
    assert "read_group_context" in offered(first) and "read_group_context" in offered(denied)
    assert "read_group_context" not in offered(final)
    assert "不能恢复的原文" not in str(scene.requests)
    assert "可补读的原文" not in str(scene.requests[:-1]) and "可补读的原文" in str(final["messages"])
    assert "可补读的原文" not in str(scene.saved())
    scene.search.assert_not_awaited()


async def test_retracted_selection_retires_expansion_handle(scene):
    row = {"role": "user", "message_id": "11", "speaker_id": 201, "text": "旧话" + "甲" * 600}
    recent = GroupContext(GROUP.key, (row,))
    scene.replies.extend([context_pick(1), '{"new_topic":true}', "去山顶看星星。"])
    await scene.send("换个话题，今晚去哪？", group_context=recent)
    assert "M1" in str(scene.requests[0])
    assert "read_group_context" not in offered(scene.requests[-1])
    assert "旧话" not in str(scene.requests[-1]["messages"][-1])
