"""Synthetic owner project screens. Browser traffic stays inside the local ASGI application."""

from pathlib import Path
import time
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from packages.core import mail_queue, personal_delivery
from packages.core.agent_store import JobStore
from packages.core.private_memory import PrivateMemory
from test_admin_management import ORIGIN, PASSWORD, client, env as env, login
from test_admin_workspace import directory

BASE = "/api/workspace/agent/projects"


def seed(env):
    directory(env)
    personal_delivery.install(env.s, env.db)
    memory = PrivateMemory(env.s, env.db)
    main = memory.project("create", name="计算设备")
    other = memory.project("create", name="便携设备")
    memory.project("switch", project=main)
    memory.project("propose", name="新建草稿", keywords=["参数"])
    memory.record("create", text="主机的显卡是4090", project=main)
    memory.record("create", text="主机的显卡是4080", project=main)
    memory.record("create", text="优先准备本地资料", project=main)
    memory.library.add("硬件整理.md", b"invisible-attachment", project=main)
    memory.record("create", text="笔记本的显卡是4060", project=other)
    memory.library.add("另一份笔记.md", b"outside", project=other)
    store = JobStore(env.s, env.db)
    store.create(
        {"kind": "research", "title": "本机报告", "query": "公开主题"},
        epoch=memory.epoch(),
        mid="a",
        project=main,
    )
    job = store.claim()
    store.checkpoint(job, "report", {"snippet": "hidden step"})
    store.finish(job, {"summary": "公开内容", "body": "仅详情可见", "sources": []})
    store.create(
        {"kind": "watch", "title": "跟踪动态", "url": "https://example.org/demo"},
        epoch=memory.epoch(),
        mid="b",
        project=main,
    )
    with env.db.transaction() as c:
        now = time.time()
        personal_delivery.put(c, "features", "gmail", True)
        mail = mail_queue.capture(
            c, env.s, "account1", "abc", "test@example.org", "邮件主题", now, "hidden body"
        )
        c.execute(
            "INSERT INTO personal_mail_drafts(id,mail,title,due,status) VALUES (?,?,?,?,'pending')",
            ("synthetic", mail, "样例提醒", now + 86400),
        )
    return memory, main, other


async def test_projects_are_private_and_read_only(env):
    async with client(env) as http:
        for path in (BASE, BASE + "/attention"):
            assert (await http.get(path)).status_code == 401
        await login(http)
        memory, main, other = seed(env)
        first = await http.get(BASE)
        assert first.status_code == 200, first.text
        view = first.json()
        assert view["selected"] == view["current"] == main
        assert [view[k]["total"] for k in ("jobs", "reports", "files", "entities", "memories")] == [
            2,
            1,
            1,
            1,
            1,
        ]
        assert view["entities"]["items"][0]["value"] == "4090"
        for word in (
            "4080",
            "4060",
            "另一份笔记",
            "invisible-attachment",
            "hidden step",
            "仅详情可见",
            "hidden body",
        ):
            assert word not in first.text
        second = (await http.get(BASE + "?project=" + str(other))).json()
        assert second["selected"] == other and second["current"] == main
        assert second["entities"]["items"][0]["value"] == "4060"
        assert (await http.get(BASE + "?project=-1")).status_code == 422
        assert (await http.get(BASE + "?project=12345")).status_code == 404
        with env.db.transaction() as c:
            c.execute("UPDATE private_projects SET scope='other' WHERE id=?", (other,))
            c.execute("UPDATE agent_jobs SET owner=999")
            c.execute("UPDATE agent_reports SET bot=999")
            c.execute("UPDATE private_documents SET expires=1")
            c.execute("UPDATE private_memories SET expires=1")
        assert (await http.get(BASE + "?project=" + str(other))).status_code == 404
        first = await http.get(BASE)
        assert "便携设备" not in first.text
        assert not any(first.json()[k]["total"] for k in ("jobs", "reports", "files", "entities", "memories"))
        assert (await http.get(BASE + "/attention")).json()["total"] == 2
        with env.db.transaction() as c:
            personal_delivery.put(c, "personal_delivery", "active", {"owner": 123, "bot": env.s.bot_qq})
        for path in (BASE, BASE + "/attention"):
            assert (await http.get(path)).status_code == 403


