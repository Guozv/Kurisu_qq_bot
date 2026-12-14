"""Public fallback discovery never shares an account with a peer or trusts generated links."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from packages.core.chat import ChatService, ConversationScope
from packages.core.chatgpt_login import API, Access
from packages.core.chatgpt_search import ChatGPTSearch, Discovery, cited_pages
from packages.core.config import Settings
from packages.core.cs_memory import CsCoverage
from packages.core.db import Database
from packages.core.knowledge import KnowledgeTurn
from packages.core.link_reader import LinkReadUnavailable, Page
from packages.core.llm import LLMClient
from packages.core.research_sources import audit_draft, supplement
from packages.core.websearch import SearchBundle, SearchClient, SearchResult, SearchUnavailable

A = "https://news.example.org/a"
B = "https://gallery.example.com/visitors"
FAKE = "https://bad.example.net/madeup"
PRIVATE = ConversationScope(800, "private", 201)
GROUP = ConversationScope(800, "group", 101)


def result():
    return {
        "status": "completed",
        "output": [
            {
                "type": "web_search_call",
                "status": "completed",
                "action": {
                    "type": "search",
                    "sources": [
                        {"type": "url", "url": A},
                        {"type": "url", "url": B},
                        {"type": "url", "url": "http://127.0.0.1/path"},
                    ],
                },
            },
            {
                "type": "message",
                "role": "assistant",
                "content": [
                    {
                        "type": "output_text",
                        "text": "营业到晚上十点" + FAKE,
                        "annotations": [
                            {
                                "type": "url_citation",
                                "start_index": 0,
                                "end_index": 7,
                                "url": B,
                                "title": "介绍",
                            },
                            {
                                "type": "url_citation",
                                "start_index": 0,
                                "end_index": 1,
                                "url": FAKE,
                                "title": "伪造",
                            },
                        ],
                    }
                ],
            },
        ],
    }


def sse(payload):
    return httpx.Response(
        200,
        content="event: response.completed\ndata: "
        + json.dumps({"type": "response.completed", "response": payload})
        + "\n\n",
    )


def stub(tmp_path, post):
    backend = ChatGPTSearch(tmp_path, transport=httpx.MockTransport(post))
    backend.login = SimpleNamespace(
        access=Mock(return_value=Access("synthetic-bearer", "sample-model", "v1")),
        current=lambda revision: revision == "v1",
    )
    return backend


async def test_research_payload_has_only_public_lookup_and_verified_sources(tmp_path):
    def post(req):
        assert (
            req.headers["authorization"] == "Bearer synthetic-bearer" and str(req.url) == API + "/responses"
        )
        body = json.loads(req.content)
        assert body["input"] == [{"role": "user", "content": "Museum openings"}]
        assert body["store"] is False and body["stream"] is True
        assert body["tools"] == [{"type": "web_search", "external_web_access": True}]
        assert body["include"] == ["web_search_call.action.sources"]
        assert not set(body) & {"user", "temperature", "conversation", "max_tokens", "previous_response_id"}
        return sse(result())

    response = await stub(tmp_path, post).discover(["Museum openings"], allowed=lambda: True)
    assert response.state == "found" and [r.url for r in response.pages] == [B, A]
    assert all(not r.text and not r.summary and r.provider == "chatgpt" for r in response.pages)


@pytest.mark.parametrize(
    "change", ["incomplete", "no_call", "failed", "false_index", "no_annotations", "no_source"]
)
def test_only_tool_emitted_public_urls_survive(change):
    data = result()
    call, output = data["output"]
    if change == "incomplete":
        data["status"] = "incomplete"
    if change == "no_call":
        data["output"] = [output]
    if change == "failed":
        call["status"] = "failed"
    if change == "false_index":
        output["content"][0]["annotations"][0]["end_index"] = 999
    if change == "no_annotations":
        output["content"][0]["annotations"] = []
    if change == "no_source":
        call["action"]["sources"] = []
        output["content"][0]["annotations"] = []
    rows = cited_pages(data)
    if change in {"false_index", "no_annotations"}:
        assert [r.url for r in rows] == [A, B]
    else:
        assert rows == ()


@pytest.mark.parametrize(
    "query", ["私聊里的昵称", "QQ号 123456", "https://example.org", "我的邮箱账号", "a\nb", ""]
)
async def test_unsafe_input_never_reaches_login(tmp_path, query):
    client = stub(tmp_path, lambda r: pytest.fail("no external requests"))
    assert (await client.discover([query], allowed=lambda: True)).state == "blocked"
    client.login.access.assert_not_called()


@pytest.mark.parametrize("code", [401, 403, 429, 500, 302, 200])
async def test_official_provider_failure_is_bounded_and_drops_partial_stream(tmp_path, code):
    def post(request):
        return httpx.Response(
            code,
            headers={"location": FAKE},
            text='data: {"type":"response.output_text.delta","delta":"先发这段"}\n\n',
        )

    result = await stub(tmp_path, post).discover(["Museum hours"], allowed=lambda: True)
    assert not result.pages and result.state != "found"


@pytest.fixture
def scene(tmp_path):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path,
        allowed_groups="101",
        bot_qq=800,
        owner_qq=201,
        llm_base_url="https://ws-tests.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        llm_model="deepseek-v4.1-flash-1017",
        llm_api_key="fake",
        group_chat_persona="kurisu",
        group_chat_thinking="enabled",
        private_chat_thinking="enabled",
        private_chat_persona="kurisu",
        chatgpt_search_enabled=True,
        chatgpt_search_dir=tmp_path / "credentials",
        refine_enabled=False,
    )
    requests, replies = [], []

    def post(req):
        requests.append(json.loads(req.content))
        assert replies, "unexpected model call"
        value = replies.pop(0)
        message = {"content": value} if isinstance(value, str) else value
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", **message}}]})

    client = LLMClient(settings, transport=httpx.MockTransport(post))
    search = SearchClient(settings)
    search.search = AsyncMock(side_effect=SearchUnavailable("no_results"))
    db = Database(settings.database_path)
    chat = ChatService(settings, db, client, search=search)
    chat.link_reader = SimpleNamespace(
        read=AsyncMock(return_value=Page(B, "开放时间", "博物馆周日开到五点。"))
    )
    backup = SimpleNamespace(
        discover=AsyncMock(
            return_value=Discovery("found", (SearchResult("官方", B, "", provider="chatgpt"),), "v1")
        ),
        login=SimpleNamespace(current=lambda v: v == "v1"),
    )
    chat.backup_search = backup
    return SimpleNamespace(
        s=settings, requests=requests, replies=replies, chat=chat, search=search, backup=backup
    )


def call(query="博物馆 周日 开放时间"):
    return {
        "tool_calls": [
            {
                "id": "one",
                "type": "function",
                "function": {
                    "name": "web_search",
                    "arguments": json.dumps({"query": query, "mode": "lookup"}, ensure_ascii=False),
                },
            }
        ]
    }


@pytest.mark.parametrize("scope", [GROUP, PRIVATE])
async def test_owner_group_and_private_find_answer_through_independent_research(scene, scope):
    scene.replies.extend(
        [call(), '{"claims":[{"id":1,"fact":"周日开到五点。","passages":["s1p1"]}]}', "周日开到五点。"]
    )
    draft = await scene.chat.reply(scope, 201, "用户甲", "博物馆星期天开到几点？", defer_commit=True)
    assert "周日开到五点" in draft.answer and "来源：" not in draft.answer and B not in draft.answer
    assert scene.backup.discover.await_count == 1
    assert scene.backup.discover.await_args.args == (["博物馆 周日 开放时间"],)
    assert draft.metrics["secondary"] == "read" and draft.metrics["supported"] == 1
    assert "用户甲" not in str(draft.metrics) and "博物馆" not in str(draft.metrics)


async def test_grounded_primary_never_spends_owner_plan(scene):
    scene.search.search.side_effect = None
    scene.search.search.return_value = SearchBundle("开放", (SearchResult("博物馆", A, "周日开到五点。"),))
    scene.replies.extend(
        [call(), '{"claims":[{"id":1,"fact":"周日开到五点。","passages":["s1p1"]}]}', "开到五点。"]
    )
    draft = await scene.chat.reply(GROUP, 201, "用户甲", "博物馆星期天开到几点？", defer_commit=True)
    assert draft.answer == "开到五点。" and "secondary" not in draft.metrics
    scene.backup.discover.assert_not_awaited()


@pytest.mark.parametrize(
    "who,scope,text",
    [
        (None, GROUP, "全群都用这个账号"),
        (0, GROUP, "帮我搜一下"),
        (-1, GROUP, "帮我搜一下"),
        (800, GROUP, "帮我搜一下"),
        (201, ConversationScope(801, "group", 101), "搜一下"),
        (201, ConversationScope(800, "private", 202), "查证"),
        (202, ConversationScope(800, "private", 202), "查证"),
        (201, ConversationScope(800, "group", 105), "搜一下"),
        (201, GROUP, "别联网，直接聊"),
        (201, GROUP, "只用 HLTV 工具查"),
        (201, GROUP, "我叫什么名字"),
    ],
)
async def test_gates_do_not_depend_on_nickname_or_model(scene, who, scope, text):
    turn = KnowledgeTurn(scene.chat, scope, text, CsCoverage(), sender=who)
    turn.public_queries.append(("Museum hours", None))
    assert not await supplement(turn)
    scene.backup.discover.assert_not_awaited()


async def test_revocation_in_flight_and_at_most_one_attempt_on_outage(scene):
    turn = KnowledgeTurn(scene.chat, GROUP, "开到几点", CsCoverage(), sender=201)
    turn.public_queries.append(("Museum hours", None))

    def revoke(*args, **kw):
        scene.chat.db.set_state("access", "groups", [])
        return Discovery("found", (SearchResult("标题", B, "", provider="chatgpt"),), "v1")

    scene.backup.discover.side_effect = revoke
    assert not await supplement(turn)
    scene.chat.link_reader.read.assert_not_awaited()
    scene.chat.db.set_state("access", "groups", [101])
    assert not await supplement(turn)
    assert scene.backup.discover.await_count == 1


async def test_failed_first_provider_recovers_by_changing_strategy_once(scene):
    # When backup search is disabled, the main provider's multi-round discovery mode recovers.
    scene.s.chatgpt_search_enabled = False
    page = SearchResult("周日营业时间", B, "")
    scene.search.search.side_effect = [
        SearchUnavailable("no_results"),
        SearchBundle("博物馆", (), state="unverified", pages=(page,)),
    ]
    scene.replies.extend(
        [
            call(),
            '{"read":[1]}',
            '{"claims":[{"id":1,"fact":"周日开到五点。","passages":["s1p1"]}]}',
            "周日开到五点。",
        ]
    )
    draft = await scene.chat.reply(GROUP, 202, "用户甲", "博物馆星期天开到几点？", defer_commit=True)
    assert draft.answer == "周日开到五点。"
    first, second = scene.search.search.await_args_list
    assert first.args == second.args and not first.kwargs.get("discover") and second.kwargs["discover"]
    assert draft.metrics["tool_stage"] == ["plan", "discovery_retry"]
    assert draft.metrics["search_errors"] == ["no_results"]
    assert draft.metrics["web_calls"] == 2 and not draft.metrics.get("secondary")
    scene.backup.discover.assert_not_awaited()


@pytest.mark.parametrize("problem", ["quota", "authorization", "unsupported", "unavailable", "not_connected"])
async def test_no_second_billing_and_primary_result_is_retained(scene, problem):
    first = SearchResult("开放时间", A, "周日上午开放。")
    turn = KnowledgeTurn(scene.chat, PRIVATE, "博物馆几点开放", CsCoverage(), sender=201)
    turn.set_results("博物馆", "博物馆 周日上午", (first,))
    original = turn.bundle
    turn.public_queries.append(("博物馆 周日", None))
    scene.backup.discover.return_value = Discovery(problem)
    assert not await supplement(turn)
    assert not await supplement(turn)
    assert scene.backup.discover.await_count == 1
    assert turn.bundle == original and turn.backup_status == problem


async def test_revoked_while_reading_does_not_become_evidence(scene):
    turn = KnowledgeTurn(scene.chat, PRIVATE, "这家博物馆周末开门吗", CsCoverage(), sender=201)
    turn.public_queries.append(("博物馆 周日", None))

    def revoke(*a, **kw):
        scene.backup.login.current = lambda v: False
        return Page(B, "官方", "旧账号里的数据")

    scene.chat.link_reader.read.side_effect = revoke
    assert not await supplement(turn)
    assert turn.bundle is None and len(turn.failed_pages) == 1
    result = await turn.dispatch("read_webpage", dict(source_id=1))
    assert "旧账号" not in str(result)
    scene.chat.link_reader.read.assert_awaited_once()


async def test_gap_retry_preserves_public_terms_drops_answered_items_and_untrusted_raw_gap(scene):
    from packages.core.group_evidence import Point

    turn = KnowledgeTurn(scene.chat, GROUP, "几点开门，怎么预约？", CsCoverage(), sender=201)
    turn.points = (
        Point(1, "几点开门", "九点", sources=(4,)),
        Point(2, "怎么预约", missing="未核实的原始聊天"),
    )
    turn.public_queries = [("博物馆 开放时间", 1), ("博物馆 预约", 2)]
    assert await supplement(turn)
    assert scene.backup.discover.await_args.args == (["博物馆 预约"],)
    assert "聊天" not in str(scene.backup.discover.await_args)
    assert not await supplement(turn)


def test_original_material_keeps_exact_paragraph_after_new_rerank(scene):
    from packages.core.group_agent import _evidence
    from packages.core.group_evidence import Point

    turn = KnowledgeTurn(scene.chat, PRIVATE, "展览有哪些安排", CsCoverage(), sender=201)
    sentence = "周日的回顾展可在闭馆前一小时入场。"
    early = SearchResult("回顾展", A, "背景材料。" * 410 + sentence + "介绍回顾展。" * 200)
    turn.set_results("画展", "展览 回顾展", (early,))
    turn.points = (Point(1, "参观时间", sentence, sources=(1,), quotes=(sentence,)),)
    many = [
        SearchResult("新的查询结果", f"https://museum{i}.org/late", "含详细预约要求。", direct=True)
        for i in range(15)
    ]
    turn.set_results("预约", "展览 购票 预约", (*many, *turn.bundle.results))
    evidence, ids = _evidence(turn)
    assert ids[1] == 1
    assert sentence in evidence["网页摘录"][0]["text"]
    assert turn.bundle.results[0].retrieval_query == "展览 回顾展"
    assert len(turn.bundle.results) <= 12


async def test_secondary_is_disabled_after_public_query_policy_denial(scene):
    turn = KnowledgeTurn(scene.chat, GROUP, "什么时候开馆", CsCoverage(), sender=201)
    turn.public_queries.append(("博物馆 开馆", None))
    turn.search_errors.append("denied")
    assert not await supplement(turn)
    scene.backup.discover.assert_not_awaited()


async def test_empty_discovery_can_recover_once_after_duplicate_query(scene):
    from packages.core.research_sources import broaden

    turn = KnowledgeTurn(scene.chat, PRIVATE, "什么时候开馆", CsCoverage(), sender=201)
    turn.discovery_attempted = True
    turn.web_calls = 1
    turn.search_errors = ["timeout"]
    turn.count = turn.limit
    turn.public_queries = [("博物馆 开馆", None)]
    scene.search.search.side_effect = None
    scene.search.search.return_value = SearchBundle("博物馆", (SearchResult("馆方", A, "周日开馆"),))
    assert await broaden(turn)
    assert turn.bundle.results[0].text == "周日开馆"
    assert not await broaden(turn)
    scene.search.search.assert_awaited_once_with(PRIVATE, "博物馆 开馆", discover=False, retry=False)


async def test_an_original_in_another_language_is_visible_to_the_fact_check(scene):
    scene.search.search.side_effect = None
    scene.search.search.return_value = SearchBundle("新作", (), pages=(SearchResult("Publisher", B, ""),))
    scene.chat.link_reader.read.return_value = Page(
        B, "Publisher", "The River Map supports up to three players."
    )
    scene.replies.extend(
        [
            call("The River Map multiplayer"),
            '{"read":[1]}',
            '{"claims":[{"id":1,"fact":"最多三人。","passages":["s1p1"]}]}',
            "最多三人。",
        ]
    )
    draft = await scene.chat.reply(GROUP, 202, "用户乙", "《河流图》最多几个人玩？", defer_commit=True)
    assert draft.answer == "最多三人。" and draft.metrics["supported"] == 1
    assert "up to three players" in str(scene.requests[2]) and B not in str(scene.requests[2])


async def test_partial_only_is_marked_during_writing_and_review(scene):
    scene.s.chatgpt_search_enabled = False
    scene.s.refine_enabled = True
    scene.search.search.side_effect = None
    scene.search.search.return_value = SearchBundle("展览", (SearchResult("展览", A, "去年已经筹备"),))
    first = call("展览 今年")
    first["tool_calls"][0]["function"]["arguments"] = json.dumps({"query": "展览 今年", "mode": "discover"})
    facts = '{"claims":[{"id":1,"fact":"去年已经筹备。","missing":"没有实际进展","passages":["s1p1"]}]}'
    scene.replies.extend([first, facts, "今年还没开放。", '{"answer":"去年在筹备，今年开没开我还没查到。"}'])
    draft = await scene.chat.reply(GROUP, 202, "甲", "展览现在开门了吗", defer_commit=True)
    assert draft.assistant["evidence_meta"]["state"] == "partial"
    assert "partial_ids" in str(scene.requests[-2])
    packet = json.loads(scene.requests[-1]["messages"][-1]["content"])
    assert packet["partial_ids"] == [1]
    assert "去年在筹备" in draft.answer


def test_translated_question_cannot_truncate_distant_numeric_answer_a_second_time(scene):
    from packages.core.group_agent import _evidence
    from packages.core.group_evidence import index_passages

    turn = KnowledgeTurn(scene.chat, PRIVATE, "有什么限制？", CsCoverage(), sender=201)
    paragraph = "The exact per-request ceiling is 853 units."
    long_doc = ("Aurelia-X setup and instructions. " * 112) + paragraph + "\n" + "Further information. " * 35
    turn.set_results("Aurelia-X", "Aurelia-X 限制", (SearchResult("Aurelia-X", A, long_doc, direct=True),))
    assert paragraph not in turn.material()["results"][0]["text"]
    raw, ids = _evidence(turn)
    assert paragraph in raw["网页摘录"][0]["text"] and ids == {1: 1}
    _, index = index_passages(raw)
    assert any("853" in text for _, text in index.values())


async def test_requested_official_origin_is_decided_before_showing_competing_facts(scene):
    official = SearchResult("Handbook", B, "")
    mirror = SearchResult("Manual", A, "")
    scene.search.search.side_effect = None
    scene.search.search.return_value = SearchBundle("博物馆", (), pages=(official, mirror))
    scene.chat.link_reader.read.side_effect = lambda url, **kw: Page(
        url, "馆藏", "周日五点。" if url == B else "旧镜像九点。"
    )
    scene.replies.extend(
        [
            call(),
            '{"read":[1,2]}',
            '{"restricted":true,"allow":[1]}',
            '{"claims":[{"id":1,"fact":"周日五点。","passages":["s1p1"]}]}',
            "周日五点。",
        ]
    )
    draft = await scene.chat.reply(
        GROUP, 202, "用户乙", "博物馆星期天开到几点，给官方依据", defer_commit=True
    )
    assert B in draft.answer and A not in draft.answer and "五点" in draft.answer
    assert "旧镜像九点" not in str(scene.requests[3]) and "周日五点" in str(scene.requests[3])
    assert not scene.requests[2].get("tools")
    assert scene.requests[2]["messages"][-1]["role"] == "user"


@pytest.mark.parametrize(
    "raw",
    [
        '{"restricted":true,"allow":[2]}',
        '{"restricted":true,"allow":[true]}',
        '{"restricted":true,"allow":[]}',
        "broken",
    ],
)
async def test_no_injected_source_enters_source_check(scene, raw):
    from packages.core.group_agent import _requested_sources

    turn = KnowledgeTurn(scene.chat, PRIVATE, "给官方依据", CsCoverage(), sender=201)
    scene.replies.append(raw)
    assert await _requested_sources(turn, [{"source": 1, "title": "公告", "text": "材料"}]) == []
    assert "材料" not in scene.requests[0]["messages"][-1]["content"]


@pytest.mark.parametrize("end", ["ok", "disconnect", "mismatch", "incomplete", "duplicate"])
async def test_plan_stream_collects_only_finalized_items_from_the_same_complete_response(tmp_path, end):
    events = [{"type": "response.created", "response": {"id": "test-1"}}]
    for i, item in enumerate(result()["output"]):
        events.append({"type": "response.output_item.done", "output_index": i, "item": item})
    if end == "duplicate":
        events.append(events[-1])
    if end != "disconnect":
        events.append(
            dict(
                type="response.completed",
                response={
                    "status": "incomplete" if end == "incomplete" else "completed",
                    "id": "different" if end == "mismatch" else "test-1",
                    "output": [],
                },
            )
        )
    body = "".join(
        "event: " + event["type"] + "\r\ndata: " + json.dumps(event) + "\r\n\r\n" for event in events
    )
    service = stub(tmp_path, lambda request: httpx.Response(200, content=body))
    found = await service.discover(["Museum hours"], allowed=lambda: True)
    assert [r.url for r in found.pages] == ([B, A] if end == "ok" else [])


async def test_allowed_group_peer_uses_gpt_supplement(scene):
    scene.replies.extend(
        [call(), '{"claims":[{"id":1,"fact":"周日开到五点。","passages":["s1p1"]}]}', "周日开到五点。"]
    )
    draft = await scene.chat.reply(GROUP, 202, "用户乙", "博物馆星期天开到几点？", defer_commit=True)
    assert "周日开到五点" in draft.answer and "来源：" not in draft.answer and B not in draft.answer
    assert scene.backup.discover.await_count == 1
    assert scene.backup.discover.await_args.args == (["博物馆 周日 开放时间"],)
    assert draft.metrics["secondary"] == "read"
    assert draft.metrics["secondary_mode"] == "supplement"


async def test_evidence_conflict_triggers_gpt_supplement_and_passes_notes_to_check(scene):
    scene.search.search.side_effect = None
    scene.search.search.return_value = SearchBundle(
        "博物馆", (SearchResult("旧帖", A, "以前写着开到七点，有人说改成五点。"),)
    )
    scene.backup.discover.return_value = Discovery(
        "found",
        (SearchResult("官方", B, "", provider="chatgpt"),),
        "v1",
        summary="官网公告写明周日开到五点。",
    )
    scene.replies.extend(
        [
            call(),
            '{"claims":[{"id":1,"fact":"曾写七点。","passages":["s1p1"]}],"conflict":true}',
            '{"claims":[{"id":1,"fact":"周日开到五点。","passages":["s2p1"]}],"conflict":false}',
            "周日开到五点。",
        ]
    )
    draft = await scene.chat.reply(GROUP, 202, "用户乙", "博物馆星期天开到几点？", defer_commit=True)
    assert "周日开到五点" in draft.answer and "来源：" not in draft.answer and B not in draft.answer
    assert scene.backup.discover.await_count == 1
    assert scene.backup.discover.await_args.kwargs["conflict"] is True
    assert "GPT补充核对意见" in str(scene.requests[2])
    assert "官网公告写明周日开到五点。" in str(scene.requests[2])
    assert draft.metrics["secondary"] == "read"


@pytest.mark.parametrize("revoked", [False, True])
async def test_supplement_falls_back_to_gpt_summary_when_pages_unreadable_and_fails_closed_if_revoked(
    scene, revoked
):
    scene.backup.discover.return_value = Discovery(
        "found",
        (SearchResult("官方", B, "", provider="chatgpt"),),
        "v1",
        summary="官网最新通知写明周日开到五点。",
    )

    def read(*a, **kw):
        if revoked:
            scene.backup.login.current = lambda v: False
        raise LinkReadUnavailable("blocked")

    scene.chat.link_reader.read.side_effect = read
    if revoked:
        turn = KnowledgeTurn(scene.chat, GROUP, "博物馆周末开到几点", CsCoverage(), sender=202)
        turn.public_queries.append(("博物馆 周日", None))
        assert not await supplement(turn)
        assert turn.backup_status == "revoked" and turn.bundle is None and not turn.backup_notes
    else:
        scene.replies.extend(
            [call(), '{"claims":[{"id":1,"fact":"周日开到五点。","passages":["s1p1"]}]}', "周日开到五点。"]
        )
        draft = await scene.chat.reply(GROUP, 202, "用户乙", "博物馆星期天开到几点？", defer_commit=True)
        assert "周日开到五点" in draft.answer and "来源：" not in draft.answer and B not in draft.answer
        assert draft.metrics["secondary"] == "advised"
        assert draft.metrics["secondary_mode"] == "supplement"


async def test_chatgpt_search_audit_protocol_privacy_and_stream_validation(tmp_path):
    verdict_json = {
        "verdict": "corrected",
        "corrections": "实际默认端口是 8443，见 " + FAKE,
        "verified_facts": "默认端口 8443",
        "missing": "",
    }
    payload = result()
    payload["output"][1]["content"][0]["text"] = json.dumps(verdict_json, ensure_ascii=False)

    def post(req):
        body = json.loads(req.content)
        assert body["store"] is False and body["stream"] is True
        assert body["tools"] == [{"type": "web_search", "external_web_access": True}]
        assert not set(body) & {"user", "temperature", "conversation", "max_tokens", "previous_response_id"}
        return sse(payload)

    audit_res = await stub(tmp_path, post).audit(
        question="某服务默认端口是多少？",
        draft="默认端口是 8080。",
        queries=["某服务 默认端口"],
        today="2026-12-14",
        allowed=lambda: True,
    )
    assert audit_res.state == "found" and audit_res.verdict == "corrected"
    assert FAKE not in audit_res.corrections and "8443" in audit_res.corrections
    assert [r.url for r in audit_res.pages] == [B, A]

    blocked_client = stub(tmp_path, lambda r: pytest.fail("no external requests"))
    blocked = await blocked_client.audit(
        question="QQ号 123456 是谁",
        draft="大概是某个群友",
        allowed=lambda: True,
    )
    assert blocked.state == "blocked"
    blocked_client.login.access.assert_not_called()

    bad_payload = result()
    bad_payload["output"][1]["content"][0]["text"] = "not json"
    invalid = await stub(tmp_path, lambda r: sse(bad_payload)).audit(
        question="某服务默认端口", draft="默认 8080", allowed=lambda: True
    )
    assert invalid.state == "invalid_response"


@pytest.mark.parametrize("verdict", ["corrected", "confirmed"])
async def test_review_gpt_audit_corrects_and_confirms_without_meta_talk(scene, verdict):
    scene.s.refine_enabled = True
    scene.backup.audit = AsyncMock(
        return_value=Discovery(
            "found",
            (SearchResult("官方", B, "", provider="chatgpt"),) if verdict == "corrected" else (),
            "v1",
            summary="官方文档写明默认端口是 8443。" if verdict == "corrected" else "",
            verdict=verdict,
            corrections="默认端口不是 8080，而是 8443。" if verdict == "corrected" else "",
        )
    )
    scene.replies.extend(
        [
            '{"aim":"回答具体技术参数","focus":"某协议默认端口"}',
            "那个协议默认端口是 8080。",
            json.dumps(
                {
                    "answer": "那个协议默认端口是 8080。",
                    "verify_with_gpt": True,
                    "verify_focus": "某协议默认端口",
                },
                ensure_ascii=False,
            ),
        ]
    )
    if verdict == "corrected":
        scene.replies.append('{"answer":"笨蛋，那个协议默认端口是 8443 才对。"}')
    draft = await scene.chat.reply(GROUP, 202, "用户乙", "某协议默认端口是多少", defer_commit=True)
    assert scene.backup.audit.await_count == 1
    assert draft.metrics["secondary_mode"] == "audit"
    if verdict == "corrected":
        assert draft.answer == "笨蛋，那个协议默认端口是 8443 才对。"
        assert draft.metrics["secondary"] == "corrected"
        assert draft.metrics["secondary_changed"] is True
        assert "gpt_fact" in draft.metrics["edit_reasons"]
    else:
        assert draft.answer == "那个协议默认端口是 8080。"
        assert draft.metrics["secondary"] == "confirmed"
        assert "secondary_changed" not in draft.metrics


async def test_at_most_one_gpt_call_per_turn_even_with_conflict_and_review_request(scene):
    scene.s.refine_enabled = True
    scene.backup.audit = AsyncMock(side_effect=AssertionError("audit must not run after supplement"))
    scene.replies.extend(
        [
            call(),
            '{"claims":[{"id":1,"fact":"周日开到五点。","passages":["s1p1"]}]}',
            "周日开到五点。",
            json.dumps({"answer": "周日开到五点。", "verify_with_gpt": True}, ensure_ascii=False),
        ]
    )
    draft = await scene.chat.reply(GROUP, 202, "用户乙", "博物馆星期天开到几点？", defer_commit=True)
    assert "周日开到五点" in draft.answer
    assert scene.backup.discover.await_count == 1
    assert scene.backup.audit.await_count == 0


async def test_casual_banter_personal_and_forecast_turns_never_trigger_gpt(scene):
    scene.s.refine_enabled = True
    scene.backup.audit = AsyncMock()
    scene.replies.extend(
        [
            '{"aim":"回应打招呼","task":"social","evidence":"open","needs":[]}',
            "干嘛，有事快说。",
            '{"keep":true}',
            "你不就是用户乙嘛。",
            '{"keep":true}',
            '{"aim":"主观猜个比分","task":"forecast","deliverable":"score","evidence":"open","needs":[]}',
            "我押绿龙 2:1 赢。",
            '{"keep":true}',
        ]
    )
    await scene.chat.reply(GROUP, 202, "用户乙", "你好呀", defer_commit=True)
    await scene.chat.reply(GROUP, 202, "用户乙", "我叫什么名字", defer_commit=True)
    await scene.chat.reply(GROUP, 202, "用户乙", "今晚绿龙打小蜜蜂谁赢，猜个比分", defer_commit=True)
    scene.backup.discover.assert_not_awaited()
    scene.backup.audit.assert_not_awaited()


async def test_audit_draft_blocks_private_leaks(scene):
    scene.backup.audit = AsyncMock()
    turn = KnowledgeTurn(
        scene.chat, GROUP, "查证一下这件事", CsCoverage(), names=("小明同学",), sender=202
    )
    assert await audit_draft(turn, "小明同学说默认端口是 8080", focus="某协议端口") is None
    assert await audit_draft(turn, "默认端口是 8080", focus="成员1问的端口") is None
    assert await audit_draft(turn, "QQ 123456 的端口是 8080", focus="某协议端口") is None
    scene.backup.audit.assert_not_awaited()


async def test_sources_attached_only_when_explicitly_requested(scene):
    scene.replies.extend(
        [
            call(),
            '{"restricted":false}',
            '{"claims":[{"id":1,"fact":"周日开到五点。","passages":["s1p1"]}]}',
            "周日开到五点。",
            call(),
            '{"claims":[{"id":1,"fact":"周日开到五点。","passages":["s1p1"]}]}',
            "周日开到五点。",
        ]
    )
    with_sources = await scene.chat.reply(
        GROUP, 202, "用户乙", "博物馆星期天开到几点，给来源", defer_commit=True
    )
    assert "周日开到五点" in with_sources.answer and "来源：" in with_sources.answer and B in with_sources.answer

    no_sources = await scene.chat.reply(
        GROUP, 202, "用户乙", "博物馆星期天开到几点，不要链接", defer_commit=True
    )
    assert "周日开到五点" in no_sources.answer and "来源：" not in no_sources.answer and B not in no_sources.answer
