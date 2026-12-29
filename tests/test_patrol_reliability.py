"""Patrol checkpoints and owner-only simulations use no live services."""

import asyncio
from contextlib import closing
import hashlib
import json
import time
from unittest.mock import AsyncMock

import pytest

from packages.core import (
    mail_queue,
    mail_reader,
    patrol,
    patrol_dialogue,
    patrol_private,
    patrol_run,
    patrol_schedule,
)
from packages.core.agent_metrics import RunLimitExceeded
from services.gmail_notifier.reader import ReadWorker
from services.site_reader.hub import table_data
from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_gmail import FakeAPI, message
from test_patrol import notices, T0, SITE, job


@pytest.mark.parametrize(
    "text,expected",
    [
        ("每天早 8 点晚 6 点巡查", ["08:00", "18:00"]),
        ("每天早晚八点", ["08:00", "20:00"]),
        ("工作日早上九点和晚上六点半", ["09:00", "18:30"]),
        ("每天早八点巡查 Gmail: subject:晚上六点", ["08:00"]),
    ],
)
def test_clocks(text, expected):
    assert patrol_schedule.parse(text, T0)["times"] == expected


async def test_ddl_execution_day_and_target_day_independent(agent, monkeypatch):
    agent.store.clock = lambda: T0
    result = await agent.execute(q("明天上午八点查看明天的DDL"))
    spec = json.loads(agent.store.get(result.split("#")[1][:10])["spec"])
    assert patrol_schedule.stamp(spec["schedule"]["once"]) == "2026-12-29 08:00"
    assert spec["sources"] == [dict(kind="ddl", target="2026-12-29")]
    rows = [
        dict(key=k, title=t, text="截止时间", date="2026-12-" + k + " 11:00")
        for k, t in [("29", "交作业"), ("30", "做实验")]
    ]
    monkeypatch.setattr(patrol_run, "read", AsyncMock(return_value=rows))
    agent.store.clock = lambda: spec["schedule"]["once"]
    await agent.run(agent.store.claim())
    brief = notices(agent)[0]["brief"]
    assert "交作业" in brief and "做实验" not in brief
    repeated = await patrol_dialogue.plan(agent, "每天晚上八点查看明天的DDL", allowed=lambda: True)
    assert repeated["sources"][0]["target"] == "tomorrow"
    assert patrol_run._filter_rows(rows, repeated["sources"][0], agent.store.clock()) == [rows[1]]


@pytest.mark.parametrize(
    "wording,query",
    [
        ("每小时巡查 Gmail: subject:成绩", "subject:成绩"),
        ('每小时巡查 Gmail: subject:"成绩，查课表"', 'subject:"成绩，查课表"'),
        ("每小时巡查 Gmail: subject:学分 DDL bot状态", "subject:学分 DDL bot状态"),
        ("每小时巡查主题为“明天晚上八点查课表”的邮件", 'in:inbox subject:"明天晚上八点查课表"'),
    ],
)
async def test_mail_filter_cannot_select_another_tool(agent, wording, query):
    mail_queue.bind_account(agent.db, agent.settings, "test-box")
    rule = await patrol_dialogue.plan(agent, wording, allowed=lambda: True)
    assert rule["sources"] == [dict(kind="gmail", target=query, mailbox="test-box")]
    assert rule["schedule"]["minutes"] == 60
    agent.router.chat.gpt_llm.complete_message.assert_not_called()


def page(n):
    return dict(key=str(n), title="事项" + str(n), text="消息" + str(n), url=SITE + "/" + str(n), date="")


async def inspect(agent, rule, ask, previous=None, **kwargs):
    return await patrol_run.inspect_sources(
        agent, rule, allowed=lambda: True, ask=ask, nonce="test", previous=previous, **kwargs
    )


def answer(request):
    rows = json.loads(request)["materials"]
    return {
        "content": json.dumps(dict(answer="\n".join(e["title"] + f"[{e['id']}]" for e in rows), matched=True))
    }


