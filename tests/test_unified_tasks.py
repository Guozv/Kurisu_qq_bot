"""Shared task list over a disposable bot, including the existing approval path."""

import time

import pytest

from packages.tasks.query import TaskQuery
from services.ddl_reminder import ReminderService
from test_admin_management import client, env as env, login
from test_admin_workspace import directory
from test_agent_engine import agent as agent
from test_patrol_ui import console
from test_task_inventory import goal, legacy, watch

API = "/api/workspace/agent/tasks"


def seed(agent):
    goal(agent, objective="关注比赛 https://example.org/private work@example.org")
    tid = legacy(agent, query="hidden-query")
    watch(agent)
    legacy(agent, "专题报告", kind="research", minutes=0)
    ReminderService(agent.settings, agent.db).create(900, "提交作业", time.time() + 86400, [15, 0])
    with agent.db.transaction() as c:
        for num, scope in enumerate(("private:900", "group:101", "group:102", "private:900")):
            target, recipient = scope.split(":")
            c.execute(
                """INSERT INTO bili_jobs(request_key,scope,bot_id,user_id,target_kind,target_id,
                     source,bvid,created_at,updated_at,deadline) VALUES(?,?,800,?,?,?,'hidden-source',?,?,?,?)""",
                (
                    str(num),
                    "800:" + scope,
                    205 if num else 900,
                    target,
                    int(recipient),
                    ["主人下载", "甲群视频", "乙群视频", "他人私聊"][num],
                    100,
                    100,
                    200,
                ),
            )
        c.execute("UPDATE agent_jobs SET reason='hidden-failure' WHERE kind='research'")
    return tid


async def test_task_list_access_scope_and_projection(env, agent):
    tid = seed(agent)
    async with client(env) as c:
        assert (await c.get(API)).status_code == 401
        headers = await login(c)
        assert (await c.post(API, json={}, headers=headers)).status_code == 405
        r = await c.get(API)
        rows = r.json()["items"]
        assert len(rows) == 6
        assert {r["category"] for r in rows} == {"research", "monitor", "patrol", "goal", "ddl", "download"}
        assert all(
            x not in r.text for x in ("example.org", "work@", "hidden-", "他人私聊", "甲群视频", "乙群视频")
        )
        assert all("spec" not in row and "creator" not in row for row in rows)
        (monitor,) = (await c.get(API + "?category=monitor")).json()["items"]
        assert monitor["id"] == tid and "approve" in monitor["actions"] and not monitor["next_at"]
        assert monitor["frequency"] == "每 30 分钟"
        assert agent.store.get(tid)["state"] == "awaiting"
        (ddl,) = (r for r in rows if r["kind"] == "ddl")
        assert ddl["next_at"] == ddl["ends"] - 900
        (group,) = (await c.get(API + "?group=101")).json()["items"]
        assert group["title"] == "甲群视频" and group["actions"] == ["cancel"]
        assert not (await c.get(API + "?group=101&category=research")).json()["items"]
        assert (await c.get(API + "?group=103")).status_code == 403
        for q in ("offset=-1", "offset=100001", "category=unknown"):
            assert (await c.get(API + "?" + q)).status_code == 422
        env.router.set_group_access(101, False)
        assert (await c.get(API + "?group=101")).status_code == 403
        env.db.set_state("personal_delivery", "active", {"bot": 800, "owner": 901})
        assert (await c.get(API)).status_code == 403


