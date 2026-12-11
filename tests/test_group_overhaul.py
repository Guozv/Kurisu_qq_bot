import json
import time
from datetime import date

import pytest

from packages.core.chat import ChatService, ConversationScope
from packages.core.competition import duel_intent, team_aliases
from packages.core.config import Settings
from packages.core.cs_results import CsResults
from packages.core.cs_prediction import pick_text, web_fact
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
            return "我押黑豹，他们最近三场全胜。你想听分析还是比分？"

    config = Settings(_env_file=None, data_dir=tmp_path, bot_qq=8, allowed_groups="10")
    model, search = Model(), Search()
    chat = ChatService(config, Database(config.database_path), model, search=search)
    prefix = "别联网，" if forbidden else ""
    answer = await chat.reply(ConversationScope(8, "group", 10), 3, "群友甲", prefix + "绿龙打黑豹谁能赢")
    assert len(model.requests) == 1 and model.requests[0][-1]["role"] == "user"
    assert answer == "我押黑豹。"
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
    assert answer.startswith("我押绿龙。") and "绿龙 2 比 1 赢了黑豹" in answer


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
    assert pick_text("我押绿龙。", pair) == "我押绿龙。"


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

@pytest.mark.parametrize("reverse", [False, True])
def test_selection_is_a_stance_not_registry_order(reverse):
    pair = duel_intent("绿龙打黑豹谁能赢")[1]
    if reverse:
        pair = tuple(reversed(pair))
    def check(text, expected, fact=None):
        assert pick_text(text, pair, fact) == expected

    check("Spirit吧。刚赢过黑豹，我就先押状态延续。", "Spirit吧。")
    check("FURIA 吧。黑豹那种疯劲儿，打绿龙这种还嫩点的队，乱拳够用了。", "FURIA 吧。")
    check("我押……FURIA。你要问原因，那就当我乐意看黑豹。", "我押……FURIA。你要问原因，那就当我乐意看黑豹。")
    check("虽然黑豹很猛，但我还是押绿龙。", "虽然黑豹很猛，但我还是押绿龙。")
    check("Spirit吧。要是换张图，我会押黑豹。最近连胜。", "Spirit吧。")
    check("这两个名字摆一起，我直觉押FURIA。黑豹那股打法看着更凶。", "我直觉押FURIA。")
    check("绿龙对黑豹，这场资料我确实没看。", "")
    check("这两个名字摆一起，我直觉押FURIA。", "这两个名字摆一起，我直觉押FURIA。")
    check("黑豹和绿龙我还是押绿龙。他们最近三场全胜。", "我还是押绿龙。")
    check("Spirit 吧。队名摆在那儿，直觉就押绿龙，输了认。", "Spirit 吧。队名摆在那儿，直觉就押绿龙，输了认。")
    check("我看好绿龙，纯粹合我眼缘。", "我看好绿龙，纯粹合我眼缘。")
    check("我押绿龙。黑豹最近三场全败，比分会是2:0。", "我押绿龙。")
    check("我站黑豹。绿龙目前的排名太低了。", "我站黑豹。")
    check("我押……FURIA。\n\n（注：比赛结果我不清楚。）", "我押……FURIA。")
    score = web_fact([SearchResult("fixture","https://www.hltv.org/matches/42/test",
                                   "2026-12-09 Final: Team Spirit 2-1 FURIA")], pair, date(2026,12,11))
    assert score
    good = "Spirit吧，刚赢过黑豹，我就先押状态延续。"
    check(good, good, score)
    dated = "我看好绿龙。昨天刚 2 比 1 赢了黑豹。"
    assert pick_text(dated, pair, score, date(2026, 12, 10)) == dated
    assert pick_text(dated, pair, score, date(2026, 12, 11)) == "我看好绿龙。" + score.sentence
    check("绿龙吧。刚赢过黑豹，手热着。", "绿龙吧。" + score.sentence, score)
    check("我押黑豹。绿龙刚赢过黑豹，可我偏押冷门。", "我押黑豹。绿龙刚赢过黑豹，可我偏押冷门。", score)
    check("我押绿龙。刚 3 比 0 赢了黑豹。", "我押绿龙。" + score.sentence, score)
    check("我押黑豹。刚赢过绿龙。", "我押黑豹。" + score.sentence, score)
    check("我押绿龙。刚赢过黑豹，最近十场全胜。", "我押绿龙。" + score.sentence, score)


def test_casual_ownership_and_nickname():
    from packages.core.personas import casual_reply
    assert casual_reply("不忙，实验间隙。有事说。","忙吗") == "不忙，怎么了？"
    assert casual_reply("蒂娜。说。","克里斯蒂娜……") == "划掉，是牧濑红莉栖。"
    assert casual_reply("别乱加蒂娜。","克里斯蒂娜……") == "别乱加蒂娜。"
    assert casual_reply("我可没预测，我押的是蓝队。","这你也能预测对") == "我猜的，不过猜中确实挺痛快。"
    assert casual_reply("猜的。\n\n不过赢了挺高兴。","这你也能预测对") == "猜的。不过赢了挺高兴。"
    assert casual_reply("我懂。[[qq:白眼]]\n\n碰巧。","你懂老论坛吗") == "我懂。[[qq:白眼]]碰巧。"
    assert "蒂娜" not in casual_reply("跟蒂娜一个路数。行，是做预测的。","肥鱼不是区，肥鱼是专业预测")
    assert "Dr Pepper" not in casual_reply("好吧。你今天喝 Dr Pepper 了没？","今天好累")
    assert "Dr Pepper" in casual_reply("我喜欢 Dr Pepper。","你喜欢什么饮料？")


def test_quiet_company_excludes_props_questions_and_unsolicited_advice():
    from packages.core.personas import company_reply, quiet_company
    for q in ("别讲道理，陪我一会儿", "先别问，跟我坐一会儿", "我想静静，你在就好", "我就想有人陪着"):
        assert quiet_company(q)
    assert not quiet_company("你陪我解释一下浅拷贝的代码")
    for t in ("你今天喝过 Dr Pepper 了吗，还是压在实验台下了。",
              "我刚做完实验，我陪你。", "先深呼吸，接下来你应该写下来。", "想聊还是想休息？"):
        assert company_reply(t) == "好，那就一起待一会儿。"
    assert company_reply("嗯，今天就不说这件事了。") == "嗯，今天就不说这件事了。"

@pytest.mark.parametrize("label,expected", [("Spirit", "我押绿龙。"), ("没说清", "刚才那句没说清选哪边。")])
async def test_ambiguous_draft_is_clarified_without_guessing_or_second_search(tmp_path, label, expected):
    class Model:
        def __init__(self):
            self.calls = []
        async def complete(self, messages, **kw):
            self.calls.append(kw)
            return "这两队我一时拿不准。" if len(self.calls) == 1 else label

    class Search:
        configured = False

    config = Settings(_env_file=None, data_dir=tmp_path, bot_qq=8, allowed_groups="10")
    model = Model()
    chat = ChatService(config, Database(config.database_path), model, search=Search())
    answer = await chat.reply(ConversationScope(8, "group", 10), 3, "甲", "绿龙打黑豹谁能赢")
    assert answer == expected
    assert len(model.calls) == 2 and model.calls[-1]["max_tokens"] == 28
