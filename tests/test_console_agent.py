"""Exercise owner-only console flows against synthetic data without a bot worker."""

from contextlib import closing

import pytest

from test_admin_management import env as env
from test_agent_console_browser import _seed
from test_console_ui import console_page


def go(page, suffix):
    page.evaluate("s => location.hash = '#/agent/' + s", suffix)


def button(page, name):
    return page.get_by_role("button", name=name, exact=True)


def fit(page):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), page.url
    assert page.evaluate(
        "Array.from(document.querySelectorAll('dialog[open] .modal-body')).every(d => d.scrollWidth <= d.clientWidth)"
    ), page.url


@pytest.mark.parametrize("width", [375, 1360])
def test_agent_read_only(env, width):
    _seed(env)
    writes = []
    with console_page(env, width) as page:
        page.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
        go(page, "tasks")
        content = page.locator("main")
        content.get_by_role("navigation", name="个人助手栏目").wait_for()
        content.get_by_text("样例研究报告", exact=True).first.wait_for()
        assert content.get_by_role("navigation", name="个人助手栏目").get_by_role("link").count() == 6
        assert "步骤里的资料" not in content.inner_text()
        fit(page)
        content.get_by_label("任务类型").select_option("monitor")
        content.get_by_text("没有符合条件的任务").wait_for()
        content.get_by_label("任务类型").select_option("")
        content.get_by_text("样例研究报告", exact=True).first.click()
        content.get_by_text("核验并生成报告").wait_for()
        button(content, "返回任务列表").click()
        button(content, "新建任务").click()
        dialog = page.locator("dialog[open]")
        dialog.get_by_text("深度研究", exact=True).click()
        dialog.get_by_label("任务目标").fill("不提交的公开主题")
        dialog.get_by_label("公开搜索词").fill("样例")
        button(dialog, "核对规则").click()
        assert button(dialog, "创建并执行").is_disabled()
        fit(page)
        button(dialog.locator("header"), "关闭").click()
        for suffix, expected in [
            ("pending", "任务与资料"),
            ("goals", "新建目标"),
            ("patrol", "暂无巡查"),
            ("patrol/calendar", "当天没有预览范围内的安排"),
            ("patrol/history", "暂无执行记录"),
            ("patrol/notifications", "暂无通知"),
            ("patrol/query", "查询网页"),
            ("tasks/tools", "主人私聊工具权限"),
            ("tasks/exports", "近期 PDF 摘选"),
            ("tasks/recovery", "私聊资料接续"),
            ("tasks/reminders", "日程与 DDL"),
            ("library/projects", "人物与设备"),
            ("library/manage", "新建项目"),
            ("library/documents", "当前项目没有文件"),
            ("library/memory", "新增记忆"),
            ("inbox/mail", "最近的邮件"),
            ("inbox/notifications", "暂无通知"),
            ("inbox/search", "允许主动查询 Gmail"),
            ("inbox/gemini", "保存规则"),
            ("inbox/briefing", "每日个人早报"),
            ("library/reports", "阅读全文"),
        ]:
            go(page, suffix)
            content.get_by_text(expected).first.wait_for()
            fit(page)
            for switch in content.get_by_role("switch").all():
                assert switch.is_disabled()
            if suffix == "patrol/query":
                content.get_by_label("公开问题").fill("公开问题")
                assert button(content, "查询网页").is_disabled()
        button(content, "阅读全文").click()
        dialog.get_by_text("首屏结论").wait_for()
        assert "<b>普通文字</b>" in dialog.inner_text()
        assert dialog.locator("b").count() == 0
        assert dialog.get_by_role("link").first.get_attribute("rel") == "noopener noreferrer"
        fit(page)
        assert not writes


