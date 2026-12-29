"""Owner feedback, operational counters and weekly reports in temporary databases."""

from datetime import datetime
from contextlib import closing
import json
import time
from types import SimpleNamespace

import pytest


from packages.core import agent_quality as quality, proactive
from packages.core.agent_store import JobStore
from packages.core.private_hybrid import private_scope
from packages.core.reasoning_turn import SCHEMA
from services.admin_web.quality import install
from test_admin_management import env as env, login, client
from test_agent_engine import agent as agent, q
from test_personal_delivery import query

BASE = "/api/workspace/agent/quality"


def mount(env):
    if not any(getattr(r, "path", None) == BASE for r in env.app.routes):
        protected = next(
            r for r in env.app.routes if getattr(r, "path", None) == "/api/workspace/agent/overview"
        )
        install(env.app, env.s, env.db, protected.dependant.dependencies[0].call)


async def test_explicit_style_preference_is_reversible_without_persisting_raw_turn(agent, env):
    assert await agent.execute(q("以后报告短一点", kind="group")) is None
    assert await agent.execute(q("以后报告短一点", user=901)) is None
    assert await agent.execute(q("这只是例子：以后报告短一点")) is None
    assert not quality.guidance(env.db, env.s)
    assert "已记录" in await agent.execute(q("以后报告短一点", 44))
    assert "精简" in quality.guidance(env.db, env.s)
    assert "已处理" in await agent.execute(q("以后报告短一点", 44))
    assert "已记录" in await agent.execute(q("以后报告详细一些", 45))
    assert "展开" in quality.guidance(env.db, env.s)
    assert "已撤销" in await agent.execute(q("撤销刚才反馈", 46))
    assert "精简" in quality.guidance(env.db, env.s)
    assert "已处理" in await agent.execute(q("撤销刚才反馈", 46))
    assert "已记录" in await agent.execute(q("以后回答先给结论", 47))
    assert query(env, "SELECT count(*) AS n FROM private_memories WHERE kind='procedure'")[0]["n"] == 1
    assert "已撤销" in await agent.execute(q("撤销刚才反馈", 48))
    assert not query(env, "SELECT id FROM private_memories WHERE kind='procedure'")
    raw = json.dumps(query(env, "select * from agent_feedback"), ensure_ascii=False)
    assert "以后报告" not in raw and "精简" not in raw and "先给结论" not in raw


async def test_source_marking_requires_a_clear_target(agent, env):
    assert "网址" in await agent.execute(q("这个来源不太可信"))
    assert "已记录" in await agent.execute(q("这个来源不太可信 https://example.org/doc/abc", 34))
    assert quality.low_trust(env.db, env.s, "https://example.org/other")
    assert not quality.low_trust(env.db, env.s, "https://other.example.org/abc")
    assert "example.org" not in str(query(env, "select * from agent_feedback"))
    other = env.s.model_copy(update={"owner_qq": 906})
    assert not quality.low_trust(env.db, other, "https://example.org")
    assert "已撤销" in await agent.execute(q("撤销上一条反馈", 35))
    assert not quality.low_trust(env.db, env.s, "https://example.org/other")


async def test_depth_feedback_binds_owner_receipt_no_prompt_change(agent, env):
    env.db.execute_script(SCHEMA)
    before = time.time() - 10
    with env.db.transaction() as c:
        c.execute(
            """INSERT INTO gpt_tier_turns
        (bot,scope,at,mode,automatic,intent,route,effort,upgraded,completed,millis,requests,attempts)
        VALUES(800,?,?,'smart',0,'casual','ordinary','medium',0,1,1000,1,'[]')""",
            (private_scope(env.s), before),
        )
    quality.bind_turn(env.s, env.db, q("未保留的原文"), SimpleNamespace(receipts=[123]), before - 1)
    req = q("刚才那个问题应该认真分析")
    req.reply_message_id = 124
    assert "请引用" in await agent.execute(req)
    req.reply_message_id = 123
    assert "已记录" in await agent.execute(req)
    rows = query(env, "select target from agent_feedback where category='depth'")
    assert rows == [dict(target="1")]
    assert "未保留" not in str(query(env, "select * from agent_turn_receipts"))
    assert env.db.get_state("gpt_tiering", "800") is None


async def test_mute_only_restricts_extra_notifications(agent, env):
    assert "明确" in await agent.execute(q("这种提醒不用单独发", 234))
    assert "已记录" in await agent.execute(q("模型故障提醒不用单独发", 235))
    when = datetime(2031, 7, 3, 9, 0, tzinfo=quality.ZONE).timestamp()
    with env.db.transaction() as c:
        for i in range(3):
            c.execute(
                "INSERT INTO agent_samples(bot,owner,at,stage,outcome) VALUES(800,900,?,'gpt','failed')",
                (when - i,),
            )
    proactive.tick(env.s, env.db, when)
    assert not query(env, "select token from personal_packages")
    proactive.tick(env.s, env.db, when + 12 * 3600)
    assert query(env, "select kind from personal_packages") == [{"kind": "evening"}]