async def test_pending_conflicts_old_rules_and_mail_authorization(env):
    memory, main, _ = seed(env)
    async with client(env) as http:
        await login(http)
        path = BASE + "/attention"
        data = await http.get(path)
        assert "hidden body" not in data.text
        page = data.json()
        assert page["total"] == 4
        assert "4090" in page["records"]["items"][0]["previous"]
        assert "4080" in page["records"]["items"][0]["text"]
        assert page["drafts"]["items"][0]["title"] == "样例提醒"
        assert not page["approvals"]["items"][0]["expired"]
        with env.db.transaction() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS personal_draft_evidence(
                       draft TEXT PRIMARY KEY,project TEXT NOT NULL,begin INTEGER,stop INTEGER,old_due REAL)""")
            c.execute("INSERT INTO personal_draft_evidence VALUES('synthetic','审稿',0,10,1234)")
        draft = (await http.get(path)).json()["drafts"]["items"][0]
        assert draft["project"] == "审稿" and draft["old_due"] == 1234
        for i in range(9):
            memory.record("create", project=main, text=f"资料记录 {i}")
        assert len((await http.get(BASE)).json()["memories"]["items"]) == 8
        assert len((await http.get(BASE + "?offset=8")).json()["memories"]["items"]) == 2
        with env.db.transaction() as c:
            c.execute("UPDATE agent_jobs SET updated=1 WHERE state='awaiting'")
            personal_delivery.put(c, "features", "gmail", False)
        page = (await http.get(path)).json()
        assert page["approvals"]["items"][0]["expired"]
        assert not page["drafts"]["total"]
        with env.db.transaction() as c:
            personal_delivery.put(c, "features", "gmail", True)
            personal_delivery.put(
                c, "personal_mailbox", env.s.owner_qq, {"bot": env.s.bot_qq, "account": "another"}
            )
        assert (await http.get(path)).json()["drafts"]["total"] == 0
        memory.project("archive", project=main, version=1)
        assert (await http.get(path)).json()["records"]["total"] == 0
        assert (await http.get(BASE)).json()["selected"] == 0


@pytest.mark.parametrize("width", [375, 1360])
def test_owner_project_workspace_browser(env, width):
    pw = pytest.importorskip("playwright.sync_api")
    expect = pw.expect
    _, main, other = seed(env)
    errors = []
    with TestClient(env.app, base_url=ORIGIN) as local, pw.sync_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium is not installed")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 840})
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("dialog", lambda d: d.accept())
        page.set_default_timeout(5000)

        def respond(route):
            req = route.request
            path = urlsplit(req.url)
            assert path.hostname == "admin.example"
            headers = {k: v for k, v in req.headers.items() if k.lower() not in {"host", "content-length"}}
            res = local.request(
                req.method, path.path + "?" + path.query, content=req.post_data_buffer or b"", headers=headers
            )
            if path.path.startswith("/api/workspace/agent/") and not res.is_success:
                errors.append((path.path, res.status_code, res.text))
            route.fulfill(status=res.status_code, headers=dict(res.headers), body=res.content)

        page.route("**/*", respond)
        page.goto(ORIGIN + "/#global/projects")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        root = page.locator("#workspace-content")

        def button(name):
            return root.get_by_role("button", name=name, exact=True)

        def go(name):
            root.get_by_role("link", name=name, exact=True).click()

        expect(root).to_contain_text("跟踪动态")
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        go("研究报告 · 1")
        button("阅读报告").click()
        expect(page.locator("dialog")).to_contain_text("仅详情可见")
        page.keyboard.press("Escape")
        go("文件 · 1")
        expect(root).to_contain_text("硬件整理.md")
        go("人物与设备 · 1")
        expect(root).to_contain_text("4090")
        go("其他记忆 · 1")
        expect(root).to_contain_text("优先准备本地资料")
        page.get_by_label("正在浏览").select_option(str(other))
        expect(root).to_contain_text("便携设备 · 其他记忆")
        go("人物与设备 · 1")
        expect(root).to_contain_text("4060")
        expect(root).not_to_contain_text("4090")
        button("切换私聊项目").click()
        expect(root).to_contain_text("私聊当前项目 · 便携设备")
        go("需要我处理")
        expect(root).to_contain_text("需要我处理 · 4")
        expect(root).to_contain_text("当前记录 · 主机的显卡是4090")
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        for name, count in (("批准规则", 3), ("采用记忆", 2), ("采纳项目", 1), ("忽略草稿", 0)):
            button(name).click()
            expect(root).to_contain_text("需要我处理 · " + str(count))
        go("查看项目工作区")
        page.get_by_label("正在浏览").select_option(str(main))
        expect(root).to_contain_text("计算设备 · 文件")
        go("人物与设备 · 1")
        expect(root).to_contain_text("4080")
        expect(root).not_to_contain_text("4090")
        assert not errors, errors
        browser.close()