def test_agent_versioned_actions(env):
    _seed(env)
    with console_page(env, write={"agent"}) as page:
        go(page, "tasks")
        content = page.locator("main")
        content.get_by_role("navigation", name="个人助手栏目").wait_for()
        dialog = page.locator("dialog[open]")
        button(content, "新建任务").click()
        dialog.get_by_text("GitHub 监控", exact=True).click()
        dialog.get_by_label("任务目标").fill("跟踪测试仓库版本变化")
        dialog.get_by_label("公开仓库").fill("test/fixture")
        button(dialog, "核对规则").click()
        button(dialog, "保存并待确认").click()
        dialog.wait_for(state="hidden")
        content.get_by_text("跟踪测试仓库版本变化", exact=True).first.click()
        button(content, "确认启动").click()  # Chromium dismisses by default.
        with closing(env.db.connect()) as c:
            assert (
                c.execute("SELECT state FROM agent_jobs WHERE kind='github'").fetchall()[0][0] == "awaiting"
            )
        page.on("dialog", lambda d: d.accept())
        button(content, "确认启动").click()
        button(content, "暂停").wait_for()
        with closing(env.db.connect()) as c:
            assert [r[0] for r in c.execute("SELECT state FROM agent_jobs WHERE kind='github'")] == ["queued"]
        go(page, "tasks")
        content.get_by_text("跟踪测试仓库版本变化", exact=True).first.click()
        button(content, "暂停").click()
        button(content, "恢复").wait_for()
        with closing(env.db.connect()) as c:
            assert c.execute("SELECT state FROM agent_jobs WHERE kind='github'").fetchone()[0] == "paused"


def test_agent_preview_lifecycle(env):
    from packages.core.personal_delivery import install
    from test_admin_workspace import directory

    directory(env)
    install(env.s, env.db)
    with console_page(env, 375, write={"agent"}) as page:
        page.on("dialog", lambda d: d.accept())
        go(page, "goals")
        content = page.locator("main")
        content.get_by_role("navigation", name="个人助手栏目").wait_for()
        dialog = page.locator("dialog[open]")
        button(content, "新建目标").click()
        dialog.get_by_label("原始目标").fill("跟进离线测试截止时间")
        dialog.get_by_label("来源类型 1").select_option("ddl")
        button(dialog, "预览规则").click()
        dialog.get_by_text("48 小时").wait_for()
        fit(page)
        button(dialog, "返回修改").click()
        assert button(dialog, "保存并待确认").count() == 0
        dialog.get_by_label("完成条件").fill("处理完毕")
        button(dialog, "预览规则").click()
        dialog.get_by_text("完成条件 · 处理完毕").wait_for()
        with closing(env.db.connect()) as c:
            assert not c.execute("SELECT 1 FROM agent_goals").fetchone()
        button(dialog, "保存并待确认").click()
        dialog.wait_for(state="hidden")
        button(content, "确认启动").click()
        button(content, "模拟下一轮").click()
        dialog.get_by_text("核对来源与上轮检查点").wait_for()
        button(dialog.locator("header"), "关闭").click()
        button(content, "暂停").click()
        button(content, "恢复").wait_for()
        go(page, "patrol")
        button(content, "手动配置").click()
        dialog.get_by_label("任务类型").select_option("remind")
        dialog.get_by_label("任务目标或提醒内容").fill("离线测试重复提醒")
        dialog.get_by_label("执行频率").select_option("weekly")
        dialog.get_by_label("周三").check()
        button(dialog, "预览规则").click()
        button(dialog, "保存并待确认").wait_for()
        fit(page)
        with closing(env.db.connect()) as c:
            assert not c.execute("SELECT 1 FROM agent_jobs WHERE kind='patrol'").fetchone()
        button(dialog, "保存并待确认").click()
        button(content, "确认启动").click()
        button(content, "立即检查").wait_for()
        button(content, "暂停").click()
        button(content, "恢复").wait_for()
        with closing(env.db.connect()) as c:
            assert c.execute("SELECT state FROM agent_goals").fetchone()[0] == "paused"
            assert c.execute("SELECT state FROM agent_jobs WHERE kind='patrol'").fetchone()[0] == "paused"
            assert not c.execute("SELECT 1 FROM outbox").fetchone()
        go(page, "tasks")
        content.get_by_text("跟进离线测试截止时间", exact=True).first.click()
        content.get_by_text("执行过程", exact=True).wait_for()
        assert "#/agent/goals/" in page.url
        go(page, "library/projects")
        content.get_by_text("人物与设备").first.wait_for()