def test_download_pages_and_constant_query_count(env, agent, monkeypatch):
    store = directory(env)
    with env.db.transaction() as c:
        for n in range(31):
            c.execute(
                """INSERT INTO bili_jobs(request_key,scope,bot_id,user_id,target_kind,target_id,
                     source,bvid,created_at,updated_at,deadline,cache_key)
                     VALUES(?,'800:private:900',800,900,'private',900,'hidden-source',?,10,10,20,?)""",
                (str(n), f"BV{n}", str(n)),
            )
            c.execute(
                """INSERT INTO bili_cache VALUES(?, 'BV',1,?,1080,100,'hash',1,60,'path',10,10,20)""",
                (str(n), f"缓存标题{n}"),
            )
            c.execute(
                """INSERT INTO pixiv_jobs(request_key,scope,bot_id,user_id,target_kind,target_id,
                     pid,created_at,updated_at,deadline) VALUES(?,'800:private:900',800,900,'private',900,?,10,10,20)""",
                (str(n), str(n)),
            )
    statements = []
    connect = env.db.connect

    def trace():
        c = connect()
        c.set_trace_callback(statements.append)
        c.execute("PRAGMA query_only=ON")
        return c

    monkeypatch.setattr(env.db, "connect", trace)
    first, second = store.tasks(), store.tasks(offset=50)
    assert len(statements) < 16
    assert store.tasks(query="缓存标题30")["total"] == 1
    assert first["total"] == 62 and len(second["items"]) == 12
    expected = [(k, str(i)) for k in ("pixiv", "bili") for i in range(31, 0, -1)]
    assert [(r["provider"], r["id"]) for r in first["items"] + second["items"]] == expected
    query = TaskQuery(env.s, env.db, agent.store)
    pages = [query.page(offset=i) for i in range(0, 62, 20)]
    assert [p["more"] for p in pages] == [True, True, True, False]
    assert [(r["kind"], r["id"]) for p in pages for r in p["items"]] == expected


@pytest.mark.parametrize("width", [375, 1360])
def test_task_console_and_approval(env, agent, width):
    tid = seed(agent)
    expect = pytest.importorskip("playwright.sync_api").expect
    with console(env, width, "inventory") as (page, app, dialog, fit, click, tab):
        expect(app.locator("article")).to_have_count(6)
        fit()
        app.get_by_label("任务范围").select_option("101")
        expect(app.locator("article")).to_have_count(1)
        expect(app).to_contain_text("甲群视频")
        expect(app.get_by_role("link", name="管理下载")).to_have_attribute("href", "#group/101/tasks")
        fit()
        app.get_by_label("任务范围").select_option("0")
        app.get_by_label("任务类型").select_option("monitor")
        expect(app).to_contain_text("公告更新")
        click("查看与管理")
        expect(dialog).to_contain_text("确认启动")
        fit()
        click("确认启动", dialog)
        expect(app).to_contain_text("已排队")
        assert agent.store.get(tid)["state"] == "queued"
        tab("任务中心")
        expect(app).to_contain_text("公告更新")
        fit()


def test_task_stage_guards_uncertain_delivery_and_revocations(env, agent):
    tid = seed(agent)
    store = directory(env)
    query = TaskQuery(env.s, env.db, agent.store)
    with env.db.transaction() as c:
        c.execute("UPDATE agent_jobs SET updated=0 WHERE id=?", (tid,))
        c.execute("UPDATE agent_jobs SET state='failed',reason='timeout' WHERE kind='research'")
        c.execute("UPDATE bili_jobs SET state='ready',delivery_key='test-key' WHERE request_key='0'")
        c.execute("""INSERT INTO outbox(dedupe_key,target_kind,target_id,body,status,created_at,last_error)
                        VALUES('test-key','private',900,'hidden-body','uncertain',10,'hidden-error')""")
        c.execute("UPDATE agent_goals SET ends=1")
    rows = {r["kind"]: r for r in query.page(stage="awaiting")["items"]}
    assert set(rows) == {"bili", "watch", "patrol"}
    assert "过期" in rows["watch"]["todo"] and "approve" not in rows["watch"]["actions"]
    download = rows["bili"]
    assert not download["actions"] and "核对" in download["todo"] and "hidden-" not in str(download)
    (old,) = store.tasks(status="uncertain")["items"]
    assert not old["can_cancel"] and not old["can_resend"]
    (failed,) = query.page(stage="failed")["items"]
    assert failed["reason"] == "执行超时" and "retry" in failed["actions"]
    (expired,) = query.page(stage="ended")["items"]
    assert expired["kind"] == "goal" and not expired["actions"] and not expired["next_at"]
    env.db.set_state("features", "websearch", False)
    (lost,) = query.page(stage="failed")["items"]
    assert "授权" in lost["todo"] and "retry" not in lost["actions"]