async def test_fair_30_plus_1_and_partial_retry_across_restart(agent, monkeypatch):
    clock = [time.time()]
    agent.store.clock = lambda: clock[0]
    sources = [dict(kind="web", target=SITE + "/" + str(k)) for k in (1, 2)]
    spec = dict(mode="watch", title="多来源", sources=sources, schedule=dict(minutes=30))
    task = patrol.save(agent.store, spec, "fairness")
    identifier = task.split("#")[1][:10]
    agent.store.control(identifier, "approve", 1)
    inputs = []
    urgent = dict(page("考试"), title="考试改期")

    async def reply(messages, **_):
        request = messages[-1]["content"]
        inputs.append([e["title"] for e in json.loads(request)["materials"]])
        if len(inputs) == 2:
            raise RunLimitExceeded
        return answer(request)

    agent.router.chat.gpt_llm.complete_message.side_effect = reply
    monkeypatch.setattr(
        patrol_run,
        "read",
        AsyncMock(side_effect=[[], [], [page(i) for i in range(30)], [urgent], [], [], [], []]),
    )

    async def tick():
        await agent.run(agent.store.claim())
        clock[0] += 1800

    await tick()
    await tick()
    assert inputs[0][1] == "考试改期" and len(inputs[0]) == 30 and inputs[1] == ["事项29"]
    assert len(notices(agent)) == 1 and "考试改期" in notices(agent)[0]["brief"]
    before = json.loads(agent.store.get(identifier)["baseline"])
    assert before["stats"]["0"]["pending"] == 1 and before["stats"]["1"]["pending"] == 0
    assert patrol_run.digest("29") not in before["records"]["0"]
    assert "事项29" not in str(before)
    # The page no longer contains that event after the worker was restarted.
    with closing(agent.db.connect()) as c:
        assert c.execute("SELECT count(*) FROM patrol_pending_events").fetchone()[0] == 1
    await tick()
    await tick()
    assert inputs[2] == ["事项29"] and len(inputs) == 3
    assert len(notices(agent)) == 2 and "事项29" in notices(agent)[-1]["brief"]
    assert not patrol_run.queued(agent, agent.store.get(identifier))


async def test_unreferenced_rows_and_model_errors_do_not_advance(agent, monkeypatch):
    spec = dict(sources=[dict(kind="web", target=SITE)], mode="watch")
    rows = [page(x) for x in (1, 2, 3)]
    monkeypatch.setattr(patrol_run, "read", AsyncMock(return_value=rows))
    ask = AsyncMock(return_value={"content": '{"matched":true,"answer":"确认[1]","ignored":[2]}'})
    result = await inspect(agent, spec, ask, {"0": {}})
    first = result["snapshot"]["0"]
    assert all(patrol_run.digest(str(i)) in first for i in (1, 2))
    assert patrol_run.digest("3") not in first and len(first["@pending"]) == 1
    ask.side_effect = ValueError("synthetic protocol error")
    failed = await inspect(agent, spec, ask, result["snapshot"])
    assert failed["pending"] == 1 and failed["failed"] and not failed["answer"]
    assert failed["snapshot"] == result["snapshot"]


async def test_long_local_result_preserves_tail_and_does_not_swallow_overflow(agent, monkeypatch):
    rows = [dict(key=str(i), title=f"项目{i}" + ("明" * 90), text="已确认") for i in range(150)]
    monkeypatch.setattr(patrol_run, "read", AsyncMock(return_value=rows))
    key = job(agent, kind="ddl", mode="report", target="")
    await agent.run(agent.store.claim())
    with closing(agent.db.connect()) as c:
        first = c.execute("SELECT brief,detail FROM personal_packages WHERE kind='patrol'").fetchone()
        waiting = c.execute("SELECT count(*) FROM patrol_pending_events").fetchone()[0]
        assert "全文" in first["brief"] and len(first["detail"]) > 3290
        assert waiting and first["detail"].count("已确认") + waiting == len(rows)
        assert json.loads(agent.store.get(key)["baseline"])["stats"]["0"]["pending"] == waiting
    agent.store.control(key, "cancel", 2)
    with closing(agent.db.connect()) as c:
        assert not c.execute("SELECT 1 FROM patrol_pending_events").fetchone()


def courses(data, *, kind="timetable", period="2026-2027学年第一学期", full=True):
    header = ["课程名称", "上课时间" if kind == "timetable" else "考试时间", "学年学期", "学号"]
    table = [header] + [[title, slot, period, "U1234567"] for title, slot in data]
    return table_data(
        kind, [table], b"grant-1", proof=dict(term=period, total=len(data), full=full, empty=not data)
    )