def test_agent_project_document_memory(env):
    _seed(env)
    with console_page(env, write={"agent"}) as page:
        page.on("dialog", lambda d: d.accept())
        go(page, "library/manage")
        content = page.locator("main")
        content.get_by_role("navigation", name="个人助手栏目").wait_for()
        dialog = page.locator("dialog[open]")
        button(content, "新建项目").click()
        dialog.get_by_label("项目名称").fill("本地集成演练")
        button(dialog, "确认保存").click()
        dialog.wait_for(state="hidden")
        content.get_by_role("link", name="打开工作区").first.click()
        content.get_by_role("link", name="项目文件").click()
        upload = content.get_by_label("选择文件")
        upload.set_input_files(
            {"name": "测试文档.txt", "mimeType": "text/plain", "buffer": b"local only" * 1024}
        )
        button(content, "上传文件").click()
        content.get_by_text("测试文档.txt").first.wait_for()
        content.get_by_role("link", name="管理私人记忆").click()
        button(content, "新增记忆").click()
        dialog.get_by_label("记忆内容").fill("演练专用记忆记录")
        button(dialog, "确认保存").click()
        dialog.wait_for(state="hidden")
        content.get_by_text("演练专用记忆记录").first.wait_for()
        with closing(env.db.connect()) as c:
            pid = c.execute("SELECT id FROM private_projects WHERE name='本地集成演练'").fetchone()[0]
            assert (
                c.execute("SELECT project FROM private_memories WHERE text='演练专用记忆记录'").fetchone()[0]
                == pid
            )
            assert (
                c.execute("SELECT project FROM private_documents WHERE name='测试文档.txt'").fetchone()[0]
                == pid
            )
    with console_page(env) as page:
        posts = []
        page.on("request", lambda r: posts.append(r.url) if r.method == "POST" else None)
        go(page, "library/memory")
        box = page.locator("main")
        box.get_by_label("搜索私人记忆").fill("不存在的演练内容")
        button(box, "查询").click()
        box.get_by_text("没有符合条件的记忆").wait_for()
        assert len(posts) == 1 and posts[0].endswith("/api/workspace/agent/memory/search")
        assert "演练" not in page.url