async def test_weekly_execution_outcomes_retry_and_corrections(agent, env):
    env.db.execute_script(SCHEMA)
    stamp = datetime(2032, 1, 1, 9, tzinfo=quality.ZONE).timestamp()
    times = [stamp]
    store = JobStore(env.s, env.db, clock=lambda: times[0])
    quality.install(env.db)
    store.create(dict(kind="research", title="资料甲", query="开放科学"), epoch=0, mid="job")
    store.finish(store.claim(), reason="timeout")
    assert not query(env, "select * from agent_outcomes")
    times[0] += 90
    store.finish(store.claim(), reason="invalid")
    store.create(dict(kind="research", title="资料乙", query="实验进展"), epoch=0, mid="other")
    store.finish(store.claim())
    with env.db.transaction() as c:
        for target in (private_scope(env.s), "800:group:101"):
            c.execute(
                """insert into gpt_tier_corrections values(800,900,?,1,?,0,'casual','question','ordinary','medium')""",
                (target, stamp),
            )
    now = quality.monday(stamp) + quality.WEEK + 5
    quality.collect_week(env.s, env.db, now)
    quality.collect_week(env.s, env.db, now + 100)
    stats = query(env, "select stats from agent_weekly")
    assert len(stats) == 1 and "资料甲" not in stats[0]["stats"]
    report = json.loads(stats[0]["stats"])
    assert report["completed"] == 2 and report["rate"] == 0.5
    assert report["failed_by_reason"] == [dict(reason="内容格式或参数", count=1)]
    assert len(report["patterns"]) == 1 and report["patterns"][0]["count"] == 1
    assert report["advice"]


async def test_quality_trends_origin_revision_and_owner(env, agent):
    mount(env)
    path = BASE + "-trends"
    async with client(env) as c:
        assert (await c.get(path)).status_code == 401
        hdr = await login(c)
        data = (await c.get(path)).json()
        assert data["controls"]["workflow_combinations"] is True
        change = dict(key="workflow_combinations", value=False, revision=data["controls"]["revision"])
        assert (await c.post(path, json=change)).status_code == 403
        assert (await c.post(path, json={**change, "key":"gmail"}, headers=hdr)).status_code == 422
        assert (await c.post(path, json=change, headers=hdr)).status_code == 200
        assert (await c.post(path, json=change, headers=hdr)).status_code == 409
        assert not (await c.get(path)).json()["controls"]["workflow_combinations"]
        env.s.owner_qq = 902
        assert (await c.get(path)).status_code == 403
        assert (await c.post(path, json=change, headers=hdr)).status_code == 403


async def test_authenticated_owner_only_review_and_undo(env, agent):
    mount(env)
    assert "已记录" in await agent.execute(q("以后报告短一点"))
    async with client(env) as c:
        assert (await c.get(BASE)).status_code == 401
        hdr = await login(c)
        info = (await c.get(BASE)).json()
        assert info["votes"][0]["category"] == "report"
        assert (await c.post(BASE + "/settings", json={"quality": False})).status_code == 403
        assert (await c.post(BASE + "/settings", json={"quality": "no"}, headers=hdr)).status_code == 422
        assert (await c.post(BASE + "/settings", json={"quality": False}, headers=hdr)).status_code == 200
        assert not quality.guidance(env.db, env.s)
        path = BASE + "/" + str(info["votes"][0]["id"]) + "/undo"
        assert (await c.post(path, headers=hdr)).status_code == 200
        assert (await c.post(path, headers=hdr)).status_code == 409
        env.s.owner_qq = 902
        assert (await c.get(BASE)).status_code == 403
        assert (await c.post(path, headers=hdr)).status_code == 403


