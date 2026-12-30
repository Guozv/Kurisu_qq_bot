"""Owner reliability controls. All data, requests and model outcomes are synthetic."""

from pathlib import Path
import time
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from packages.core import file_continuation, workflow_state
from packages.core.agent_metrics import measure
from test_admin_management import env as env, ORIGIN, PASSWORD, client, login
from test_admin_workspace import directory
from test_workflow import agent as agent

BASE = "/api/workspace/agent/"
SETTINGS = BASE + "reliability"
CHOOSE = BASE + "continuation"


def awaiting(agent):
    lib = agent.memory.library
    items = [lib.add(f"test_{n}.txt", b"private file body") for n in range(3)]
    files = [{"id": row["id"], "version": row["version"]} for row in items]
    now = time.time()
    with agent.db.transaction() as c:
        c.execute("UPDATE private_documents SET status='ready'")
        file_continuation._offer(
            c,
            agent.settings,
            mids=[101],
            started=now - 1,
            now=now,
            body="请补充成绩单。",
            question="内部示例数据与课程建议",
            primary=dict(kind="document", **files[0]),
            project=0,
            facts=[],
        )
        (task,) = file_continuation._rows(c, lib.scope)
        task.update(state="ambiguous", uploads=files[1:])
        file_continuation._save(c, lib.scope, task)
        return task["token"]


def paused(agent):
    task = workflow_state.TaskPlan(
        "核对两份资料",
        "示例核对任务",
        [workflow_state.Grant("document", "读取选定资料")],
        ["核对数字"],
        0,
        time.time() + 600,
        0,
    )
    agent.store.create(None, epoch=0, mid="test-queued", plan=task)
    job = agent.store.claim()
    with agent.db.transaction() as c:
        c.execute("UPDATE agent_jobs SET state='paused', reason='uncertain' WHERE id=?", (job["id"],))
        c.execute(
            "INSERT INTO agent_run_usage VALUES(?,?,?,?,?)", (*agent.store.scope, job["id"], job["run"], 2)
        )
    return job


async def test_controls_own_scope_and_configured_proxy_only(env, agent, monkeypatch):
    async with client(env) as c:
        assert (await c.get(SETTINGS)).status_code == 401
        h = await login(c)
        assert (await c.post(SETTINGS, json={})).status_code == 403
        response = (await c.get(SETTINGS)).json()
        assert response["settings"] == dict(
            revision=0, backup=False, connection=True, continuation=True, recovery=True
        )
        assert response["proxy_configured"] is False
        changes = dict(key="backup", value=True, revision=0)
        assert (await c.post(SETTINGS, headers=h, json=changes)).status_code == 400
        for patch in ({"key": "extra"}, {"value": "on"}, {"revision": False}, {"url": "forbidden"}):
            assert (await c.post(SETTINGS, headers=h, json=changes | patch)).status_code >= 400
        monkeypatch.setitem(
            env.s.__dict__,
            "private_gpt_proxy",
            SecretStr("https://" + "hidden-user:private-token@hidden.example:443"),
        )
        assert (await c.post(SETTINGS, headers=h, json=changes)).status_code == 200
        assert (await c.post(SETTINGS, headers=h, json=changes)).status_code == 409
        info = await c.get(SETTINGS)
        assert info.json()["proxy_configured"] is True and info.json()["settings"]["backup"] is True
        assert not any(x in info.text for x in ("hidden-user", "private-token", "hidden.example", "https://"))
        assert (
            await c.post(SETTINGS, headers=h, json=dict(key="connection", value=False, revision=1))
        ).is_success
        assert (await c.get(SETTINGS)).json()["settings"]["backup"] is False
        env.s.owner_qq = 901
        assert (await c.get(SETTINGS)).status_code == 403
        assert (await c.post(SETTINGS, headers=h, json=changes)).status_code == 403


@pytest.mark.parametrize("action", ["choose", "dismiss", "off"])
async def test_continuation_choices_and_expiry(env, agent, action):
    token = awaiting(agent)
    async with client(env) as c:
        h = await login(c)
        result = await c.get(SETTINGS)
        pending = result.json()["continuation"]
        assert "内部示例数据" not in result.text and "private file body" not in result.text
        assert pending["state"] == "ambiguous" and pending["candidates"] == [2, 3]
        assert pending["token"] == token
        data = dict(action="choose", token=token, id=3)
        assert (await c.post(CHOOSE, json=data)).status_code == 403
        for different in (dict(id=1), dict(token="0" * 24), dict(id=True), dict(extra=True)):
            assert (await c.post(CHOOSE, headers=h, json=data | different)).status_code >= 400
        if action == "off":
            assert (
                await c.post(SETTINGS, headers=h, json=dict(key="continuation", value=False, revision=0))
            ).is_success
        else:
            sent = data if action == "choose" else dict(action="dismiss", token=token)
            assert (await c.post(CHOOSE, headers=h, json=sent)).is_success
        assert (await c.get(SETTINGS)).json()["continuation"]["state"] == (
            "processing" if action == "choose" else "idle"
        )
        assert (await c.post(CHOOSE, headers=h, json=data)).status_code == 409