@pytest.mark.parametrize("kind", ["exam", "timetable"])
async def test_term_bound_add_edit_remove_restore_and_pagination(agent, monkeypatch, kind):
    spec = dict(sources=[dict(kind="site", target=kind, account="a" * 32)], mode="watch")
    data = [("数学分析", "周一"), ("高等代数", "周一")]
    read = AsyncMock()
    monkeypatch.setattr(patrol_run, "read", read)
    previous = None

    async def tick(values, **opts):
        nonlocal previous
        read.return_value = courses(values, kind=kind, **opts)
        result = await inspect(agent, spec, AsyncMock(), previous)
        previous = result["snapshot"]
        return result

    assert not (await tick(data))["answer"]
    before = previous
    assert (await tick(data[:1], full=False))["failed"] and previous == before
    assert "取消" in (await tick(data[:1]))["answer"]
    assert "恢复" in (await tick(data))["answer"]
    edited = [("数学分析", "周二"), ("高等代数", "周二")]
    result = await tick(edited)
    assert "数学分析" in result["answer"] and "高等代数" in result["answer"]
    assert result["answer"].count("更新") == 2 and "U1234567" not in str(result)
    assert not (await tick(edited[::-1]))["answer"]
    assert not (await tick(data[:1], period="2026-2027学年第二学期"))["answer"]
    assert "新增" in (await tick(data, period="2026-2027学年第二学期"))["answer"]
    assert "取消" in (await tick([], period="2026-2027学年第二学期"))["answer"]


async def test_only_abnormal_health_does_not_notify_recovery(agent, monkeypatch):
    health = dict(containers={"worker": "healthy"}, last_24h={}, backlog={"delivery": 0, "waiting": 0})
    monkeypatch.setattr(patrol_private.owner_tools, "status", AsyncMock(return_value=health))
    rule = await patrol_dialogue.plan(
        agent, "每小时检查一下机器人运行状态，异常时提醒我", allowed=lambda: True
    )
    first = await inspect(agent, rule, AsyncMock())
    health["containers"]["worker"] = "unhealthy"
    failed = await inspect(agent, rule, AsyncMock(), first["snapshot"])
    assert "unhealthy" in failed["answer"]
    health["containers"]["worker"] = "healthy"
    normal = await inspect(agent, rule, AsyncMock(), failed["snapshot"])
    assert not normal["answer"] and "不是异常状态" in normal["detail"]
    assert normal["snapshot"] == first["snapshot"]


async def test_gmail_paginates_watch_across_restart_without_body_or_duplicates(agent):
    clock = [time.time()]
    agent.store.clock = lambda: clock[0]
    box = hashlib.sha256(b"owner@example.com").hexdigest()[:24]
    mail_queue.bind_account(agent.db, agent.settings, box)
    api = FakeAPI()
    messages = ["old"]
    tokens = []

    async def search(query, token):
        assert query == "subject:成绩"
        start = int(token.removeprefix("page")) if token else 0
        tokens.append(start)
        values = {"messages": [dict(id=k) for k in messages[start : start + 10]]}
        if len(messages) > start + 10:
            values["nextPageToken"] = f"page{start + 10}"
        return values

    async def meta(mid):
        data = message(mid, timestamp=int(clock[0]))
        data["payload"] = {"headers": [dict(name="Subject", value="通知" + mid)]}
        return data

    api.patrol_page = search
    api.metadata = AsyncMock(side_effect=meta)
    api.search = AsyncMock(side_effect=AssertionError)
    identifier = job(agent, kind="gmail", target="subject:成绩")

    async def tick():
        worker = ReadWorker(agent.settings.model_copy(update={"bot_qq": 0}), agent.db, api)
        task = asyncio.create_task(agent.run(agent.store.claim()))
        async with asyncio.timeout(6):
            while not task.done():
                if await worker.tick():
                    break
                await asyncio.sleep(0.01)
            await task
        clock[0] += 1800

    await tick()
    messages[:0] = ["A" + str(i) + "Z" for i in range(37)]
    await tick()
    assert tokens == [0, 0, 10, 20]
    assert "通知A29Z" in notices(agent)[0]["brief"]
    with closing(agent.db.connect()) as c:
        row = c.execute("SELECT payload FROM patrol_pending_events WHERE event='gmail'").fetchone()
        assert json.loads(row[0])["token"] == "page30"
        assert not mail_reader.read(c, agent.settings, c.execute("SELECT id FROM mail_reads").fetchone()[0])
    await tick()
    assert tokens[-1] == 30
    await tick()
    assert len(notices(agent)) == 2
    text = "\n".join(row["brief"] for row in notices(agent))
    assert all(text.count("通知A" + str(i) + "Z") == 1 for i in range(37))
    assert "通知old" not in text and "page30" not in agent.store.get(identifier)["baseline"]
    assert not api.message_calls and not api.search.called and api.metadata.await_count == 38
    with closing(agent.db.connect()) as c:
        assert not c.execute("SELECT 1 FROM patrol_pending_events").fetchone()


