"""A tool reply can supply evidence but can never substitute for a write receipt."""

import json
from unittest.mock import AsyncMock

import pytest

from packages.agent import acceptance
from packages.core import agent_runtime, site_reader
from packages.core.agent_registry import Turn
from packages.core.gpt_recovery import GPTFailure
from packages.core.llm import LLMUnavailable
from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_agent_runtime import call, fake, live as live, names, reply
from test_hub_tool import hub as hub, DAY
from test_work_index import saved


async def test_model_fixes_missing_evidence_and_uses_only_real_calls(live):
    req = q("整理我的日程，核查个人待办和后台任务", 44)
    a = reply(call("plan_work", 1, title="我的日程", checks=["个人待办", "后台任务"]))
    b = reply(call("list_ddl", 2), call("list_agent_tasks", 3))
    wrong = reply(call("verify_work", 4, matches=[dict(step=1, ref="E1", quote="不存在的课程")]))
    ok = reply(
        call(
            "verify_work",
            5,
            matches=[
                dict(step=1, ref="E1", quote="当前列表为空"),
                dict(step=2, ref="E2", quote="当前列表为空"),
            ],
        )
    )
    gpt = fake(live, a, b, wrong, {"content": "已经全查完了"}, ok, {"content": "两份列表都为空。"})
    delivery = await live.route(req, AsyncMock(return_value={"message_id": 311}))
    assert delivery.text == "两份列表都为空。"
    assert "verify_work" not in names(gpt.await_args_list[0]) and "verify_work" in names(
        gpt.await_args_list[1]
    )
    assert "不匹配" in str(gpt.await_args_list[3].args[0])
    assert "还没有本轮依据" in str(gpt.await_args_list[4].args[0])
    (row,) = saved(live)
    assert row["verified"] == [1, 2] and "不存在的课程" not in str(row)


async def test_cannot_claim_unchecked_work_even_if_model_repeats_it(live):
    fake(
        live,
        reply(call("plan_work", 1, title="选课计划", checks=["学分", "时间"])),
        {"content": "全部都核对完毕。"},
        {"content": "已经全核对好了！"},
    )
    answer = await live.router.handle(q("选课计划，检查学分和时间", 23))
    assert "待核实 · 学分" in answer and "待核实 · 时间" in answer and "全部" not in answer


@pytest.mark.parametrize("kind", ["connect", "unknown", "timeout", "quota"])
async def test_only_retry_unsent_synthesis_and_never_repeat_verified_read(live, kind):
    client = live.router.chat.gpt_llm.complete_message
    client.side_effect = [
        reply(call("read_hub", 1, target="timetable", date=DAY)),
        GPTFailure(kind),
        {"content": "核对成功，东九。"},
    ]
    answer = await live.router.handle(q("今日课表", 75))
    assert "东九" in answer
    assert client.await_count == (3 if kind == "connect" else 2)
    if kind == "connect":
        assert client.await_args_list[1].args == client.await_args_list[2].args
        assert "核对成功" in answer
    else:
        assert "暂未完成" in answer
    assert not live.questions.pending
    site_reader.rpc.assert_awaited_once()


async def test_return_verified_non_hub_result_if_synthesis_fails(live):
    client = live.router.chat.gpt_llm.complete_message
    client.side_effect = [reply(call("list_agent_tasks", 1)), LLMUnavailable("synthetic")]
    answer = await live.router.handle(q("有什么后台任务"))
    assert "后台任务" in answer and "0 项" in answer and "暂未完成" in answer


async def test_trimmed_results_can_be_recovered_but_invented_proof_is_rejected(live):
    t = Turn(live, q("核对课程计划"), None)
    t.work = {"checks": ["课程计划"]}
    messages = []
    for i in range(6):
        value = {"ok": True, "data": {"items": ["材料" * 1550 + f"真实结尾{i}"]}}
        body = acceptance.observe(t, "list_agent_tasks", value)
        messages.append({"role": "tool", "tool_call_id": str(i), "content": body})
    agent_runtime._trim(messages, t)
    first = json.loads(messages[0]["content"])
    assert first["partial"] and first["pages"] == 2
    second = await t.page({"ref": first["ref"], "page": 2})
    assert "真实结尾0" in second["data"]
    for check in [dict(step=1, ref="E8", quote="真实结尾0"), dict(step=1, ref="E1", quote="虚构文本")]:
        assert not (await acceptance.verify(t, dict(matches=[check])))["ok"]
    assert not t.verified
    assert (await acceptance.verify(t, dict(matches=[dict(step=1, ref="E1", quote="真实结尾0")])))["ok"]
    assert not acceptance.missing(t)


