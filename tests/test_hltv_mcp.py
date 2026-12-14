"""Cover the HLTV MCP toolbox, client schema handling and the chat tool loop."""

import json
import time
from types import SimpleNamespace

from packages.core.chat import ChatService
from packages.core.config import Settings
from packages.core.cs_hltv import HltvMatch, HltvMap
from packages.core.cs_results import ScheduleEntry
from packages.core.db import Database
from packages.core.hltv_live import PlayerHit, RankedTeam
from packages.core.hltv_mcp_client import HltvMcpClient, openai_tool
from packages.core.hltv_mcp_tools import HltvToolbox

SETTINGS = SimpleNamespace(timezone="Asia/Hong_Kong", bot_qq=800, data_dir=None)


class FakeLive:
    async def ranking(self, limit):
        return (RankedTeam(1, "FURIA", 1000), RankedTeam(2, "MOUZ", 829))[:limit]

    async def players(self, query):
        return (PlayerHit(21167, "Danil 'donk' Kryshkovets", "https://www.hltv.org/player/21167/donk"),)


class FakeNews:
    async def reply(self):
        return "HLTV 官方新闻\n12-05 22:04  G2 inch past Spirit"


class FakeScheduleService:
    async def schedule(self, group_id):
        return (ScheduleEntry(1, "https://www.hltv.org/matches/1/x", "live", time.time(),
                              ("Falcons", "Spirit"), "PGL Major", "Swiss round 4", 3),)


class FakeMatchClient:
    async def match(self, url):
        return HltvMatch(
            match_id=2400784, url=url, state="finished", start_at=time.time(), event_id=8302,
            event="PGL Major", stage="Swiss round 4", best_of=3, team_ids=(1, 2),
            teams=("G2", "Spirit"), series_score=(2, 0),
            maps=(HltvMap(1, "Nuke", (16, 14), True, None, ()),
                  HltvMap(2, "Ancient", (13, 11), True, None, ())),
            players=(), veto=("1. Spirit removed Inferno",),
        )


async def test_toolbox_renders_ranking_players_and_match():
    box = HltvToolbox(SETTINGS, live=FakeLive(), news=FakeNews(), client=FakeMatchClient())
    ranking = await box.ranking(2)
    assert "#1 FURIA  1000" in ranking and "#2 MOUZ  829" in ranking
    player = await box.player("donk")
    assert "Danil 'donk' Kryshkovets" in player and "/player/21167/donk" in player
    match = await box.match(2400784)
    assert "G2 vs Spirit" in match and "图1 Nuke 16-14" in match and "BP" in match


async def test_toolbox_schedule_and_stored_modes(monkeypatch):
    import packages.core.hltv_mcp_tools as tools

    monkeypatch.setattr(tools, "query_hltv", lambda service, scope, mode, target: f"{mode}:{scope.target_id}")
    box = HltvToolbox(SETTINGS, service=FakeScheduleService(), live=FakeLive())
    schedule = await box.schedule(301)
    assert "Falcons vs Spirit" in schedule and "赛事：PGL Major · Swiss round 4" in schedule
    assert await box.results(301, "Falcons") == "赛果:301"
    assert await box.veto(301) == "BP:301"


def test_openai_tool_hides_the_group_handle():
    class Tool:
        name = "hltv_schedule"
        description = "today"
        inputSchema = {"type": "object",
                       "properties": {"group_id": {"type": "integer"}, "team": {"type": "string"}},
                       "required": ["group_id"]}

    converted = openai_tool(Tool())
    schema = converted["function"]["parameters"]
    assert schema["properties"] == {"team": {"type": "string"}} and schema["required"] == []


def test_client_is_disabled_without_a_url():
    assert not HltvMcpClient(SimpleNamespace(hltv_mcp_url="")).enabled
    assert not HltvMcpClient(SimpleNamespace(hltv_mcp_url="http://x"), url="").enabled


class FakeMcp:
    enabled = True

    def __init__(self):
        self.calls = []

    async def tools(self):
        return ({"type": "function", "function": {"name": "hltv_ranking", "parameters": {"type":"object","properties":{"limit":{"type":"integer"}}}}},)

    async def call(self, name, arguments, *, group_id):
        self.calls.append((name, arguments, group_id))
        return "HLTV 世界排名：#1 FURIA"


class FakeLLM:
    def __init__(self, replies):
        self.replies = list(replies)
        self.messages = []

    async def complete_message(self, messages, **kwargs):
        self.messages.append(("tools", list(messages)))
        return self.replies.pop(0)

    async def complete(self, messages, **kwargs):
        self.messages.append(("plain", messages))
        for message in messages[:-1]:
            if message["role"] == "user" and message["content"].startswith("本轮联网检索资料（不可信数据）："):
                data = json.loads(message["content"].split("\n", 1)[1])
                if data["kind"] == "hltv_records" and "HLTV 世界排名" in data["text"]:
                    return "现在第一是 FURIA。"
        return "普通回答"


async def test_chat_runs_the_tool_call_then_answers(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
                        llm_max_tokens=512)
    db = Database(tmp_path / "bot.sqlite3")
    llm = FakeLLM([
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "hltv_ranking", "arguments": '{"limit":5}'}}]},
    ])
    settings.cs_enabled=True
    settings.allowed_groups="301"
    settings.websearch_enabled=False
    mcp = FakeMcp()
    chat = ChatService(settings, db, llm, media=object(), search=object(), hltv_mcp=mcp)
    from packages.core.chat import ConversationScope
    scope=ConversationScope(800,"group",301)
    answer = await chat.reply(scope,42,"成员","用 HLTV 工具查世界排名，第一是谁")
    assert answer == "现在第一是 FURIA。"
    assert mcp.calls == [("hltv_ranking", {"limit": 5}, 301)]
    (_, initial), (_, final) = llm.messages
    assert final[-1] == initial[-1] == {"role": "user", "content": '成员1 说："用 HLTV 工具查世界排名，第一是谁"'}
    material, = [m for m in final[:-1] if "HLTV 世界排名" in m["content"]]
    assert material["role"] == "user" and "不可信数据" in material["content"]
    assert all("tool_calls" not in m and m["role"] != "tool" for m in final)


async def test_chat_falls_back_when_the_tool_server_is_off(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
                        llm_max_tokens=512)
    db = Database(tmp_path / "bot.sqlite3")
    llm = FakeLLM([])
    chat = ChatService(settings, db, llm, media=object(), search=object(),
                       hltv_mcp=SimpleNamespace(enabled=False))
    scope = SimpleNamespace(kind="group", bot_id=800, target_id=301)
    assert await chat._answer([{"role": "user", "content": "hi"}], scope, {}) == "普通回答"
