"""Use real ASGI auth and Chromium with an isolated owner, a synthetic workflow and a local PDF."""

import asyncio
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
import pytest
from pypdf import PdfReader

from apps.qqbot.document_chat import answer
from packages.core import agent_mode
from test_admin_management import ORIGIN, PASSWORD, env as env
from test_admin_workspace import directory
from test_private_documents import req
from test_private_qq_file import paged_pdf
from test_workflow import agent as agent, claim, fake_gh, reply, scripted, select, start


async def _seed(agent, monkeypatch):
    github = fake_gh(monkeypatch)
    gpt = scripted(agent, [select("github_1"), reply(claims=[claim()]), reply(accepted=[1])])
    job = await start(agent)
    await agent.run(job)
    assert agent.store.get(job["id"])["state"] == "done"
    github.assert_awaited_once()
    assert gpt.await_count == 3
    library = agent.memory.library
    source = library.add("测试手册.pdf", paged_pdf(5), reply=99)
    assert await library.tick()
    result = await answer(agent.router, req("只保留第2至3页", reply_message_id=99))
    assert "校验 2 页" in result
    with closing(agent.db.connect()) as c:
        aid = c.execute("SELECT artifact FROM owner_pdf_exports").fetchone()[0]
    return job["id"], source, aid


@pytest.mark.parametrize("width", [375, 1360])
def test_workflow_console(env, agent, monkeypatch, width):
    pw = pytest.importorskip("playwright.sync_api")
    directory(env)
    job, source, aid = asyncio.run(_seed(agent, monkeypatch))
    api = "/api/workspace/agent/"
    download_url = api + "tools/files/" + aid
    errors = []
    with TestClient(env.app, base_url=ORIGIN) as client, pw.sync_playwright() as p:
        for path in [api + "tools", api + "jobs/" + job, download_url]:
            assert client.get(path).status_code == 401
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium not installed")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 840}, accept_downloads=True)
        page.set_default_timeout(5500)
        page.on("pageerror", lambda exc: errors.append(str(exc)))

        def bridge(route):
            request = route.request
            url = urlsplit(request.url)
            assert url.hostname == "admin.example"
            headers = {
                k: v for k, v in request.headers.items() if k.lower() not in {"content-length", "host"}
            }
            r = client.request(
                request.method,
                url.path + "?" + url.query,
                content=request.post_data_buffer or b"",
                headers=headers,
            )
            if url.path.startswith(api) and not r.is_success:
                errors.append((url.path, r.status_code))
            route.fulfill(status=r.status_code, headers=dict(r.headers), body=r.content)

        def fits():
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert page.evaluate(
                "Array.from(document.querySelectorAll('dialog[open]')).every(d=>d.scrollWidth<=d.clientWidth)"
            )

        page.route("**/*", bridge)
        page.goto(ORIGIN + "/#groups")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        page.locator(".group-card").first.wait_for()
        change = api + "tools/execution"
        assert client.post(change, json={"enabled": False, "revision": 0}).status_code == 403
        page.evaluate("location.hash='#global/agent/jobs'")
        job_row = page.locator(".agent-section article").filter(has_text="多步委托")
        pw.expect(job_row).to_contain_text("已完成")
        job_row.get_by_role("button", name="查看步骤", exact=True).click()
        dialog = page.locator("dialog[open]")
        for caption in (
            "查询 GitHub octo/demo 并分析",
            "授权工具 · 公开 GitHub",
            "验收要求 · 取得指定范围内的原始依据",
            "GPT 请求预算 · 每轮 12 次",
            "最近执行轮 GPT 请求 3 次",
            "GPT 规划",
            "GPT 形成结论",
            "GPT 独立复核",
            "核验结果",
            claim()["quote"],
        ):
            pw.expect(dialog).to_contain_text(caption)
        fits()
        dialog.get_by_role("button", name="符合要求", exact=True).click()
        pw.expect(dialog).to_contain_text("已记录 · 符合要求")
        dialog.get_by_role("button", name="关闭", exact=True).click()
        page.get_by_role("button", name="查看核验", exact=True).click()
        pw.expect(dialog).to_contain_text("原始页码 2–3")
        pw.expect(dialog).to_contain_text("复制并重新打开 PDF")
        dialog.get_by_role("button", name="有遗漏", exact=True).click()
        pw.expect(dialog).to_contain_text("已记录 · 有遗漏")
        dialog.get_by_role("button", name="撤销评价", exact=True).click()
        pw.expect(dialog).to_contain_text("已撤销评价")
        fits()
        dialog.get_by_role("button", name="关闭", exact=True).click()
        metric = client.get(api + "metrics?days=7").json()["execution"]
        assert metric["feedback"] == {"ok": 1} and metric["plans"] == 1 and metric["checks"] == 1
        page.get_by_role("navigation", name="个人助手栏目").get_by_role("link", name="工具与权限").click()
        output = page.locator("article").filter(has_text="测试手册-摘选2页.pdf")
        pw.expect(output).to_contain_text("2 页 · 等待投递")
        fits()
        with page.expect_download() as transfer:
            output.get_by_role("button", name="下载", exact=True).click()
        exported = transfer.value
        assert exported.suggested_filename == "测试手册-摘选2页.pdf"
        assert [p.extract_text().strip() for p in PdfReader(exported.path()).pages] == ["Page2", "Page3"]
        option = page.get_by_role("switch", name="GPT 规划与多步执行")
        pw.expect(option).to_be_checked()
        for value in (False, True):
            option.click()
            pw.expect(option).to_have_attribute("aria-checked", str(value).lower())
            assert agent_mode.enabled(env.s, env.db) is value
        agent.memory.library.change(source["id"], source["version"], "delete")
        assert client.get(download_url).status_code == 404
        page.get_by_role("button", name="刷新工具状态").click()
        pw.expect(output).to_have_count(0)
        fits()
        assert not errors
        browser.close()