@pytest.mark.parametrize("passes", [True, False])
async def test_complex_answer_checked_without_full_conversation_or_write_tools(live, passes):
    proposal = reply(call("plan_work", 1, title="核对今日安排", checks=["课程", "地点", "任务"]))
    evidence = reply(call("read_hub", 2, target="timetable", date=DAY), call("list_agent_tasks", 3))
    check = reply(
        call(
            "verify_work",
            4,
            matches=[
                dict(step=1, ref="E1", quote="数学分析"),
                dict(step=2, ref="E1", quote="东九"),
                dict(step=3, ref="E2", quote="当前列表为空"),
            ],
        )
    )
    result = {"content": '{"unsupported":[]}' if passes else '{"unsupported":[2]}'}
    final = "数学分析在东九，暂无任务。" if passes else "数学分析在西十二，暂无任务。"
    messages = [proposal, evidence, check, {"content": final}, result]
    if not passes:
        messages += [
            reply(call("verify_work", 5, matches=[dict(step=2, ref="E1", quote="东九")])),
            {"content": final},
            result,
        ]
    gpt = fake(live, *messages)
    answer = await live.router.handle(q("核对今日安排，课程、地点、任务。不要附带无关备注", 75))
    last = gpt.await_args
    assert not last.kwargs["web_search"] and last.kwargs["tools"] == []
    assert "无关备注" not in str(last.args) and "东九" in str(last.args)
    if passes:
        assert answer == "教务查询 · 个人课表\n" + final
    else:
        assert "西十二" not in answer and "待核实 · 地点" in answer
    assert site_reader.rpc.await_count == 1


async def test_cached_tools_do_not_create_duplicate_evidence(live):
    t = Turn(live, q("查项目和任务"), None)
    t.work = {"checks": ["项目", "任务"]}
    result = {"ok": True, "data": {"total": 0, "items": []}}
    for _ in range(2):
        assert json.loads(acceptance.observe(t, "list_agent_tasks", result))["evidence_ref"] == "E1"
    assert not (
        await acceptance.verify(
            t, dict(matches=[dict(step=i, ref="E1", quote="当前列表为空") for i in (1, 2)])
        )
    )["ok"]
    assert not t.verified


async def test_page_is_evidence_only_for_an_authorized_read(live):
    t = Turn(live, q("核对文件内容"), None)
    t.work = {"checks": ["文件"]}
    data = {"ok": True, "data": {"passages": [{"text": "前言" * 2400 + "末尾原文"}]}}
    first = json.loads(acceptance.observe(t, "read_file", data))
    assert "末尾原文" not in first["excerpt"]
    args = dict(matches=[dict(step=1, ref="E1", quote="末尾原文")])
    assert not (await acceptance.verify(t, args))["ok"]
    page = await t.page(dict(ref=first["ref"], page=first["pages"]))
    more = json.loads(acceptance.observe(t, "read_private_context", page))
    args["matches"][0]["ref"] = more["evidence_ref"]
    assert (await acceptance.verify(t, args))["ok"]
    other = await t.page(dict(ref=t.paginate("主人旧对话")["ref"], page=1))
    assert "evidence_ref" not in json.loads(acceptance.observe(t, "read_private_context", other))


@pytest.mark.parametrize("constraint", ["deadline", "calls"])
async def test_independent_review_cannot_extend_foreground_limits(live, monkeypatch, constraint):
    messages = [
        reply(call("plan_work", 1, title="今日安排", checks=["课程", "地点", "任务"])),
        reply(call("read_hub", 2, target="timetable", date=DAY), call("list_agent_tasks", 3)),
        reply(
            call(
                "verify_work",
                4,
                matches=[
                    dict(step=1, ref="E1", quote="数学分析"),
                    dict(step=2, ref="E1", quote="东九"),
                    dict(step=3, ref="E2", quote="当前列表为空"),
                ],
            )
        ),
    ]
    if constraint == "calls":
        messages.extend(reply(call("list_agent_tasks", i)) for i in range(5, 13))
    client = fake(live, *messages, {"content": "未经复审的结论"})
    if constraint == "deadline":
        monkeypatch.setattr(agent_runtime, "remaining", lambda cap: 19 if client.await_count >= 3 else cap)
    answer = await live.router.handle(q("今日安排，核对课程、地点和任务", 31))
    assert "尚未完成独立复核" in answer and "未经复审" not in answer
    assert client.await_count == (4 if constraint == "deadline" else 12)
    assert 0 < client.await_args.kwargs["timeout_seconds"] <= (19 if constraint == "deadline" else 300)
    assert client.await_args.kwargs["tools"] == []