def test_agent_editor_preserves_existing_schedule_and_sources(env):
    """Opening, reviewing and saving edits must not adopt defaults for a new task."""
    import json
    import time

    from packages.core import patrol
    from packages.core.agent_store import JobStore
    from packages.core.personal_delivery import install
    from test_admin_workspace import directory

    directory(env)
    install(env.s, env.db)
    store = JobStore(env.s, env.db)
    specs = [
        (dict(kind="schedule", minutes=45, query="开源进展"), "每 45 分钟"),
        (dict(kind="schedule", daily="07:13", url="https://example.org/daily"), "每天 07:13"),
        (
            dict(kind="watch", daily="09:17", weekdays=[0, 3, 6], query="更新", keyword="学期"),
            "每周一、四、日 09:17",
        ),
        (
            dict(kind="github", minutes=65, repo="test/example", event="file", path="docs/news.md"),
            "每 65 分钟",
        ),
        (
            dict(kind="github", daily="10:14", repo="test/demo", event="keyword", keyword="release"),
            "每天 10:14",
        ),
        (
            dict(
                kind="read",
                url="https://example.org/a",
                additional=["https://example.org/b"],
                depth="standard",
            ),
            "单次执行",
        ),
        (dict(kind="research", query="公开资料", depth="team"), "单次执行"),
    ]
    for i, (spec, _) in enumerate(specs):
        store.create(dict(spec, title=f"规则保留测试{i}"), epoch=0, mid=f"test{i}")
    patrol.save(
        store,
        {
            "mode": "remind",
            "title": "定期提醒测试",
            "schedule": {
                "times": ["09:13", "20:12"],
                "monthdays": [1, 16, 25],
                "until": int(time.time()) + 86400 * 62 + 19,
            },
        },
        "test-patrol",
    )
    with closing(env.db.connect()) as c:
        jobs = c.execute("SELECT id,spec FROM agent_jobs ORDER BY title").fetchall()
    with console_page(env, write={"agent"}) as page:
        content = page.locator("main")
        dialog = page.locator("dialog[open]")
        for tid, stored in jobs:
            original = json.loads(stored)
            is_patrol = original["kind"] == "patrol"
            go(page, ("patrol" if is_patrol else "tasks") + "/job/" + tid)
            content.get_by_role("heading", name=original["title"]).first.wait_for()
            button(content, "修改").click()
            button(dialog, "预览规则" if is_patrol else "核对规则").click()
            if not is_patrol:
                expected = specs[int(original["title"][-1])][1]
                dialog.get_by_text(expected).first.wait_for()
            else:
                page.once("dialog", lambda d: d.accept())
            button(dialog, "保存新版本").click()
            dialog.wait_for(state="hidden")
            with closing(env.db.connect()) as c:
                row = c.execute("SELECT version,spec,state FROM agent_jobs WHERE id=?", (tid,)).fetchone()
                assert row["version"] == 2
                assert row["state"] == "awaiting"
                assert json.loads(row["spec"]) == original
        go(page, "tasks")
        button(content, "新建任务").click()
        dialog.get_by_text("定时研究", exact=True).click()
        assert dialog.get_by_label("执行方式").input_value() == "daily"
        assert dialog.get_by_label("北京时间").input_value() == "08:00"


def test_agent_editor_identity_cache_and_version_conflict(env):
    """History navigation and background refresh must never rebind an open draft."""
    from packages.core.agent_store import JobStore
    from packages.core.personal_delivery import install
    from test_admin_workspace import directory

    directory(env)
    install(env.s, env.db)
    store = JobStore(env.s, env.db)
    for idx in range(22):
        store.create(
            dict(kind="schedule", minutes=45, query="公开资料", title=f"编辑测试任务{idx}"),
            epoch=0,
            mid=f"editor{idx}",
        )
    with closing(env.db.connect()) as c:
        first, second = c.execute("SELECT id,title FROM agent_jobs ORDER BY created LIMIT 2").fetchall()
    with console_page(env, write={"agent"}) as page:
        writes = []
        page.on("request", lambda req: writes.append(req.url) if req.method == "POST" else None)
        content = page.locator("main")
        dialog = page.locator("dialog[open]")
        go(page, "tasks?category=monitor&stage=awaiting&offset=20")
        content.get_by_role("link", name=first["title"], exact=True).click()
        content.get_by_role("heading", name=first["title"], exact=True).wait_for()
        go(page, "tasks/job/" + second["id"])
        content.get_by_role("heading", name=second["title"], exact=True).wait_for()
        button(content, "修改").click()
        dialog.get_by_label("任务目标").fill("乙的草稿")
        button(dialog, "核对规则").click()
        button(dialog, "保存新版本").wait_for()
        page.go_back()
        content.get_by_role("heading", name=first["title"], exact=True).wait_for()
        assert dialog.count() == 0
        assert "乙的草稿" not in content.inner_text()
        assert writes == []

        # A different session edits the same job. Deliver a real query refresh
        # while the modal is open and then verify the original revision is sent.
        button(content, "修改").click()
        dialog.get_by_label("任务目标").fill("甲的草稿")
        button(dialog, "核对规则").click()
        store.control(first["id"], "edit", 1, changes={"title": "其他会话保存的内容"})
        path = "/agent/jobs/" + first["id"]
        with page.expect_response(lambda r: r.url.endswith(path) and r.request.method == "GET"):
            content.locator("header button").first.evaluate("b=>b.click()")
        content.get_by_text("其他会话保存的内容", exact=True).wait_for()
        with page.expect_response(lambda r: r.url.endswith(path) and r.request.method == "POST") as response:
            button(dialog, "保存新版本").click()
        assert response.value.status == 409
        assert response.value.request.post_data_json["version"] == 1
        dialog.get_by_text("甲的草稿", exact=True).wait_for()
        button(dialog, "返回修改").click()
        assert dialog.get_by_label("任务目标").input_value() == "甲的草稿"
        button(dialog.locator("header"), "关闭").click()
        button(content, "返回任务列表").click()
        content.get_by_label("任务类型").wait_for()
        assert content.get_by_label("任务类型").input_value() == "monitor"
        assert content.get_by_label("任务状态").input_value() == "awaiting"
        assert "offset=20" in page.url
        assert len(writes) == 1
        with closing(env.db.connect()) as c:
            assert (
                c.execute("SELECT title FROM agent_jobs WHERE id=?", (first["id"],)).fetchone()[0]
                == "其他会话保存的内容"
            )
            assert c.execute("SELECT version FROM agent_jobs WHERE id=?", (second["id"],)).fetchone()[0] == 1


