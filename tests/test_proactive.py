"""No real mail, reminders, QQ or provider calls in these workflow tests."""

import time
import json
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock


from apps.qqbot.personal import PersonalAgent
from packages.core import mail_queue, proactive
from packages.core.agent_metrics import Metrics
from packages.core.personal_briefing import ZONE
from test_personal_delivery import env as env, query, rows, web


def at(hour, minute=0):
    return datetime(2031, 8, 5, hour, minute, tzinfo=ZONE).timestamp()


def inbox(e, now, mail_id, *, thread="x", subject="同名作业", body="正文", sender="sender@example.org"):
    e.db.set_state("features", "gmail", True)
    with e.db.transaction() as c:
        return mail_queue.capture(c, e.s, "local", mail_id, sender, subject, now, body, thread=thread)


def draft(e, now, mail_id, *, due=None, title="交报告", project="", **kw):
    kw.setdefault(
        "body", f"请在{datetime.fromtimestamp(due or now + 5000, ZONE):%m月%d日 %H:%M}截止前完成{title}。"
    )
    mid = inbox(e, now, mail_id, **kw)
    stamp = datetime.fromtimestamp(due or now + 5000, ZONE).strftime("%Y-%m-%d %H:%M")
    with e.db.transaction() as c:
        row = c.execute("select * from personal_mail where id=?", (mid,)).fetchone()
        mail_queue._propose(c, e.jobs.reminders, row, [dict(title=title, due=stamp, project=project)], now)
        rec = c.execute("select * from personal_mail_drafts where mail=?", (mid,)).fetchone()
        return rec and dict(rec)


def read_pkg(e, now, kind):
    pkg = query(e, "select * from personal_packages where kind=? order by created desc", kind)[0]
    with closing(e.db.connect()) as c:
        if not proactive.render(c, e.s, pkg, now):
            return None
        return pkg["brief"]


async def test_evening_unique_new_and_late_ddl(env):
    e = env
    now = at(21)
    proactive.tick(e.s, e.db, now)
    assert not rows(e)
    first = e.jobs.reminders.create(900, "优先作业", now + 5 * 3600, [0], now=now)
    proactive.tick(e.s, e.db, now + 1)
    proactive.tick(e.s, e.db, now + 60)
    assert len(rows(e)) == 1
    brief = read_pkg(e, now + 120, "evening")
    assert "明日截止" in brief and "优先作业" in brief and "建议" in brief
    assert not query(e, "select * from ddl_jobs where queued_at is not null")
    e.jobs.reminders.edit(900, first, "已改期", now + DAY * 4, [0], now=now + 121)
    assert not read_pkg(e, now + 150, "evening")
    proactive.tick(e.s, e.db, now + DAY)
    assert len(rows(e)) == 1


def test_quiet_hours_urgent_draft_dismiss_and_account_switch(env):
    e = env
    now = at(23, 30)
    first = draft(e, now, "a", due=now + 1800)
    draft(e, now, "b", due=now + 7200, title="下次再做")
    proactive.tick(e.s, e.db, now)
    proactive.tick(e.s, e.db, now + 30)
    assert len(rows(e)) == 1
    assert "交报告" in read_pkg(e, now + 30, "urgent")
    assert "下次再做" not in read_pkg(e, now + 30, "urgent")
    assert not read_pkg(e, now + 1800, "urgent")
    with e.db.transaction() as c:
        c.execute("update personal_mail_drafts set status='rejected' where id=?", (first["id"],))
    assert not read_pkg(e, now, "urgent")
    proactive.tick(e.s, e.db, now + 3601)
    assert "下次再做" in read_pkg(e, now + 3670, "urgent")
    mail_queue.bind_account(e.db, e.s, "switched")
    assert not read_pkg(e, now + 3670, "urgent")


DAY = 86400


def test_issue_claim_and_recovery_of_service_incident(env):
    e = env
    Metrics(e.s, e.db)

    def add(stage, failure, when):
        with e.db.transaction() as c:
            c.execute(
                """insert into agent_samples(bot,owner,stage,at,outcome) values(?,?,?,?,?)""",
                (800, 900, stage, when, "failed" if failure else "success"),
            )

    now = at(7, 50)
    for stage in ("qwen", "gpt", "deepseek"):
        for i in range(3):
            add(stage, True, now - i * 10)
    proactive.tick(e.s, e.db, now)
    assert not rows(e)
    proactive.tick(e.s, e.db, at(8, 1))
    assert len(rows(e)) == 1
    assert "GPT" in read_pkg(e, at(8, 1), "alert")
    add("qwen", False, at(8, 6))
    proactive.tick(e.s, e.db, at(8, 7))
    assert "Qwen" not in read_pkg(e, at(8, 7), "alert")
    proactive.tick(e.s, e.db, at(21))
    assert len(rows(e)) == 2
    assert "Qwen" in read_pkg(e, at(21), "evening") and "恢复" in read_pkg(e, at(21), "evening")


def test_daily_limit_spill_and_revocation(env):
    e = env
    Metrics(e.s, e.db)
    e.db.set_state("personal_delivery", "800:900", {"daily_limit": 1})
    for i, stage in enumerate(("gpt", "qwen")):
        with e.db.transaction() as c:
            for j in range(3):
                c.execute(
                    "insert into agent_samples(bot,owner,stage,at,outcome) values(?,?,?,?,?)",
                    (800, 900, stage, at(10, i) - j, "failed"),
                )
        proactive.tick(e.s, e.db, at(10, i))
    assert len(rows(e)) == 1
    proactive.tick(e.s, e.db, at(21))
    assert "Qwen" in read_pkg(e, at(21), "evening") and "GPT" not in read_pkg(e, at(21), "evening")
    e.db.set_state("features", "personal_agent", False)
    assert not read_pkg(e, at(21), "evening")
    assert not read_pkg(e, at(10), "alert")