async def test_agent_simulation_matches_current_rule_without_writes(agent, env, monkeypatch):
    from test_admin_management import client, login

    key = job(agent)
    read = AsyncMock(side_effect=[[], [page("甲")]])
    monkeypatch.setattr(patrol_run, "read", read)
    await agent.run(agent.store.claim())
    prior = agent.store.get(key)
    agent.db.set_state("agent_limits", agent.metrics.key, {"warn": 1, "limit": 4})

    async def llm(messages, **_):
        from packages.core.agent_metrics import before_gpt

        await before_gpt()
        return answer(messages[-1]["content"])

    agent.router.chat.gpt_llm.complete_message.side_effect = llm
    async with client(env) as c:
        root = "/api/workspace/agent/patrol"
        data = dict(id=key, version=2)
        headers = await login(c)
        assert (await c.post(root + "/simulate", json=data)).status_code == 403
        agent.db.set_state("features", "patrol_simulation", False)
        assert (await c.post(root + "/simulate", json=data, headers=headers)).status_code == 422
        assert not (await c.get(root)).json()["simulation"]
        agent.db.set_state("features", "patrol_simulation", True)
        for x in (dict(data, version=1), dict(data, spec={}), dict(data, id="0000000000")):
            assert (await c.post(root + "/simulate", json=x, headers=headers)).status_code == 422
        task = asyncio.create_task(c.post(root + "/simulate", json=data, headers=headers))
        async with asyncio.timeout(5):
            while not task.done():
                await patrol_dialogue.console(agent)
                await asyncio.sleep(0.04)
        r = await task
        assert r.status_code == 200, r.text
        assert "事项甲" in r.json()["answer"] and "会" in r.json()["decision"]
        assert agent.store.get(key) == prior
        assert not notices(agent)
        with closing(agent.db.connect()) as db:
            assert not db.execute("SELECT 1 FROM patrol_pending_events").fetchone()
            assert db.execute("SELECT count(*) FROM patrol_history").fetchone()[0] == 1
            assert db.execute("SELECT requests FROM agent_usage").fetchone()[0] == 1
            assert not db.execute("SELECT 1 FROM agent_run_usage").fetchone()
            assert not db.execute("SELECT 1 FROM outbox").fetchone()
        agent.metrics.reserve()
        agent.metrics.reserve()
        with closing(agent.db.connect()) as db:
            assert (
                db.execute("SELECT count(*) FROM outbox WHERE dedupe_key GLOB 'agentquota:*'").fetchone()[0]
                == 1
            )
        result = (await c.get(root)).json()
        assert result["jobs"][0]["stats"][0]["baseline_at"] > 0


@pytest.mark.parametrize("width", [375, 1360])
def test_patrol_preview_modes_and_status_in_browser(env, width):
    from test_patrol_ui import console

    pw = pytest.importorskip("playwright.sync_api")
    stats = [dict(name="邮箱", state="已检查", items=32, changes=31, pending=1, baseline_at=time.time())]
    spec = {
        "title": "巡查",
        "schedule": {"minutes": 30, "times": []},
        "sources": [dict(kind="health", target="abnormal")],
        "mode": "watch",
        "immediate": False,
        "condition": "",
    }

    def answer_mock(path, body):
        if path == "patrol":
            return dict(
                accounts=[],
                jobs=[
                    dict(
                        id="abcdef1234",
                        state="queued",
                        version=2,
                        title="巡查",
                        description="只检测异常",
                        spec=spec,
                        stats=stats,
                        next_at=time.time() + 600,
                        times=[],
                        history=[],
                    )
                ],
            )
        if path == "patrol/simulate":
            assert body == dict(id="abcdef1234", version=2)
            return dict(answer="没有异常", decision="不会发送", detail="恢复正常已过滤", sources=[])
        assert path == "patrol/trial" and body == dict(spec=spec)
        return dict(answer="读取正常", sources=[])

    with console(env, width, "patrol", answer_mock) as (page, app, dialog, fit, click, _):
        pw.expect(app).to_contain_text("待处理 1")
        pw.expect(app).to_contain_text("基线")
        click("模拟本轮巡查")
        pw.expect(dialog).to_contain_text("不会发送")
        pw.expect(dialog).to_contain_text("恢复正常已过滤")
        fit()
        page.keyboard.press("Escape")
        click("检查来源")
        pw.expect(dialog).to_contain_text("读取正常")
        fit()