def test_agent_goal_and_patrol_preserve_draft_identity(env):
    import time
    from packages.core import patrol
    from packages.core.agent_store import JobStore
    from packages.core.goal_store import Goals
    from packages.core.personal_delivery import install
    from test_admin_workspace import directory

    directory(env)
    install(env.s, env.db)
    store = JobStore(env.s, env.db)
    goals = Goals(env.s, env.db, store)
    now = int(time.time())
    spec = dict(
        condition="核实提醒日期",
        sources=[{"kind": "ddl", "target": ""}],
        links=[],
        normal_minutes=150,
        fast_minutes=25,
        starts=now - 170,
        ends=now + 86400 * 9 + 13,
    )
    created = {}
    for name in ("甲", "乙"):
        goal = goals.create(dict(spec, objective=name + "的目标"), "goal-" + name)
        created[name] = goal["id"]
        patrol.save(
            store, dict(title=name + "的巡查", mode="remind", schedule={"minutes": 45}), "patrol-" + name
        )
    with closing(env.db.connect()) as c:
        patrol_ids = dict(c.execute("SELECT title,id FROM agent_jobs WHERE kind='patrol'"))
    with console_page(env, write={"agent"}) as page:
        content = page.locator("main")
        dialog = page.locator("dialog[open]")
        posts = []
        page.on("request", lambda req: posts.append(req.post_data_json) if req.method == "POST" else None)
        for kind, first, second, title in (
            ("goals/", created["甲"], created["乙"], "的目标"),
            ("patrol/job/", patrol_ids["甲的巡查"], patrol_ids["乙的巡查"], "的巡查"),
        ):
            go(page, kind + first)
            content.get_by_text("甲" + title).first.wait_for()
            go(page, kind + second)
            content.get_by_text("乙" + title).first.wait_for()
            button(content, "修改").click()
            button(dialog, "预览规则").click()
            button(dialog, "返回修改").wait_for()
            if kind == "goals/":
                assert posts[-1]["spec"] == dict(spec, objective="乙的目标")
            else:
                assert posts[-1]["spec"]["schedule"]["minutes"] == 45
            page.go_back()
            content.get_by_text("甲" + title).first.wait_for()
            assert dialog.count() == 0
            assert "乙" + title not in content.inner_text()
        assert len(posts) == 2 and all(set(p) == {"spec"} for p in posts)
