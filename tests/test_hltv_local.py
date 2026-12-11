import asyncio

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from packages.core.hltv_mcp_client import HltvMcpClient, LocalHltvClient
from packages.core.hltv_tool_registry import create_registry


class Fixture:
    async def ranking(self, limit):
        return str(limit)

    async def player(self, name):
        return name

    async def news(self):
        return "n" * 5000

    async def schedule(self, group_id):
        return f"group={group_id}"

    async def results(self, group_id, team):
        return f"group={group_id},team={team}"

    veto = results

    async def match(self, match_id):
        return str(match_id)


async def test_local_and_mcp_protocol_parity_and_trusted_scope():
    toolbox = Fixture()
    local = LocalHltvClient(toolbox)
    remote = HltvMcpClient(url="http://fixture.invalid")
    async with create_connected_server_and_client_session(create_registry(toolbox)) as session:
        async def connected(action):
            return await action(session)
        remote._with_session = connected
        tools = await remote.tools()
        assert len(tools) == 7 and tools == await local.tools()
        for name, args in (("ranking", {}), ("player", {"name": "A"}), ("news", {}),
                           ("schedule", {}), ("results", {"team": "A"}), ("veto", {}),
                           ("match", {"match_id": 42}), ("match", {"match_id": "42"}),
                           ("ranking", {"limit": False}), ("match", {"match_id": {}}), ("results", {"group_id": 24})):
            results = [await adapter.call("hltv_" + name, args, group_id=12) for adapter in (remote, local)]
            assert results[0] == results[1]
            if name == "schedule":
                assert results[0] == "group=12"
            if args.get("group_id") or args.get("match_id") == {}:
                assert results[0] == "工具执行失败。"
            if name == "news":
                assert len(results[0]) == 4000
    with pytest.raises(ValueError):
        await local.call("private", {}, group_id=12)


async def test_local_budget_cancels_work(monkeypatch):
    class Slow(Fixture):
        async def news(self):
            await asyncio.sleep(20)
    monkeypatch.setattr("packages.core.hltv_mcp_client.CALL_TIMEOUT", .02)
    with pytest.raises(TimeoutError):
        await LocalHltvClient(Slow()).call("hltv_news", {}, group_id=12)