@pytest.mark.parametrize("width", [375, 1360])
def test_quality_browser(env, agent, width):
    from pathlib import Path
    from urllib.parse import urlsplit
    from fastapi.testclient import TestClient
    from test_admin_management import ORIGIN, PASSWORD
    from test_admin_workspace import directory

    pw = pytest.importorskip("playwright.sync_api")
    mount(env)
    directory(env)
    quality.feedback(agent, q("以后报告短一点", 80))
    env.db.execute_script(SCHEMA)
    with env.db.transaction() as c:
        for identifier, route in enumerate(("agent", "ordinary"), 1):
            c.execute(
                """INSERT INTO gpt_tier_corrections VALUES(800,900,?,?,?,0,'casual','question',?,'medium')""",
                (private_scope(env.s), identifier, time.time(), route),
            )
    quality.collect_week(env.s, env.db)
    errors = []
    with TestClient(env.app, base_url=ORIGIN) as api, pw.sync_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium is not installed")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 840})
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(7000)

        def respond(route):
            req = route.request
            url = urlsplit(req.url)
            assert url.hostname == "admin.example"
            headers = {k: v for k, v in req.headers.items() if k.lower() not in {"host", "content-length"}}
            response = api.request(
                req.method, url.path + "?" + url.query, content=req.post_data_buffer or b"", headers=headers
            )
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route("**/*", respond)
        page.goto(ORIGIN + "/#groups")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        page.locator(".group-card").first.wait_for()
        if page.evaluate("!!window.KurisuQuality"):
            page.evaluate("location.hash='#global/quality'")
        else:
            page.evaluate(Path("services/admin_web/static/workspace-quality.js").read_text())
            page.evaluate(
                "async()=>{const root=document.getElementById('workspace-content');await KurisuQuality.render(root,{}, {}, KurisuUI.state.generation);}"
            )
        page.get_by_text("本周质量概览", exact=True).wait_for()
        page.get_by_text("个人助手 · 1 次", exact=True).wait_for()
        page.get_by_text("普通档 · 1 次", exact=True).wait_for()
        page.get_by_text("运行质量与版本对照", exact=True).wait_for()
        retry = page.get_by_role("switch", name="正文发送前等待重连")
        retry.click()
        pw.expect(retry).to_have_attribute("aria-checked", "false")
        toggle = page.get_by_role("switch", name="每周保存内部统计")
        toggle.click()
        pw.expect(toggle).to_have_attribute("aria-checked", "false")
        page.on("dialog", lambda dlg: dlg.accept())
        page.get_by_role("button", name="撤销反馈", exact=True).click()
        page.get_by_text("还没有保留的反馈。", exact=True).wait_for()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.get_by_role("link", name="查看分类评测与纠错", exact=True).click()
        page.get_by_text("个人助手 · medium").wait_for()
        page.get_by_text("普通档回答 · medium").wait_for()
        page.evaluate("location.hash='#global/models'")
        page.get_by_text("启用后，主人私聊仍由个人助手处理").wait_for()
        page.get_by_role("switch", name="启用网页桥接").wait_for()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors
        browser.close()


def test_turn_counts_survive_metrics_expiry_and_no_backfill_duplication(env, agent):
    now = time.time()
    env.db.execute_script(SCHEMA)
    quality.install(env.db)
    with env.db.transaction() as c:
        for scope in ("800:private:900", "800:group:101", "800:private:901", "800:private:900"):
            c.execute(
                """INSERT INTO gpt_tier_turns
            (bot,scope,at,mode,automatic,intent,route,effort,upgraded,completed,millis,requests,attempts)
            VALUES(800,?,?,'smart',0,'casual','ordinary','medium',0,1,1000,1,'[]')""",
                (scope, now),
            )
    quality.install(env.db)
    with env.db.transaction() as c:
        c.execute("DELETE FROM gpt_tier_turns")
        assert quality.summarize(c, env.s, quality.monday(now), now + 1)["turns"] == 2


def test_manual_memory_forget_retires_feedback_entry(env, agent):
    assert quality.feedback(agent, q("以后回答短一点"))
    memory = query(env, "select * from private_memories")[0]
    agent.memory.record("forget", item=memory["id"], version=memory["version"])
    with closing(env.db.connect()) as c:
        assert not quality.dashboard(c, env.s)["votes"]


@pytest.mark.parametrize(
    "origin,text",
    [
        ("owner", quality.LABELS["concise"]),
        ("owner", "回答简短, 保留必要细节"),
        ("auto", "回答简短，保留必要细节！"),
    ],
)
async def test_style_feedback_must_not_adopt_an_existing_preference(agent, env, origin, text):
    with env.db.transaction() as c:
        agent.memory._save(c, 0, "procedure", text, origin)
    before = query(env, "SELECT * FROM private_memories")
    assert len(before) == 1
    await agent.execute(q("以后回答短一点", 81))
    await agent.execute(q("撤销上一条反馈", 82))
    assert query(env, "SELECT * FROM private_memories") == before
    assert not query(env, "SELECT * FROM agent_feedback")


async def test_same_style_two_messages_create_only_one_undo_target(agent, env):
    assert "已记录" in await agent.execute(q("以后回答短一点", 91))
    assert "已保留" in await agent.execute(q("以后回答简短一点", 92))
    assert len(query(env, "SELECT * FROM agent_feedback")) == 1
    assert "已撤销" in await agent.execute(q("撤销上一条反馈", 93))
    assert not query(env, "SELECT * FROM private_memories")
