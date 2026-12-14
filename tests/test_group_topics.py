"""Scope, precedence and mid-turn progress with a real router and isolated providers."""

import json
import time
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.router import Request, Router
from packages.core.chat import ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_decision import ContextDecision
from packages.core.group_edit import loses_score, premature_finish, read_edit, reflects_update
from packages.core.group_topics import group_topics
from packages.core.websearch import SearchBundle, SearchResult, SearchUnavailable
from scripts.eval_group_followup import SCOPE, add_map, inputs, seed_match


def choice(task="reply", topic="event", ids=(1,), mode="given", **other):
    return json.dumps(
        dict(
            context_ids=[],
            personal="none",
            task=task,
            topic_use=topic,
            topic_ids=list(ids),
            evidence=mode,
            **other,
        ),
        ensure_ascii=False,
    )


def call(q, ident="lookup"):
    return {
        "tool_calls": [
            {
                "id": ident,
                "type": "function",
                "function": {"name": "web_search", "arguments": json.dumps({"query": q}, ensure_ascii=False)},
            }
        ]
    }


class Model:
    def __init__(self):
        self.queue = []
        self.calls = []

    async def complete_message(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        assert self.queue, "unexpected model call"
        answer = self.queue.pop(0)
        if callable(answer):
            answer = answer(messages, kwargs)
        return {"content": answer} if isinstance(answer, str) else answer

    async def complete(self, messages, **kwargs):
        result = await self.complete_message(messages, **kwargs)
        assert not result.get("tool_calls")
        return result["content"]


@pytest.fixture
def app(tmp_path):
    settings = Settings(
        _env_file=None,
        bot_qq=800,
        owner_qq=9,
        allowed_groups="101,102",
        data_dir=tmp_path,
        chatgpt_web_enabled=False,
        group_context_enabled=False,
        hltv_tool_mode="off",
        cs_enabled=True,
        sticker_enabled=False,
        group_chat_thinking="enabled",
        group_chat_persona="kurisu",
        refine_enabled=False,
        linkreader_enabled=False,
        llm_base_url="https://ws-test.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        llm_model="deepseek-v4.1-flash-1017",
        llm_api_key="test",
    )
    router = Router(settings, Database(settings.database_path), Model())
    router.chat.search.search = AsyncMock(side_effect=AssertionError("unexpected lookup"))
    return router


def test_scope_recheck_score_order_and_published_veto(app):
    stamp = time.time()
    seed_match(app.cs, stamp, 3)
    (topic,) = group_topics(app.cs, SCOPE, now=stamp)
    assert topic.facts["confirmed_map_wins"] == [1, 2]
    assert topic.facts["map_order"]["4"] == "Cache"
    assert topic.evidence()["last_confirmed_map"] == 3
    assert "1-2" in topic.evidence()["confirmed"]
    assert "final_score" not in topic.facts
    for scope in (
        ConversationScope(800, "private", 101),
        ConversationScope(800, "group", 102),
        ConversationScope(801, "group", 101),
    ):
        assert not group_topics(app.cs, scope)
    assert not group_topics(app.cs, SCOPE, now=stamp + 24 * 3600)
    assert not group_topics(app.cs, SCOPE, now=stamp - 20000)
    app.db.set_state("features", "cs", False)
    assert not group_topics(app.cs, SCOPE)
    app.db.set_state("features", "cs", True)
    app.cs.unsubscribe(101, "event", 55)
    assert not group_topics(app.cs, SCOPE)


def test_unconfirmed_veto_and_mismatched_sides_cannot_prove_a_map(app):
    stamp = time.time()
    seed_match(app.cs, stamp, 3)
    with app.db.transaction() as c:
        c.execute("UPDATE outbox SET status='uncertain' WHERE message_format='text'")
        c.execute(
            "UPDATE cs_reports SET payload=json_set(payload,'$.team_ids',json('[72,71]'),"
            "'$.maps[0].score',json('[13,5]')) WHERE id=1"
        )
    (item,) = group_topics(app.cs, SCOPE)
    assert "veto" not in item.facts and "map_order" not in item.facts
    assert item.facts["confirmed_map_wins"] == [1, 2]
    with app.db.transaction() as c:
        c.execute("UPDATE cs_reports SET payload=json_set(payload,'$.team_ids',json('[12,13]')) WHERE id=2")
    (item,) = group_topics(app.cs, SCOPE)
    assert "confirmed_map_wins" not in item.facts


def test_public_references_are_strict_local_ordinals():
    for value in (True, -1, 0, 999, "1", {"id": 1}, ["1"]):
        d = ContextDecision().interpret(
            json.loads(choice(ids=[value])), "q", origin="selection", topics=(object(),)
        )
        assert d.topic_ids == () and d.topic_use == "none"
    item = ContextDecision().interpret(
        json.loads(choice(ids=[])), "q", origin="selection", topics=(object(),)
    )
    assert item.topic_ids == (1,)
    assert (
        not ContextDecision()
        .interpret(json.loads(choice(ids=[])), "q", origin="selection", topics=(object(), object()))
        .topic_ids
    )


async def ask(app, text, **options):
    return await app.chat.reply(SCOPE, 201, "同名", text, message_id=891, defer_commit=True, **options)


async def test_report_reaches_writer_and_review_and_topic_discard_is_clean(app):
    seed_match(app.cs, time.time(), 3)
    app.settings.refine_enabled = True
    app.llm.queue = [
        choice(task="social", tone="banter"),
        "追回一图，还是1:2。",
        '{"answer":"第三图打完了，大比分0:2。","changes":["fact"]}',
    ]
    draft = await ask(app, "你这下急了？")
    assert draft.answer == "追回一图，还是1:2。"
    assert draft.assistant["evidence_meta"]["freshness"] == "volatile"
    assert draft.metrics["edit_reasons"] == ("preserved_score",)
    assert "FURIA" not in str(draft.metrics)
    packets = [str(m) for m, _ in app.llm.calls]
    assert "map_order" in packets[0] and "confirmed_map_wins" not in packets[0]
    assert all("confirmed_map_wins" in p and "Inferno" in p for p in packets[1:])
    assert not any(
        "Test Major" in m["content"] for packet, _ in app.llm.calls for m in packet if m["role"] == "system"
    )
    app.llm.queue = [choice("creative", "none", ()), "小鹿。", '{"keep":true}']
    assert (await ask(app, "聊别的，给小狗取名")).answer == "小鹿。"
    assert "FURIA" not in str(app.llm.calls[-2:])
    app.chat.search.search.assert_not_awaited()


async def test_domain_does_not_inherit_active_opponents_or_overwrite_earlier_statement(app):
    seed_match(app.cs, time.time(), 2)
    ctx, _ = inputs("old", time.time())

    def earlier(messages, kw):
        packet = json.loads(messages[-1]["content"])
        assert not kw.get("tools")
        item = next(r for r in packet["own"] if "去年" in r["utterance"])
        assert item["id"] == packet["newest_own"][0] and item["at"] and item["source"] == "statement"
        d = json.loads(choice("recall", "domain"))
        d["context_ids"] = [item["id"]]
        return json.dumps(d)

    app.llm.queue = [earlier, "你说的是去年那场。"]
    await ask(app, "你知道我说的那场吗", group_context=ctx)
    writer = str(app.llm.calls[-1])
    assert "CS2" in writer and "去年黑豹" in writer
    assert "Natus Vincere" not in writer and "最没有悬念" not in writer


async def test_personal_recollection_drops_schedule_prefetched_before_context_selection(app):
    seed_match(app.cs, time.time(), 2)
    ctx, _ = inputs("old", time.time())

    def choose(messages, kw):
        data = json.loads(messages[-1]["content"])
        return json.dumps(
            dict(context_ids=data["newest_own"][:1], task="recall", personal="memory", evidence="given")
        )

    app.llm.queue = [choose, "你说去年黑豹和小蜜蜂那场。"]
    draft = await ask(app, "你知道我说的那场比赛吗", group_context=ctx)
    assert "去年" in str(app.llm.calls[-1]) and "Test Major" not in str(app.llm.calls[-1])
    assert "cs_context_at" not in draft.user and "public_candidates" in draft.metrics
    assert not draft.metrics["public_bound"]


async def test_known_pair_in_chosen_antecedent_overrides_incompatible_public_match(app):
    seed_match(app.cs, time.time(), 2)
    ctx, _ = inputs("old", time.time())

    def choose(messages, kw):
        packet = json.loads(messages[-1]["content"])
        selection = json.loads(choice())
        selection["context_ids"] = [packet["newest_own"][0]]
        return json.dumps(selection)

    app.llm.queue = [choose, "去年的 FURIA 对 Vitality。"]
    draft = await ask(app, "你知道我在说哪场吗", group_context=ctx)
    assert "去年" in str(app.llm.calls[-1]) and "Natus Vincere" not in str(app.llm.calls[-1])
    assert draft.metrics["topic_use"] == "domain" and "different_participants" in draft.metrics["changes"]


async def test_two_simultaneous_matches_without_antecedent_cannot_be_assigned_by_score_progress(app):
    stamp = time.time()
    seed_match(app.cs, stamp, 2)
    seed_match(app.cs, stamp, 0, mid=708, names=("Green", "Gold"), veto=False)
    app.llm.queue = [choice("verify", mode="verify"), "你在问哪组？"]
    result = await ask(app, "这两队怎么样？")
    assert result.metrics["topic_use"] == "ambiguous" and not result.metrics["public_bound"]
    assert "no_unique_subject" in result.metrics["changes"]
    app.llm.queue = [choice(), "是 Green 和 Gold。"]
    result = await ask(app, "Green 那场呢")
    assert result.metrics["public_bound"] == 1 and "FURIA" not in str(app.llm.calls[-1])
    app.chat.search.search.assert_not_awaited()


async def test_competing_groups_are_never_merged_and_ambiguous_subjects_only_clarify(app):
    stamp = time.time()
    seed_match(app.cs, stamp, 1)
    seed_match(app.cs, stamp, 0, mid=708, names=("Green", "Gold"), veto=False)
    app.llm.queue = [choice("verify", "ambiguous", (1, 2), mode="verify"), "你问蓝队那场还是金队那场？"]
    draft = await ask(app, "那场呢？")
    assert draft.metrics["task"] == "clarify" and draft.metrics["public_bound"] == 0
    assert "confirmed_map_wins" not in str(app.llm.calls[-1])
    app.chat.search.search.assert_not_awaited()


async def test_indirect_lookup_uses_verified_opponents_and_only_public_terms(app):
    seed_match(app.cs, time.time(), 3)
    ctx, _ = inputs("past", time.time())
    app.chat.search.search = AsyncMock(
        return_value=SearchBundle(
            "match",
            (SearchResult("Archive", "https://example.org/game", "NAVI 与 FURIA 在 Cache 各胜一次。"),),
        )
    )
    app.llm.queue = [
        choice("verify", "none", (), mode="verify"),
        '{"domain":"CS2","events":[1]}',
        call("Cache previous matches"),
        '{"claims":[{"id":1,"fact":"各胜一次。","passages":["s1p1"]}]}',
        "各胜一次。",
    ]
    draft = await ask(app, "这两队在这张图上的往绩呢", group_context=ctx)
    assert draft.answer == "各胜一次。"
    query = app.chat.search.search.await_args.args[1]
    assert all(k in query for k in ("CS2", "Natus Vincere", "FURIA", "Cache"))
    assert all(k not in query for k in ("同名", "这两队", "应该图四", "成员"))
    assert "resolved_public_subject" in draft.metrics["changes"]


@pytest.mark.parametrize("drop", [False, True])
async def test_race_between_writing_and_actual_qq_send_is_safely_resolved(app, drop):
    seed_match(app.cs, time.time(), 2)

    def change(messages, options):
        assert "Inferno" in str(messages)
        with app.db.transaction() as c:
            add_map(app.db, c, time.time(), 3)
        return "旧草稿，两图0比2，我猜第三图还会输。"

    def update(messages, options):
        packet = json.loads(messages[-1]["content"])
        assert packet["before"][0]["confirmed_map_wins"] == [0, 2]
        assert packet["latest"][0]["confirmed_map_wins"] == [1, 2]
        assert "旧草稿" not in str(packet) and "draft" not in packet
        assert not options.get("tools")
        return "bad-json" if drop else '{"answer":"第三图已经追回，1比2。我猜第四图13比9。"}'

    app.llm.queue = [choice("forecast", deliverable="score"), change, update]
    send = AsyncMock(return_value={"message_id": 401})
    result = await app.handle(
        Request(800, 201, "group", 101, "猜一下接下来的比分", message_id=400), send=send
    )
    assert result.state == "sent" and "旧草稿" not in result.text
    assert "13-8" in result.text if drop else "我猜第四图13比9" in result.text
    send.assert_awaited_once()
    with app.db.transaction() as c:
        log = json.loads(c.execute("SELECT metrics FROM chat_deliveries").fetchone()[0])
        saved = json.loads(c.execute("SELECT messages FROM conversations").fetchone()[0])
    assert log["refreshed"] and log["local_maps"] == 3 and "progress" in log["edit_reasons"]
    assert saved[-1]["content"] == result.text


async def test_revoke_before_send_cannot_publish_an_old_scorecard(app):
    seed_match(app.cs, time.time(), 1)

    def revoke(*args):
        app.cs.unsubscribe(101, "event", 55)
        return "不得送达的旧比分"

    app.llm.queue = [choice(), revoke]
    send = AsyncMock(return_value={"message_id": 440})
    result = await app.handle(Request(800, 201, "group", 101, "聊一下", message_id=411), send=send)
    assert "旧比分" not in result.text
    with app.db.transaction() as c:
        assert not c.execute("SELECT 1 FROM conversations").fetchone()


def test_edit_metadata_allowlist_and_exact_score_protection(app):
    seed_match(app.cs, time.time(), 3)
    topics = group_topics(app.cs, SCOPE)
    assert loses_score(topics, "2比1", "0:2") and not loses_score(topics, "1:2", "2-1")
    assert read_edit('{"keep":true}', "正常稿", set()) == ("正常稿", (), False)
    edited, why, polish = read_edit(
        '{"answer":"正文","changes":["fact","隐私内容"],"polish":true}', "原稿", set()
    )
    assert (edited, why, polish) == ("正文", ("fact",), True)
    assert read_edit('{"answer":"坏稿","tool_calls":[]}', "原稿", set())[0] is None
    original = "个人预测 1.甲 2.乙 3.丙"
    leaked = json.dumps({"answer": "复核通过，可以直接发送。" + original})
    assert read_edit(leaked, original, set(), strict=True) == (original, (), False)
    assert read_edit('{"keep":1}', original, set())[0] is None
    assert read_edit("通过", original, set(), strict=True)[0] is None


async def test_no_search_evidence_still_allows_clearly_marked_forecast(app):
    seed_match(app.cs, time.time(), 3)
    app.chat.search.search = AsyncMock(side_effect=SearchUnavailable("timeout"))
    app.settings.refine_enabled = True
    app.llm.queue = [
        choice("forecast", "domain", mode="verify", deliverable="ranking"),
        call("CS2 赛季"),
        call("CS2 players", ident="another"),
        '{"answer":"个人猜测 1.甲 2.乙 3.丙"}',
        '{"answer":"没有官方记录，我不能预测。"}',
    ]
    answer = await ask(app, "给我预测前三")
    assert "丙" in answer.answer and "个人猜测" in answer.answer
    assert answer.metrics["edit_reasons"] == ("preserved_format",)


def test_new_score_is_required_when_progress_changes(app):
    seed_match(app.cs, time.time(), 2)
    previous = group_topics(app.cs, SCOPE)
    assert previous[0].evidence()["last_confirmed_map"] == 2
    assert "1-2" not in str(previous[0].evidence())
    with app.db.transaction() as conn:
        add_map(app.db, conn, time.time(), 3)
    current = group_topics(app.cs, SCOPE)
    assert reflects_update(previous, current, "图三13比8，还没结束。")
    assert reflects_update(previous, current, "目前2:1，图四猜13:9。")
    assert not reflects_update(previous, current, "还是0:2。")
    assert not reflects_update(previous, current, "比赛应该还没开始。")


def test_conditional_standings_respect_best_of_and_never_mix_with_confirmed_results(app):
    seed_match(app.cs, time.time(), 2)
    topics = group_topics(app.cs, SCOPE)
    (topic,) = topics
    assert "hypothetical_only" not in topic.evidence()
    assert topic.evidence(forecast=True)["hypothetical_only"] == {
        "first_to": 3,
        "possible_before_map": {"3": [[0, 2]], "4": [[1, 2]], "5": [[2, 2]]},
    }
    assert premature_finish(topics, "第四张怎么猜", "Cache 我押 11-13，总分 3-0。")
    assert premature_finish(topics, "猜图五", "NAVI 13-11，我猜全场 3 比 1。")
    assert not premature_finish(topics, "预测图四", "假如能到 Cache 我猜 13-11，总比分 2-2。")
    assert not premature_finish(topics, "预测图四", "NAVI 11-13 FURIA，全场 1:3。")
    assert not premature_finish(topics, "预测图四", "前三张就 3-0 的话那就没图四了。")
    short = replace(topic, facts={**topic.facts, "best_of": 3, "confirmed_map_wins": [1, 0]})
    assert short.forecast_bounds()["possible_before_map"] == {"2": [[1, 0]], "3": [[1, 1]]}
    assert premature_finish((short,), "预测图三", "猜 13-9 结束，全场 2-0。")
    assert not replace(short, facts={**short.facts, "final_score": [2, 0]}).forecast_bounds()
    assert not replace(short, facts={**short.facts, "confirmed_map_wins": [2, 0]}).forecast_bounds()


@pytest.mark.parametrize("failure", [False, True])
async def test_impossible_final_is_rechecked_by_model_or_replaced_by_confirmed_progress(app, failure):
    seed_match(app.cs, time.time(), 2)

    def correct(messages, options):
        data = json.loads(messages[-1]["content"])
        assert not options.get("tools")
        assert data["match"]["hypothetical_only"]["possible_before_map"]["4"] == [[1, 2]]
        return (
            '{"answer":"预测 Cache 11-13，FURIA 3-0 结束。"}'
            if failure
            else '{"answer":"如果能打到 Cache，我猜 FURIA 13-11 拿下。"}'
        )

    app.llm.queue = [
        choice("forecast", deliverable="score"),
        "我猜 Cache 11-13，FURIA 3-0 结束。",
        correct,
    ]
    draft = await ask(app, "帮我预测第四张")
    assert "3-0" not in draft.answer
    if failure:
        assert "Ancient" in draft.answer and "confirmed_only" in draft.metrics["edit_reasons"]
    else:
        assert "13-11" in draft.answer and "score_consistency" in draft.metrics["edit_reasons"]
    app.chat.search.search.assert_not_awaited()


async def test_conflicting_pregame_claim_cannot_reverse_confirmed_progress(app):
    seed_match(app.cs, time.time(), 1)
    app.settings.refine_enabled = True
    app.chat.search.search = AsyncMock(
        return_value=SearchBundle(
            "check",
            (
                SearchResult("旧的预告", "https://example.org/a", "比赛还没开打。"),
                SearchResult("规则", "https://example.org/b", "决赛是五局三胜。"),
            ),
        )
    )

    def check(messages, opts):
        assert "confirmed_map_wins" in str(messages)
        data = json.loads(messages[-2]["content"].split("\n", 1)[1])
        ids = {entry["title"]: next(iter(entry["passages"])) for entry in data["网页摘录"]}
        return json.dumps(
            {
                "claims": [
                    dict(id=1, phase="scheduled", fact="错误断言还没开打", passages=[ids["旧的预告"]]),
                    dict(id=2, fact="决赛为五局三胜。", passages=[ids["规则"]]),
                ]
            }
        )

    def review(messages, opts):
        packet = json.loads(messages[-1]["content"])
        assert "错误断言" not in str(packet) and "旧的预告" not in str(packet)
        assert packet["local_records"][0]["maps"][0]["score"] == [5, 13]
        return '{"answer":"图一已经结束，决赛是五局三胜。","changes":["conflict"]}'

    app.llm.queue = [choice("verify", mode="verify"), call("决赛 赛制 进度"), check, "图一结束。", review]
    draft = await ask(app, "开打了没，什么赛制？")
    assert draft.metrics["evidence_conflict"] and draft.metrics["supported"] == 1
    assert "五局三胜" in draft.answer


async def test_creative_completion_gets_a_bounded_repair_instead_of_echoing_slots(app):
    seed_match(app.cs, time.time(), 1)
    ctx, kw = inputs("creative", time.time())
    app.llm.queue = [
        choice("creative", "none", (), deliverable="full_text"),
        "谢谢{主办方}，我的{作品名}获奖了。",
        '{"answer":"谢谢各位，我的《猫咪力学》终于得奖啦。"}',
    ]
    draft = await ask(app, "填成完整正文", group_context=ctx, **kw)
    assert (
        "猫咪力学" in draft.answer
        and "{" not in draft.answer
        and "completion" in draft.metrics["edit_reasons"]
    )
    assert "FURIA" not in str(app.llm.calls[1:])
    app.chat.search.search.assert_not_awaited()


async def test_styling_cannot_change_the_score_or_persist_a_reason_from_the_chat(app):
    seed_match(app.cs, time.time(), 1)
    app.settings.refine_enabled = True
    app.llm.queue = [
        choice("social", tone="banter"),
        "图一是5:13。",
        '{"answer":"图一是5:13。","changes":["某成员说了什么"],"polish":true}',
        '{"answer":"图一可打了个13:0呢。"}',
    ]
    draft = await ask(app, "打得不错吧")
    assert draft.answer == "图一是5:13。" and "某成员" not in str(draft.metrics)
    assert "tools" not in app.llm.calls[-1][1]


async def test_direct_tool_call_preserves_goal_without_a_public_topic(app):
    app.chat.search.search = AsyncMock(side_effect=SearchUnavailable("timeout"))
    first = call("球员 近期表现")
    first["tool_calls"][0]["function"]["arguments"] = json.dumps(
        {"query": "球员 近期表现", "purpose": "ranking"}
    )
    app.llm.queue = [first, call("赛季 球员", ident="other"), '{"answer":"个人预测，1.甲 2.乙 3.丙。"}']
    draft = await ask(app, "帮忙排个前三预测")
    assert draft.metrics["deliverable"] == "ranking" and "个人预测" in draft.answer
    assert all("ranking" not in str(r.args) for r in app.chat.search.search.await_args_list)


async def test_unfulfilled_lookup_plan_keeps_the_selected_public_object_for_the_writer(app):
    ctx, _ = inputs("museum", time.time())
    app.chat.search.search = AsyncMock(
        return_value=SearchBundle(
            "museum", (SearchResult("参观", "https://example.org/open", "银海馆每周六开放。"),)
        )
    )

    def choose(messages, options):
        data = json.loads(messages[-1]["content"])
        i = next(m["id"] for m in data["own"] if "银海馆" in m.get("previous_reply", ""))
        return json.dumps(
            dict(task="verify", evidence="verify", context_ids=[i], output_ids=[i], personal="none")
        )

    def recover(messages, options):
        assert options["tools"] and "先用工具查证" in messages[0]["content"]
        assert "银海馆" in str(messages) and "红叶馆" not in str(messages)
        return call("银海馆 周六 开放时间")

    app.llm.queue = [
        choose,
        '{"aim":"我查一下。"}',
        recover,
        '{"claims":[{"id":1,"fact":"银海馆每周六开放","passages":["s1p1"]}]}',
        "第二个是银海馆，周六开放。",
    ]
    result = await ask(app, "第二个周六开门吗？", group_context=ctx)
    assert result.answer == "第二个是银海馆，周六开放。"
    assert result.metrics["supported"] == 1 and result.metrics["tool_stage"] == ["writer"]
    assert app.chat.search.search.await_args.args[1] == "银海馆 周六 开放时间"


async def test_namesake_recheck_is_bounded_and_can_only_use_issued_passages(app):
    seed_match(app.cs, time.time(), 1)
    app.chat.search.search = AsyncMock(
        return_value=SearchBundle(
            "domain",
            (
                SearchResult("CS2", "https://example.org/a", "CS2 飞星队在春季赛打进四强。"),
                SearchResult("篮球", "https://example.org/b", "飞星篮球队拿下冠军。"),
            ),
        )
    )

    def recheck(messages, options):
        assert not options.get("tools") and options["thinking"] == "disabled"
        assert "独立核对" in messages[0]["content"] and "第一次的猜测" not in str(messages)
        data = json.loads(messages[-2]["content"].split("\n", 1)[1])
        entry = next(r for r in data["网页摘录"] if r["title"] == "CS2")
        label = next(iter(entry["passages"]))
        return json.dumps(dict(claims=[dict(id=1, fact="春季赛四强", passages=[label])]))

    def write(messages, options):
        assert "春季赛四强" in str(messages) and "拿下冠军" not in str(messages)
        return "单看春季赛，进四强挺不错。"

    app.llm.queue = [
        choice("opinion", "domain", mode="verify"),
        call("飞星队 春季赛"),
        '{"conflict":true,"claims":[{"id":1,"fact":"","missing":"第一次的猜测"}]}',
        recheck,
        write,
    ]
    draft = await ask(app, "飞星队的表现你觉得怎么样？")
    assert draft.metrics["supported"] == 1 and draft.metrics["evidence_conflict"]
    assert "四强" in draft.answer and not app.llm.queue
    app.chat.search.search.assert_awaited_once()


async def test_webpage_mislabeled_as_a_tool_must_be_reverified_against_real_paragraphs(app):
    app.chat.search.search = AsyncMock(
        return_value=SearchBundle(
            "archive",
            (SearchResult("档案", "https://example.org/archive", "飞星馆主馆本周闭馆。"),),
        )
    )

    def first(messages, options):
        assert "只有带编号的网页正文" in messages[0]["content"]
        assert "hltv" not in messages[0]["content"].lower()
        return '{"claims":[{"id":1,"fact":"错误的开放声明","hltv":true,"passages":[]}]}'

    def retry(messages, options):
        assert "重新独立核对原文" in messages[0]["content"]
        assert options["thinking"] == "disabled" and not options.get("tools")
        assert "错误的开放声明" not in str(messages) and "主馆本周闭馆" in str(messages)
        return '{"claims":[{"id":1,"fact":"飞星馆主馆本周闭馆。","passages":["s1p1"]}]}'

    app.llm.queue = [call("飞星馆 本周 开放时间"), first, retry, "主馆本周闭馆。"]
    draft = await ask(app, "飞星馆这周还开吗")
    assert draft.answer == "主馆本周闭馆。"
    assert "source_type_retry" in draft.metrics["changes"]
    (proof,) = draft.metrics["claims"]
    assert proof["sources"] == (1,) and proof["supported"] and not proof["hltv"]
    app.chat.search.search.assert_awaited_once()
