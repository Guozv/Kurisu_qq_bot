import json
import time
from datetime import date

import pytest

from packages.core.chat import ChatService, ConversationScope
from packages.core.competition import duel_intent, team_aliases
from packages.core.config import Settings
from packages.core.cs_results import CsResults
from packages.core.cs_prediction import web_fact
from packages.core.db import Database
from packages.core.group_context import _member_quote_fallback
from packages.core.group_summary_repair import LABEL, SOURCE, migrate
from packages.core.group_view import GroupView
from packages.core.websearch import SearchBundle, SearchResult


@pytest.mark.parametrize("text,kind", [
    ("绿龙打黑豹谁能赢", "prediction"), ("FURIA vs Team Spirit 看好谁", "prediction"),
    ("黑豹和绿龙几几开", "prediction"), ("Spirit 黑豹押谁", "prediction"),
    ("绿龙黑豹谁赢了", "result"), ("黑豹打绿龙最终比分", "result"),
    ("黑豹和绿龙的最新排名", "form"), ("黑豹 绿龙 近期战绩", "form"),
    ("足球 绿龙打黑豹谁能赢", ""), ("翻译：绿龙打黑豹谁能赢", ""),
    ("只回 JSON，绿龙打黑豹谁能赢", ""),
])
def test_duel_language(text, kind):
    actual, teams = duel_intent(text)
    assert actual == kind
    assert (len(teams) == 2) == bool(kind)
    assert team_aliases(text) == ()


@pytest.mark.parametrize("network,forbidden", [(True, False), (False, True)])
async def test_opinion_keeps_chat_generation_and_never_exports_group_context(tmp_path, network, forbidden):
    class Search:
        configured = True
        queries = []

        async def search(self, scope, query):
            self.queries.append(query)
            return SearchBundle(query, ())

    class Model:
        requests = []

        async def complete(self, messages, **kw):
            self.requests.append(messages)
            return "两边都挺悬，我还是押黑豹。"

    config = Settings(_env_file=None, data_dir=tmp_path, bot_qq=8, allowed_groups="10")
    model, search = Model(), Search()
    chat = ChatService(config, Database(config.database_path), model, search=search)
    prefix = "别联网，" if forbidden else ""
    answer = await chat.reply(ConversationScope(8, "group", 10), 3, "群友甲", prefix + "绿龙打黑豹谁能赢")
    assert len(model.requests) == 1 and model.requests[0][-1]["role"] == "user"
    assert answer == "两边都挺悬，我还是押黑豹。"
    assert search.queries == (["FURIA Spirit CS2 recent match results HLTV"] if network else [])


async def test_cached_series_skips_network_and_supplies_one_attributed_fact(tmp_path):
    from scripts.eval_cs_context import seed
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=8, allowed_groups="10", cs_enabled=True)
    db = Database(settings.database_path)
    cs = CsResults(settings, db)
    seed(cs, db, "series", time.time(), group=10)
    with db.transaction() as conn:
        row = conn.execute("select id,payload from cs_reports").fetchone()
        data = json.loads(row["payload"])
        data["team_names"] = ["Spirit", "FURIA"]
        conn.execute("update cs_reports set payload=? where id=?", (json.dumps(data), row["id"]))

    class NeverSearch:
        configured = True

        async def search(self, *args, **kwargs):
            pytest.fail("a verified local record already exists")

    class Model:
        async def complete(self, messages, **kwargs):
            assert any("近期完赛资料" in m["content"] for m in messages if m["role"] == "user")
            return "我押绿龙。"

    chat = ChatService(settings, db, Model(), cs=cs, search=NeverSearch())
    answer = await chat.reply(ConversationScope(8, "group", 10), 3, "甲", "绿龙打黑豹谁能赢")
    assert answer == "我押绿龙。"