async def test_recover_requires_explicit_confirmation_of_unknown_request(env, agent):
    job = paused(agent)
    async with client(env) as c:
        h = await login(c)
        assert (await c.get(SETTINGS)).json()["recovering"] == 1
        result = (await c.get(BASE + "overview?view=recovery")).json()
        (entry,) = result["items"]
        assert entry["recovery"] == "uncertain" and entry["id"] == job["id"]
        path = BASE + "jobs/" + job["id"]
        data = dict(action="resume", version=entry["version"])
        assert (await c.post(path, headers=h, json=data)).status_code == 409
        assert (await c.post(path, headers=h, json=data | dict(confirmed_unknown=True))).is_success
        assert (await c.get(SETTINGS)).json()["recovering"] == 0


def test_agent_recovery_controls_mobile(env, agent, monkeypatch):
    pw = pytest.importorskip("playwright.sync_api")
    directory(env)
    awaiting(agent)
    paused(agent)
    with agent.metrics.track("direct"):
        measure("connect_retry", 0)
        measure("gpt", 24, first_ms=8, outcome="failed")
        measure("gpt", 51, first_ms=16, outcome="ok")
    original = workflow_state.detail

    def detail(*args):
        result = original(*args)
        result["reading"] = dict(
            files=["副本 · 页面.pdf", "文件 #2 · 示例.pdf"], delivery=dict(progress="sent", final="uncertain")
        )
        return result

    monkeypatch.setattr(workflow_state, "detail", detail)
    with TestClient(env.app, base_url=ORIGIN) as api, pw.sync_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium not installed")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport=dict(width=375, height=850))
        page.set_default_timeout(5500)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))

        def bridge(route):
            req = route.request
            url = urlsplit(req.url)
            assert url.hostname == "admin.example"
            headers = {k: v for k, v in req.headers.items() if k.lower() not in {"host", "content-length"}}
            response = api.request(
                req.method, url.path + "?" + url.query, content=req.post_data_buffer, headers=headers
            )
            if url.path.startswith(BASE) and not response.is_success:
                errors.append((url.path, response.status_code))
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route("**/*", bridge)
        page.goto(ORIGIN + "/#groups")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        page.locator(".group-card").first.wait_for()
        page.evaluate("location.hash='#global/agent/jobs'")
        root = page.locator(".agent-section")

        def button(label):
            return root.get_by_role("button", name=label, exact=True)

        backup = root.get_by_role("switch", name="备用出口")
        pw.expect(backup).to_be_disabled()
        switch = root.get_by_role("switch", name="断网后自动恢复")
        switch.click()
        pw.expect(switch).not_to_be_checked()
        button("使用文件 #3").click()
        pw.expect(root).to_contain_text("正在核对资料")
        button("待恢复 · 1").click()
        button("查看全部任务").wait_for()
        button("查看步骤").click()
        dialog = page.locator("dialog[open]")
        for caption in (
            "本轮剩余 10 次",
            "关联资料",
            "文件 #2 · 示例.pdf",
            "阶段性通知",
            "QQ 已确认",
            "最终结果",
            "请核对 QQ",
        ):
            pw.expect(dialog).to_contain_text(caption)
        assert page.evaluate(
            "document.documentElement.scrollWidth<=innerWidth&&document.querySelector('dialog[open]').scrollWidth<=document.querySelector('dialog[open]').clientWidth"
        )
        dialog.get_by_role("button", name="关闭", exact=True).click()
        page.once("dialog", lambda dialog: dialog.accept())
        button("恢复").click()
        pw.expect(root).to_contain_text("没有等待恢复的任务")
        root.get_by_role("link", name="GPT 连接健康").click()
        for label in ("请求成功率", "100%", "1 / 1", "握手重试", "16 ms"):
            pw.expect(root).to_contain_text(label)
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        browser.close()
        assert not errors


async def test_model_resume_does_not_repeat_unconfirmed_qq_delivery(env, agent):
    from packages.core.personal_delivery import package

    job = paused(agent)
    with env.db.transaction() as c:
        token = package(
            env.s,
            env.db,
            c,
            key="test-unconfirmed",
            kind="workflow",
            source=job["id"],
            title="核对",
            summary="",
            version=job["version"],
        )
        c.execute("UPDATE outbox SET status='uncertain' WHERE body=?", (token,))
    async with client(env) as c:
        h = await login(c)
        result = await c.post(
            BASE + "jobs/" + job["id"],
            headers=h,
            json={
                "action": "resume",
                "version": job["version"],
                "confirmed_unknown": True,
            },
        )
        assert result.status_code == 409 and "投递记录" in result.text
        assert agent.store.get(job["id"])["state"] == "paused"