def test_mail_same_titles_project_and_conversation(env):
    now = time.time()
    first = draft(env, now, "m1", thread="one", body="项目甲 交报告", project="项目甲")
    second = draft(env, now + 1, "m2", thread="two", body="项目乙 交报告 改期", project="项目乙")
    third = draft(env, now + 2, "m3", thread="three", body="项目甲 截止时间改期", due=now + 7200)
    assert len(query(env, "select * from personal_mail_drafts where status='pending'")) == 3
    assert first["id"] != second["id"] and not third["reminder"]
    assert "项目甲" in first["title"] and "项目乙" in second["title"]


def test_late_change_displays_trace_and_new_item(env):
    now = time.time()
    old = draft(env, now, "one", body="作业")
    original = mail_queue.review(env.s, env.db, old["id"], "approve")
    new = draft(env, now + 1, "two", body="交报告延至周五。", due=now + 7200)
    assert new["reminder"] == original["reminder"]
    env.authorized = True
    with web(env) as c:
        item = c.get("/api/workspace/agent/mail").json()["drafts"][0]
        assert item["old_due"] == old["due"] and item["evidence"] == "交报告延至周五。"
        url = "/api/workspace/agent/mail/drafts/" + new["id"]
        assert c.post(url, json={"action": "create"}).status_code == 200
        assert c.post(url, json={"action": "approve"}).status_code == 409
    assert len(query(env, "select * from ddl_reminders where revision=1")) == 2


async def test_long_mail_scan_beyond_first_20000_and_keep_original(env):
    now = time.time()
    due = datetime.fromtimestamp(now + 7200, ZONE).strftime("%Y-%m-%d %H:%M")
    phrase = "请在周三之前提交项目乙报告"
    body = ("课程通知正文\n" * 8000) + phrase
    inbox(env, now, "mail", body=body)
    answer = {
        "summary": "摘要",
        "drafts": [dict(title="提交报告", due=due, evidence=phrase, project="项目乙")],
    }
    env.s.chatgpt_chat_enabled = True
    gpt = AsyncMock(return_value={"content": json.dumps(answer, ensure_ascii=False)})
    agent = SimpleNamespace(
        settings=env.s, db=env.db, enabled=lambda: True, metrics=Metrics(env.s,env.db),
        router=SimpleNamespace(chat=SimpleNamespace(gpt_llm=SimpleNamespace(configured=True, complete_message=gpt))),
    )
    assert await env.jobs.tick(lambda text, g: PersonalAgent.process_mail(agent, text, g)) == "ready"
    gpt.assert_awaited_once()
    assert gpt.await_args.kwargs["web_search"] is False
    excerpts = json.loads(gpt.await_args.args[0][1]["content"])["segments"]
    assert any(phrase in part for part in excerpts)
    assert all(len(part) <= 4200 for part in excerpts)
    assert body in query(env, "select * from personal_packages where kind='mail'")[0]["detail"]
    assert len(query(env, "select * from personal_mail_drafts where title like '%项目乙%'")) == 1


async def test_proactive_controls_are_protected_and_effective(env):
    now = time.time()
    draft(env, now, "mail", due=now + 1700)
    path = "/api/workspace/agent"
    env.authorized = False
    with web(env) as c:
        assert c.get(path + "/briefing").status_code == 401
        env.authorized = True
        item = c.get(path + "/briefing").json()["events"][0]
        assert item["level"] == 0 and "交报告" in item["text"]
        assert c.post(path + "/digest/settings", json={"daily_limit": 9999}).status_code == 422
        assert c.post(path + "/digest/settings", json={"daily_limit": 0}).status_code == 200
        assert c.post(path + "/digest/events/" + item["id"] + "/dismiss").status_code == 200
        assert not c.get(path + "/briefing").json()["events"]
        proactive.tick(env.s, env.db)
        assert not rows(env)
        assert len(query(env, "select * from personal_mail_drafts where status='pending'")) == 1


async def test_morning_owner_worker_accepts_proposals_and_never_resends(env):
    e = env
    now = at(8)
    e.db.set_state("features", "aidaily", True)
    draft(e, now, "one", title="会议确认", due=now + 20 * 3600)
    from test_personal_delivery import make_worker

    await make_worker(e).tick(now)
    pkg = query(e, "select * from personal_packages where kind='briefing'")[0]
    from packages.core.personal_briefing import render
    from contextlib import closing

    with closing(e.db.connect()) as c:
        assert render(e.s, c, pkg)
        assert "会议确认" in pkg["detail"]
    proactive.tick(e.s, e.db, at(21))
    assert len(rows(e)) == 1
    e.db.set_state("features", "gmail", False)
    with closing(e.db.connect()) as c:
        assert render(e.s, c, pkg)
        assert "会议确认" not in pkg["detail"]


def test_never_wake_for_unverified_model_only_guess(env):
    now = at(23, 30)
    draft(env, now, "mail", due=now + 1700, body="一封没有截止日期的邮件")
    proactive.tick(env.s, env.db, now)
    assert not rows(env)