def test_only_dated_completed_records_ground_prediction():
    pair = duel_intent("黑豹打绿龙谁能赢")[1]
    url = "https://www.hltv.org/matches/42/test"
    body = "2026-12-09 Final: Team Spirit 2-1 FURIA"
    row = SearchResult("fixture", url, body)
    fact = web_fact([row], pair, date(2026, 12, 11))
    assert fact.sentence == "12月9日，绿龙 2 比 1 赢了黑豹。"
    for bad in ("2024-12-09 Final: Team Spirit 2-1 FURIA", body + " map 2", body + " prediction",
                "Team Spirit 2-1 FURIA", "2026-12-09 Final: NAVI 2-1 G2"):
        assert web_fact([SearchResult("fixture", url, bad)], pair, date(2026, 12, 11)) is None


def test_explicit_json_strips_only_a_valid_undesired_fence():
    from packages.core.refine import requested_json
    fenced = '```json\n{"sample":true}\n```'
    assert requested_json(fenced, "只回 JSON") == '{"sample":true}'
    assert requested_json(fenced, "只回 JSON 代码块") == fenced


def test_rendered_budget_escaped_fields_and_direct_reply_priority():
    rows = [{"role":"user", "speaker_id":i+1, "speaker_name":'甲\n乙"', "text":'群话题"' + "\u2028\u202e"*65,
             "message_id":str(i)} for i in range(20)]
    rows.append({"role":"assistant", "speaker_id":90, "text":"仅引用时看见的旧回答", "message_id":"old"})
    view = GroupView(90, 1)
    plain = view.recent([], rows, "群话题")
    assert 1 < len(plain.splitlines()) <= 7 and len(plain) <= 800
    assert "\u2028" not in plain and "\u202e" not in plain and '\\"' in plain
    assert "旧回答" not in plain and "旧回答" in view.recent([], rows, "这一句", "old")


def test_cleanup_and_fallback_are_idempotent_and_quarantine_ambiguous_member(tmp_path):
    db = Database(tmp_path / "db")
    def shell(old):
        return json.dumps({"source":SOURCE,"previous_summary":old,"member_quotes":["测试原话"]}, ensure_ascii=False)
    ordinary = "健康摘要"
    ambiguous = "旧资料提到" + SOURCE
    doc = {"version":1, "members":[{"speaker_id":i, "speaker_name":"甲", "summary":v}
                                  for i,v in enumerate([shell(shell("")), ordinary, ambiguous], 1)],
           "unattributed":""}
    with db.transaction() as con:
        con.execute("insert into conversations values(?,?,?,0)", ("9:group:2",json.dumps(doc,ensure_ascii=False),"[]"))
    c = db.connect()
    try:
        assert migrate(c)["changed_members"] == migrate(c,True)["changed_members"] == 1
        assert not migrate(c,True).get("changed_groups")
        cleaned = c.execute("select summary from conversations").fetchone()[0]
    finally:
        c.close()
    assert [m["summary"] for m in json.loads(cleaned)["members"]] == [LABEL + "\n「测试原话」",ordinary,ambiguous]
    assert GroupView(90,3).summary(cleaned,"你记得我吗") == ""
    assert ordinary in GroupView(90,2).summary(cleaned,"你记得我吗")
    message = {"role":"user","content":json.dumps({"speaker_id":1,"speaker_name":"甲","message":"新原话"})}
    result = shell(shell(""))
    for _ in range(7):
        result = _member_quote_fallback(result,[message])
        assert result == LABEL + "\n「新原话」"
    assert _member_quote_fallback(ordinary,[message]) == ordinary

@pytest.mark.parametrize("question", ["绿龙打黑豹谁能赢", "黑豹打绿龙谁能赢"])
@pytest.mark.parametrize("reply", ["Spirit吧。", "虽然黑豹很猛，但我还是押绿龙。", "这两队我一时拿不准。"])
async def test_prediction_preserves_model_choice_without_second_vote(tmp_path, question, reply):
    from unittest.mock import AsyncMock

    config = Settings(_env_file=None, data_dir=tmp_path, bot_qq=8, allowed_groups="10", websearch_enabled=False)
    model = AsyncMock()
    model.complete.return_value = reply
    chat = ChatService(config, Database(config.database_path), model)
    assert await chat.reply(ConversationScope(8, "group", 10), 3, "甲", question) == reply
    model.complete.assert_awaited_once()
    assert "本轮仅有队名" in str(model.complete.call_args)
