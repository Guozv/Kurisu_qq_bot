from types import SimpleNamespace
from unittest.mock import Mock

from apps.qqbot.router import Request
from packages.core.agent_registry import Turn
from packages.core.chat import ConversationScope
from services.steam_notifier.queries import parse_query
from test_admin_management import env as env
from test_admin_workspace import run


async def test_typed_steam_preview_matches_qq_without_queueing(env, monkeypatch):
    env.db.set_state("features", "steam", True)
    read = Mock(return_value="recorded")
    monkeypatch.setattr("services.steam_notifier.operations.Board.respond", read)
    enqueue = Mock(side_effect=AssertionError("preview must never send"))
    monkeypatch.setattr(env.router.steam, "enqueue_query_result", enqueue)
    monkeypatch.setattr("apps.qqbot.plugins.steam.parse_query", Mock(side_effect=AssertionError("no command")))
    params = dict(kind="steam_deals", genre="角色扮演", budget=55, players="联机", language="zh")
    result = await run(env, "ui.query", params)
    assert result["state"] == "done" and result["data"]["text"] == "recorded"
    expected = parse_query(ConversationScope(800, "private", 900), 900, "优惠 类型RPG 预算55 联机 中文")
    read.assert_called_once_with(expected)
    env.db.set_state("features", "steam", False)
    assert (await run(env, "ui.query", params, "disabled-steam"))["state"] == "failed"
    read.assert_called_once()
    enqueue.assert_not_called()


async def test_plugin_discovery_respects_switch_and_offline(env, monkeypatch):
    app = SimpleNamespace(db=env.db, settings=env.s, router=env.router, valid=lambda _: True)
    req = Request(800, 900, "private", 900, "steam 优惠", message_id=1)
    env.db.set_state("features", "steam", True)
    turn = Turn(app, req, lambda: True)
    assert "steam_deals" in (await turn.discover({"categories": ["steam"]}))["tools"]
    req.text = "不要联网"
    offline = Turn(app, req, lambda: True)
    assert not (await offline.discover({"categories": ["steam"]}))["tools"]
    env.db.set_state("features", "steam", False)
    assert "steam_deals" not in Turn(app, req, lambda: True).catalog
    assert not (await turn.catalog["steam_deals"].handler(turn, {}))["ok"]


async def test_web_and_agent_previews_preserve_qq_selection(env, monkeypatch):
    from services.steam_notifier.board import Board

    env.db.set_state("features", "steam", True)
    current = []

    def fake(self, query):
        current.append(query)
        self.save(self.scope_key(query), 0, 2, {"ids": [999]})
        return "榜单\n发送 #steam 详情 编号"

    monkeypatch.setattr(Board, "respond", fake)
    params = dict(kind="steam_deals", budget=15)
    web = await run(env, "ui.query", params)
    assert web["data"]["text"] == "榜单"
    app = SimpleNamespace(db=env.db, settings=env.s, router=env.router)
    turn = Turn(app, Request(800, 900, "private", 900, "steam", message_id=2), lambda: True)
    reply = await turn.catalog["steam_deals"].handler(turn, {"budget": 15})
    assert reply == {"ok": True, "data": "榜单"}
    assert len(current) == 2 and current[0] == current[1]
    with env.db.transaction() as c:
        assert not c.execute("select 1 from steam_selections").fetchone()
