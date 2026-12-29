"""Confirm explicit owner controls through the real private router and fake QQ receipts."""

from unittest.mock import AsyncMock

from test_admin_management import env as env
from test_agent_engine import agent as agent, q


async def test_private_goal_before_old_patrol_and_management(agent):
    receipt = await agent.route(
        q("接下来一周帮我持续关注我的私人 DDL"), AsyncMock(return_value={"message_id": 5101})
    )
    assert "长期目标 #" in receipt.text, receipt.text
    assert "到期停止" in receipt.text
    (g,) = agent.goals.overview()["goals"]
    assert g["state"] == "awaiting"
    quoted = q("确认", mid=37)
    quoted.reply_message_id = 5101
    result = await agent.route(quoted, AsyncMock(return_value={"message_id": 5102}))
    assert "已排队" in result.text
    assert agent.goals.detail(g["id"])["state"] == "queued"
    for i, text in enumerate(["暂停目标 ", "恢复目标 ", "取消目标 "]):
        result = await agent.route(
            q(text + g["id"], mid=100 + i), AsyncMock(return_value={"message_id": 5200 + i})
        )
        assert g["id"] in result.text
    assert agent.goals.detail(g["id"])["state"] == "cancelled"
    assert not agent.store.claim()
    assert "还没有后台任务" in await agent.execute(q("任务列表", mid=150))
    agent.router.chat.gpt_llm.complete_message.assert_not_awaited()
