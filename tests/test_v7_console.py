"""Work outline controls are authenticated, versioned and scoped to the owner."""

import time

import pytest

from packages.agent import work
from packages.core import agent_mode
from test_admin_management import env as env, client, login
from test_agent_engine import agent as agent
from test_console_ui import console_page
from test_console_agent import go, button, fit

PATH = "/api/workspace/agent/work"


def seed(agent):
    app = agent
    app.db.set_state(agent_mode.AUTONOMOUS_NS, app.memory.scope, dict(enabled=True, revision=1))
    with app.db.transaction() as c:
        grant = work._stamp(c, app, 0)
    assert grant
    row = dict(
        id="abcdefabcdef",
        version=1,
        title="选课方案核对",
        checks=["培养方案", "学分核对", "排课时间"],
        verified=[1, 2, 3],
        grant=grant,
        at=time.time(),
        files=[],
        previous=[],
        edges=[dict(step=2, after=[1])],
        stats=dict(requests=4, calls=5, reviews=1),
        proofs={"1": {"tool": "read_file", "checked_at": time.time(), "secret": "隐藏内容"}},
    )
    app.db.set_state(work.NS, app.memory.scope, [row])
    return row


async def test_work_api_version_scope_and_csrf(env, agent):
    row = seed(agent)
    payload = dict(id=row["id"], version=1, confirmed=True, action="redo", step=1)
    async with client(env) as c:
        assert (await c.get(PATH)).status_code in (401, 403)
        headers = await login(c)
        data = (await c.get(PATH)).json()
        assert "隐藏内容" not in str(data) and data["items"][0]["verified"] == 3
        assert (await c.post(PATH, json=payload)).status_code == 403
        assert (await c.post(PATH, json=payload, headers=headers)).status_code == 200
        assert (await c.post(PATH, json=payload, headers=headers)).status_code == 409
        assert (await c.get(PATH)).json()["items"][0]["verified"] == 1
        agent.db.set_state(agent_mode.AUTONOMOUS_NS, agent.memory.scope, dict(enabled=False, revision=2))
        assert not (await c.get(PATH)).json()["items"]


@pytest.mark.parametrize("width", [375, 1360])
def test_progress_ui_and_pause(env, agent, width):
    seed(agent)
    with console_page(env, width, write=True) as page:
        go(page, "tasks/work")
        page.get_by_text("选课方案核对", exact=True).wait_for()
        fit(page)
        assert "隐藏内容" not in page.locator("main").inner_text()
        page.on("dialog", lambda dialog: dialog.accept())
        button(page, "暂停接续").click()
        button(page, "恢复接续").wait_for()
        button(page, "恢复接续").click()
        button(page, "暂停接续").wait_for()
        button(page, "重查此项").first.click()
        page.get_by_text("1 / 3 已核验", exact=True).wait_for()
        fit(page)


async def test_attach_verified_document_requires_exact_project_and_revision(env, agent):
    from test_workflow_private import document

    row = seed(agent)
    doc = await document(agent, "课程说明.txt", b"synthetic course material")
    other = agent.memory.project("create", name="另一个项目")
    extra = await document(agent, "extra.txt", b"other", project=other)
    payload = dict(
        id=row["id"], version=1, confirmed=True, action="attach", file=doc["id"], file_version=doc["version"]
    )
    async with client(env) as c:
        headers = await login(c)
        for update in (dict(file_version=999), dict(file=extra["id"], file_version=extra["version"])):
            assert (await c.post(PATH, json={**payload, **update}, headers=headers)).status_code == 409
        assert (await c.post(PATH, json=payload, headers=headers)).status_code == 200
        data = (await c.get(PATH)).json()["items"][0]
        assert data["files"] == 1 and data["version"] == 2 and "synthetic course material" not in str(data)
        assert (await c.post(PATH, json=payload, headers=headers)).status_code == 409