def test_grant_and_project_boundaries(env, agent):
    seed(agent)
    with env.db.transaction() as c:
        c.execute("UPDATE agent_jobs SET project_id=402 WHERE kind='watch'")
        c.execute("UPDATE agent_jobs SET bot=111 WHERE kind='research'")
        c.execute("UPDATE agent_goals SET owner=111")
        c.execute("UPDATE ddl_reminders SET owner_id=111")
        c.execute("UPDATE bili_jobs SET target_id=102 WHERE target_kind='private'")
        c.execute("UPDATE agent_jobs SET title='密码 hidden-input' WHERE kind='patrol'")
    (found,) = TaskQuery(env.s, env.db, agent.store).page()["items"]
    assert found["kind"] == "patrol" and "hidden-input" not in str(found)


@pytest.mark.parametrize("hour,kind", [(8, "briefing"), (14, "ddl")])
async def test_merged_reminder_brief_receipts(env, agent, hour, kind):
    from datetime import datetime
    from packages.core.personal_briefing import ZONE

    due = datetime(2030, 1, 1, hour, tzinfo=ZONE).timestamp()
    env.db.set_state("features", "aidaily", True)
    reminders = ReminderService(env.s, env.db)
    for title in ("交作业", "报名"):
        reminders.create(900, title, due, [0], now=due - 3600)
    await reminders.tick(now=due)
    query = TaskQuery(env.s, env.db, agent.store)

    def rows():
        result = query.page(category="ddl")["items"]
        assert len(result) == 2
        return result

    assert all(r["result"] == "待发送" for r in rows())
    with env.db.transaction() as c:
        token = c.execute("SELECT token FROM personal_packages WHERE kind=?", (kind,)).fetchone()[0]
        c.execute("UPDATE outbox SET status='uncertain' WHERE body=?", (token,))
        c.execute("INSERT INTO personal_receipts VALUES(?,?,?,?)", (token, "detail", "hidden-detail", due))
    assert all("待确认" in r["result"] and "核对" in r["todo"] for r in rows())
    with env.db.transaction() as c:
        c.execute("UPDATE outbox SET status='failed' WHERE body=?", (token,))
    assert all("投递失败" in r["reason"] for r in rows())
    with env.db.transaction() as c:
        c.execute("INSERT INTO personal_receipts VALUES(?,?,?,?)", (token, "brief", "hidden-mid", due))
    assert all(r["result"] == "已发送提醒" and not r["reason"] for r in rows())
    assert "hidden-" not in str(rows()) and token not in str(rows())
    with env.db.transaction() as c:
        c.execute("UPDATE personal_packages SET owner=901 WHERE token=?", (token,))
    assert all("待确认" in r["result"] for r in rows())


async def test_direct_delivery_uses_latest_queued_offset(env, agent):
    now = time.time()
    env.db.set_state("features", "aidaily", False)
    reminders = ReminderService(env.s, env.db)
    rid = reminders.create(900, "交材料", now + 3600, [30, 0], now=now)
    await reminders.tick(now=now + 1800)
    with env.db.transaction() as c:
        c.execute("UPDATE outbox SET status='sent' WHERE dedupe_key GLOB 'ddl:*'")
    query = TaskQuery(env.s, env.db, agent.store)
    (first,) = query.page(category="ddl")["items"]
    assert first["result"] == "已发送提醒" and first["next_at"]
    await reminders.tick(now=now + 3600)
    with env.db.transaction() as c:
        c.execute("UPDATE outbox SET status='uncertain' WHERE dedupe_key GLOB 'ddl:*' AND status='pending'")
    (last,) = query.page(category="ddl")["items"]
    assert "核对" in last["todo"] and not last["next_at"]
    reminders.edit(900, rid, "新版本", now + 7200, [0], now=now + 3601)
    (edited,) = query.page(category="ddl")["items"]
    assert not edited["result"] and edited["next_at"]
