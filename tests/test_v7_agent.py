"""Owner agent v7, synthetic data and isolated SQLite only."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock


from packages.agent import acceptance, work
from packages.core import agent_actions, agent_runtime, task_inventory
from packages.core.agent_registry import Turn
from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_agent_actions import app as app, call
from test_agent_runtime import live as live, call as fn, reply, fake
from test_hub_tool import hub as hub
from test_work_index import saved


async def test_credit_requires_credit_evidence(live):
    t = Turn(live, q("是否达到毕业学分"), None)
    t.work = {"checks": ["是否达到毕业学分"]}
    t.evidence["E1"] = ("read_hub", ("数学分析，地点东九",))
    result = await acceptance.verify(t, dict(matches=[dict(step=1, ref="E1", quote="东九")]))
    assert not result["ok"] and not t.verified


def test_resuming_without_new_reads_retains_history_but_not_new_proof(live):
    t = Turn(live, q("继续上次的核对"), None)
    t.work = dict(checks=["学分"], grant=[0], files=[], previous=[], verified=[1])
    work.stage(t)
    assert t.req._work_candidate["verified"] == [1]
    assert acceptance.missing(t) == [1]


def papers(title):
    return dict(
        patrol=dict(
            title=title,
            mode="report",
            schedule=dict(times=["09:00"]),
            sources=[dict(kind="papers", target="graph neural networks")],
        )
    )


async def test_reworded_subscription_not_missing(app):
    first, second = papers("每天看论文"), papers("每日论文追踪")
    a = await call(app, q("订阅每日论文", 1), "create_patrol", **first["patrol"])
    assert a.get("pending"), a
    b = await call(app, q("比对订阅", 2), "compare_tasks", plans=[second])
    assert b["data"][0]["status"] != "missing"
    await call(app, q("补建", 3), "reconcile_tasks", plans=[second], add_missing=True)
    await call(app, q("开启追踪", 4), "create_patrol", **second["patrol"])
    assert len(task_inventory.items(app)) == 1


async def test_dependencies_and_local_correction(live):
    from packages.agent import graph

    t = Turn(live, q("检查课程、地点与冲突，补充日期"), None)
    base = dict(title="检查课程", checks=["课程", "地点", "冲突"], dependencies=[dict(step=3, after=[1, 2])])
    cycle = dict(base, dependencies=[*base["dependencies"], dict(step=1, after=[3])])
    assert not (await work.plan(t, cycle))["ok"]
    assert (await work.plan(t, base))["data"]["ready"] == [1, 2]
    acceptance.observe(t, "read_hub", dict(ok=True, data=["课程数学分析", "地点东九", "冲突情况"]))
    acceptance.observe(t, "read_file", dict(ok=True, data=["待核对文本"]))

    def one(i, quote):
        return dict(step=i, ref="E1", quote=quote)

    assert not (await acceptance.verify(t, dict(matches=[one(3, "冲突情况")])))["ok"]
    assert (
        await acceptance.verify(
            t, dict(matches=[one(1, "课程数学分析"), one(2, "地点东九"), one(3, "冲突情况")])
        )
    )["ok"]
    assert not (await graph.revise(t, dict(remove=[3])))["ok"]
    assert (await graph.revise(t, dict(redo=[2], add=["日期"])))["data"]["ready"] == [2, 4]
    assert set(t.verified) == {1}
    assert not (await graph.revise(t, dict(dependencies=[dict(step=1, after=[1])])))["ok"]
    assert t.work["checks"] == ["课程", "地点", "冲突", "日期"]
    for _ in range(2):
        assert (await graph.revise(t, dict(redo=[2])))["ok"]
    assert not (await graph.revise(t, dict(redo=[2])))["ok"]


async def test_parallel_safe_reads_keep_original_order(live):
    t = Turn(live, q("课表和待办"), None)
    done = asyncio.Event()
    seen = []

    async def run(tool, args, i):
        seen.append(tool.name)
        if len(seen) == 2:
            done.set()
        await asyncio.wait_for(done.wait(), timeout=1)
        return dict(ok=True, i=i)

    t.call = run
    calls = [fn("list_ddl", 1), fn("read_hub", 2, target="timetable")]
    results = await agent_runtime.batch(t, None, calls, {"list_ddl", "read_hub"})
    assert [r["i"] for r in results] == [1, 2]
    assert seen == ["list_ddl", "read_hub"]


async def test_single_important_question_uses_blind_review(live):
    from packages.core import site_reader

    site_reader.rpc.return_value = {"rows": ["已修学分 87"]}
    client = fake(
        live,
        reply(fn("plan_work", 1, title="毕业学分", checks=["是否达到毕业学分"])),
        reply(fn("read_hub", 2, target="credit")),
        reply(fn("verify_work", 3, matches=[dict(step=1, ref="E1", quote="已修学分 87")])),
        {"content": "肯定能毕业。"},
        {"content": '{"unsupported":[1]}'},
        {"content": "肯定能毕业。"},
        {"content": "肯定能毕业。"},
    )
    result = await live.route(q("是否达到毕业学分", 411), AsyncMock(return_value={"message_id": 501}))
    assert "肯定能毕业" not in result.text
    assert "待核实" in result.text and "独立核验" in str(client.await_args_list[4].args)
    assert not saved(live)[0]["verified"]


async def test_repeat_failure_blocked_and_corrected_method_allowed(live):
    from packages.core.agent_registry import Tool

    failing = AsyncMock(return_value=dict(ok=False, error="网络连接失败"))
    tool = Tool("web", "read_stub", "", dict(term=dict(type="string")), ["term"], failing)
    t = Turn(live, q("查询新闻"), None, catalog=[tool])
    assert (await work.plan(t, {"title": "查询新闻", "checks": ["新闻"]}))["ok"]
    for n, (word, reason) in enumerate([("a", "network"), ("a", "repeat"), ("b", "network")]):
        assert (await t.call(tool, json.dumps({"term": word}), n))["reason"] == reason
    assert failing.await_count == 2


async def test_method_hint_is_derived_from_accepted_read_only_and_expires(live):
    from packages.agent import experience
    from packages.core.agent_registry import Tool
    from test_work_index import first

    await first(live)
    row = saved(live)[0]
    alt = Tool("docs", "doc_index", "", {}, [], AsyncMock(return_value={"ok": True}))
    src = Tool("docs", "doc_full", "", {}, [], AsyncMock(return_value={"ok": False}))
    t = Turn(live, q("继续选课", 71), None, catalog=[src, alt])
    t.work = row
    t.refs.update(failures={"doc_full": "network"}, read_order=["doc_full", "doc_index"])
    t.evidence = {"E1": ("doc_index", ("不应持久化的正文",))}
    update = experience.proposal(t, {1: ("E1", "不应持久化的正文")})
    with live.db.transaction() as c:
        experience.record(c, live, row, update)
    assert experience.recall(t)[0]["try"] == "doc_index"
    assert "不应持久化" not in str(live.db.get_state(experience.NS, live.memory.scope))
    t.work = dict(row, grant=[111])
    assert not experience.recall(t)
    t.work = row
    now = live.store.clock()
    live.store.clock = lambda: now + experience.TTL
    assert not experience.recall(t)


async def test_calendar_hints_never_use_other_accounts_or_old_data(live):
    from packages.agent import initiative
    from packages.core import hub_archive, site_reader
    from test_hub_tool import ACCOUNT, COURSE
    from packages.core.personal_delivery import put

    at = live.store.clock()
    when = at + 8 * 3600
    with live.db.transaction() as c:
        assert hub_archive.save(
            c, live.settings, ACCOUNT, "timetable", [dict(COURSE, key="course", text="08:00-09:00 东九")], at
        )
        marks = {int(when // 60): {1}}
        hint = initiative.clash(c, live.settings, at, when, marks, {"hub_snapshots": True}, exclude=1)
        assert "课表" in hint and "东九" not in hint
        assert "DDL" in initiative.clash(c, live.settings, at, when, marks, {}, exclude=7)
        put(c, site_reader.NS, live.memory.scope, {})
        assert not initiative.clash(c, live.settings, at, when, marks, {"hub_snapshots": True}, exclude=1)


async def test_explore_index_only_respects_scope_and_uses_budget(live):
    from packages.agent.initiative import follow

    goal = live.goals.create(
        dict(objective="资料跟进", sources=[dict(kind="search", target="project news")]), "v7"
    )
    live.goals.control(goal["id"], 1, "approve")
    current = live.goals.claim()
    base = "https://example.org/article"
    pages = SimpleNamespace(
        links={"https://other.example/": "外部", base + "/details": "原始报告"},
        rows={base: {}},
        visited={base},
        attempts=1,
        add=AsyncMock(),
    )
    ask = AsyncMock(return_value='{"indexes":[1]}')
    await follow(live, current, pages, "project news", lambda: True, ask)
    assert "外部" not in ask.await_args.args[1] and "https://" not in ask.await_args.args[1]
    pages.add.assert_awaited_once_with([base + "/details"], "project news", follow=True)
    ask.return_value = '{"indexes":[99]}'
    await follow(live, current, pages, "project news", lambda: True, ask)
    await follow(live, current, pages, "project news", lambda: False, ask)
    assert pages.add.await_count == 1
    with live.db.transaction() as c:
        assert c.execute("SELECT tools FROM agent_goal_runs").fetchone()[0] == 1


async def test_dependency_blocks_actual_tool_and_does_not_change_shared_schema(live):
    t = Turn(live, q("课程和学分"), None)
    await work.plan(
        t, dict(title="课程和学分", checks=["课程", "学分"], dependencies=[dict(step=2, after=[1])])
    )
    tool = t.catalog["list_ddl"]
    assert "work_step" not in tool.schema["properties"]
    assert (
        "work_step"
        in next(s for s in t.specs() if s["function"]["name"] == "list_ddl")["function"]["parameters"][
            "properties"
        ]
    )
    assert "work_step" not in tool.schema["properties"]
    assert not (await t.call(tool, '{"work_step":2}', 1))["ok"]
    assert not t.cache
    t.verified[1] = ("E1", "课程")
    assert (await t.call(tool, '{"work_step":2}', 2))["ok"]


async def test_relocate_immutable_file_evidence_only_by_explicit_argument(live, monkeypatch):
    media = live.router.chat.media
    monkeypatch.setattr(media.napcat, "call", AsyncMock(return_value={"url": "mock"}))
    monkeypatch.setattr(
        media, "private_file", AsyncMock(return_value=("开放课程的数学教材".encode(), "text/plain"))
    )
    req = q("核对数学教材", 23)
    req.document_files = ({"name": "test.txt", "file_id": "fake"},)
    req.has_nonchat_segments = True
    fake(
        live,
        reply(fn("plan_work", 1, title="核对数学教材", checks=["数学教材"])),
        reply(fn("discover_tools", 2, names=["read_file"])),
        reply(fn("read_file", 3)),
        reply(fn("verify_work", 4, matches=[dict(step=1, ref="E1", quote="开放课程的数学教材")])),
        {"content": "找到教材。"},
    )
    delivery = await live.route(req, AsyncMock(return_value={"message_id": 12}))
    assert delivery.state == "sent"
    (row,) = saved(live)
    assert row["proofs"]["1"]["position"] == [0, 0, len("开放课程的数学教材")]
    assert "开放课程" not in str(row)
    args = dict(id=row["id"], version=1, reuse_files=True)
    t = Turn(live, q("继续核对", 41), None)
    out = await work.resume(t, args)
    assert out["data"]["recovered"][0]["quote"] == "开放课程的数学教材"
    assert t.calls == 1
    with live.db.transaction() as c:
        c.execute("UPDATE private_documents SET expires=1 WHERE id=?", (row["files"][0]["id"],))
    new = Turn(live, q("接上次", 42), None)
    resumed = await work.resume(new, args)
    assert not resumed["data"]["recovered"] and resumed["data"]["stale"] == [1] and new.calls == 0


async def test_write_without_live_state_change_is_not_a_success(app, monkeypatch):
    from test_agent_actions import approve
    from test_agent_plan_tools import reminder

    await call(app, q("每天晨读", 22), "create_patrol", **reminder()["patrol"])
    (row,) = task_inventory.items(app)
    await agent_actions.confirm(app, q(f"确认任务 {row['id']} 1", 23))
    preview = await call(
        app, q("暂停晨读", 24), "control_agent_task", action="pause", id=row["id"], version=2
    )
    monkeypatch.setattr(app.store, "control", lambda *a, **kw: "已暂停")
    result = await agent_actions.confirm(app, approve(preview, 25))
    assert "待核对" in result and "已暂停" not in result


async def test_dynamic_method_cannot_grant_an_operation(live):
    from packages.agent import graph

    turn = Turn(live, q("核对课程计划"), None)
    await work.plan(turn, dict(title="课程计划", checks=["核对课程"]))
    assert not (await graph.revise(turn, dict(via=["create_patrol"])))["ok"]
    result = await graph.revise(turn, dict(via=["read_hub"], dependencies=[dict(step=1, after=[2])]))
    assert result["data"]["ready"] == [2]
    turn.evidence["E1"] = ("read_file", ("课程说明",))
    assert not (await acceptance.verify(turn, dict(matches=[dict(step=2, ref="E1", quote="课程说明")])))["ok"]
    assert (await graph.revise(turn, dict(remove=[2])))["data"]["ready"] == [1]


async def test_partial_calendar_hints_with_no_second_ddl(live):
    from packages.agent import initiative
    from packages.core import hub_archive, site_reader
    from packages.core.personal_delivery import put
    from test_hub_tool import ACCOUNT, DAY

    at = live.store.clock()
    with live.db.transaction() as c:
        assert hub_archive.save(
            c,
            live.settings,
            ACCOUNT,
            "exam",
            [dict(column="exam", title="期中", text=DAY + " 08:00-09:00", complete=True)],
            at,
        )
        assert "考试" in initiative.clash(c, live.settings, at, at + 8 * 3600, {}, {"hub_snapshots": True})
        assert not initiative.clash(c, live.settings, at, at + 9 * 3600, {}, {"hub_snapshots": True})
        assert not initiative.clash(c, live.settings, at, at + 8 * 3600, None, {"hub_snapshots": True})
        put(c, site_reader.NS, live.memory.scope, {})
        assert not initiative.clash(c, live.settings, at, at + 8 * 3600, {}, {"hub_snapshots": True})


async def test_invalid_recovery_cannot_replay_a_write(live):
    from packages.core.gpt_recovery import GPTFailure

    client = live.router.chat.gpt_llm.complete_message
    client.side_effect = [reply(fn("list_agent_tasks", 1)), GPTFailure("unknown"), {"content": "多余"}]
    result = await live.router.handle(q("列出任务", 209))
    assert client.await_count == 2 and "暂未完成" in result and "多余" not in result