async def test_hub_only_marks_same_dom_complete_lists(monkeypatch):
    from pathlib import Path
    from services.site_reader import hub

    pw = pytest.importorskip("playwright.async_api")
    async with pw.async_playwright() as runtime:
        if not Path(runtime.chromium.executable_path).is_file():
            pytest.skip("Chromium not installed")
        browser = await runtime.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            page = await browser.new_page()
            await page.route(
                "**/*", lambda r: r.fulfill(status=200, content_type="text/html", body="<html></html>")
            )
            await page.goto("https://hubs.hust.edu.cn/schedule")

            async def collect(total, rows, extra="", term="2026-2027学年第一学期"):
                await page.set_content(
                    f"<h2>{term}</h2>共 {total} 条"
                    "<table><tr><th>课程名称</th><th>上课时间</th></tr>" + rows + "</table>" + extra
                )
                return await hub.inspect_page(page, "timetable", b"grant", False)

            row = "<tr><td>数学分析</td><td>周三</td></tr>"
            assert (await collect(1, row))[0]["complete"]
            assert not (await collect(2, row))[0]["complete"]
            assert not (await collect(1, row, "<button>下一页</button>"))[0]["complete"]
            assert not (await collect(1, row, "正在加载"))[0]["complete"]
            assert not (await collect(1, row, term=""))[0]["complete"]
            empty = (await collect(0, "<tr><td colspan=2>暂无数据</td></tr>"))[0]
            assert empty["complete"] and empty["empty"]
        finally:
            await browser.close()


async def test_removed_course_name_and_revoke_drops_ephemeral_labels(agent, monkeypatch):
    from packages.core import site_reader

    account = "b" * 32
    grant = dict(account=account, targets=["timetable"], status="active")
    agent.db.set_state(site_reader.NS, agent.memory.scope, {account: grant})
    receipt = patrol.save(
        agent.store,
        dict(
            mode="watch",
            title="课表",
            schedule={"minutes": 30},
            sources=[dict(kind="site", target="timetable", account=account)],
        ),
        "tt",
    )
    key = receipt.split("#")[1][:10]
    agent.store.control(key, "approve", 1)
    data = [("高等代数", "周四"), ("数学分析", "周五")]
    reader = AsyncMock(side_effect=[courses(data), courses(data[:1])])
    monkeypatch.setattr(patrol_run, "read", reader)
    now = [time.time()]
    agent.store.clock = lambda: now[0]
    await agent.run(agent.store.claim())
    now[0] += 1800
    await agent.run(agent.store.claim())
    assert "数学分析" in notices(agent)[0]["brief"] and "取消" in notices(agent)[0]["brief"]
    assert "高等代数" not in agent.store.get(key)["baseline"]
    with closing(agent.db.connect()) as c:
        assert c.execute("SELECT 1 FROM patrol_pending_events WHERE event='classes'").fetchone()
    agent.db.set_state(site_reader.NS, agent.memory.scope, {})
    patrol.purge_pending(agent.settings, agent.db)
    with closing(agent.db.connect()) as c:
        assert not c.execute("SELECT 1 FROM patrol_pending_events").fetchone()


async def test_delivery_controls_require_matching_live_version(agent, env, monkeypatch):
    from test_admin_management import client, login

    key = job(agent, kind="ddl", mode="report", target="")
    monkeypatch.setattr(patrol_run, "read", AsyncMock(return_value=[page("测试")]))
    await agent.run(agent.store.claim())
    with agent.db.transaction() as db:
        db.execute("UPDATE outbox SET status='uncertain',attempts=1 WHERE dedupe_key GLOB 'personal:*'")
    async with client(env) as c:
        root = "/api/workspace/agent"
        headers = await login(c)

        async def record():
            return (await c.get(root + "/patrol")).json()["jobs"][0]["history"][0]

        first = await record()
        assert first["delivery_status"] == "uncertain" and first["delivery_id"]
        url = root + "/digest/delivery/" + str(first["delivery_id"])
        action = dict(action="received", confirmed=True, status="uncertain", attempts=1)
        assert (await c.post(url, json=dict(action, attempts=2), headers=headers)).status_code == 409
        agent.store.control(key, "pause", 2)
        assert (await c.post(url, json=action, headers=headers)).status_code == 409
        hidden = await record()
        assert not hidden["summary"] and not hidden["delivery_id"]


@pytest.mark.parametrize(
    "payload",
    [
        {"matched": False},
        {"matched": False, "answer": "命中[1]", "ignored": [1, 2, 3]},
        {"matched": False, "answer": "", "ignored": [1]},
        {"matched": False, "answer": "", "ignored": [1, 1, 2, 3]},
        {"matched": "false", "answer": "[1]"},
        {"matched": True, "answer": "命中[1]", "ignored": [1, 2, 3]},
    ],
)
async def test_negative_decisions_require_complete_consistent_review(agent, monkeypatch, payload):
    spec = dict(sources=[dict(kind="web", target=SITE)], mode="watch")
    rows = [page(x) for x in (1, 2, 3)]
    monkeypatch.setattr(patrol_run, "read", AsyncMock(return_value=rows))
    ask = AsyncMock(return_value={"content": json.dumps(payload)})
    failed = await inspect(agent, spec, ask, {"0": {}})
    assert failed["pending"] == 3 and failed["failed"] == ["分析"]
    assert not failed["answer"] and list(failed["snapshot"]["0"]) == ["@pending"]
    ask.return_value = {"content": '{"matched":false,"answer":"","ignored":[1,2,3]}'}
    recovered = await inspect(agent, spec, ask, failed["snapshot"], backlog=failed["backlog"])
    assert not recovered["pending"] and not recovered["answer"] and not recovered["failed"]
    assert len(recovered["snapshot"]["0"]) == 3
    assert recovered["stats"]["0"]["filtered"]["未满足通知条件"] == 3


async def test_second_meeting_not_renumbered_when_first_cancelled(agent, monkeypatch):
    spec = dict(sources=[dict(kind="site", target="timetable", account="b" * 32)], mode="watch")
    rows = [("高等代数", "周一"), ("高等代数", "周四")]
    reader = AsyncMock(side_effect=[courses(rows), courses(rows[1:]), courses(rows[::-1])])
    monkeypatch.setattr(patrol_run, "read", reader)
    base = await inspect(agent, spec, AsyncMock())
    removed = await inspect(agent, spec, AsyncMock(), base["snapshot"])
    assert removed["stats"]["0"]["changes"] == 1 and "取消" in removed["answer"]
    resumed = await inspect(agent, spec, AsyncMock(), removed["snapshot"])
    assert resumed["stats"]["0"]["changes"] == 1 and "恢复" in resumed["answer"]


async def test_gmail_pending_replay_after_pause_loses_no_ids(agent, monkeypatch):
    mail_queue.bind_account(agent.db, agent.settings, "mailbox")
    rule = dict(
        mode="watch",
        title="邮件",
        condition="通知",
        schedule=dict(minutes=30),
        sources=[dict(kind="gmail", target="subject:通知")],
    )
    key = patrol.save(agent.store, rule, "mail-pending").split("#")[1][:10]
    agent.store.control(key, "approve", 1)
    now = [time.time()]
    agent.store.clock = lambda: now[0]
    rows = [page(i) for i in range(3)]
    old = [page("old")]
    reader = AsyncMock(side_effect=[old, rows, rows])
    monkeypatch.setattr(patrol_run, "read", reader)
    llm = agent.router.chat.gpt_llm.complete_message
    llm.return_value = {"content": '{"matched":true,"answer":"通知[1]"}'}
    await agent.run(agent.store.claim())
    now[0] += 1800
    await agent.run(agent.store.claim())
    agent.store.control(key, "pause", 2)
    agent.store.control(key, "resume", 3)
    current = agent.store.claim()
    nonce = f"patrol:{key}:4:{current['run']}:0"
    rid = mail_reader.new(agent.settings, agent.db, "search", nonce, query="subject:通知")
    with closing(agent.db.connect()) as c:
        row = mail_reader.read(c, agent.settings, rid, internal=True)
        assert not c.execute("SELECT 1 FROM patrol_pending_events").fetchone()
        assert patrol_private.mail_window(c, agent.settings, row)["stop"] == [patrol_run.digest("old")]
    llm.return_value = {"content": '{"matched":true,"answer":"通知[1]和[2]"}'}
    await agent.run(current)
    materials = json.loads(llm.await_args.args[0][1]["content"])["materials"]
    assert [e["title"] for e in materials] == ["事项1", "事项2"]
    checkpoint = json.loads(agent.store.get(key)["baseline"])["records"]["0"]
    assert "@mail_stop" not in checkpoint and "@pending" not in checkpoint
