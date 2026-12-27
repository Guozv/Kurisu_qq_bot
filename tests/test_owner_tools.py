import base64
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock
import time

import pytest

from apps.qqbot.personal import PersonalAgent
from apps.qqbot.router import Request
from packages.core import agent_public, owner_tools
from packages.core.personal_tools import PersonalTools
from scripts import sandbox_host
from test_admin_management import ORIGIN, env as env, client, login


BASE = "/api/workspace/agent/tools"


@pytest.fixture
def agent(env):
    env.s.chatgpt_chat_enabled = True
    app = PersonalAgent(env.router)
    env.router.chat.personal = env.router.personal = app
    env.router.chat.gpt_llm = SimpleNamespace(configured=True, complete_message=AsyncMock())
    env.router.chat.backends.set_private("gpt")
    return app


def msg(text):
    return Request(800, 900, "private", 900, text, message_id=33)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("查一下 https://github.com/demo/example 的 PR", "read_public_github"),
        ("搜索 Qwen 相关论文", "find_public_papers"),
        ("用 Python 数据分析并画图", "analyze_files"),
        ("机器人健康状态", "check_service_health"),
        ("读取动态网页 https://example.org/", "read_dynamic_page"),
        ("你上次说话好可爱", None),
        ("不要联网，查询 github demo/repo", None),
        ("动态网页 https://example.org/a?token=hidden", None),
        ("教教我如何画图", None),
    ],
)
def test_registry_scoped_to_current_message(agent, text, expected):
    req = msg(text)
    tool = owner_tools.OwnerTools(agent, req, None)
    assert tool.names == ({expected} if expected else set())
    req.kind = "group"
    assert not owner_tools.OwnerTools(agent, req, None).specs
    req.kind = "private"
    req.user_id = 123
    assert not owner_tools.OwnerTools(agent, req, None).specs


async def test_github_is_read_only_and_not_model_directed(agent, monkeypatch):
    fn = AsyncMock(return_value={"records": []})
    monkeypatch.setattr(agent_public, "github", fn)
    req = msg("看看 GitHub a/b 的最新提交")
    tool = PersonalTools(agent, req, None)
    assert not (await tool.call("read_public_github", {"url": "https://example.org"}, "1"))["ok"]
    assert fn.await_count == 0
    tool = PersonalTools(agent, req, None)
    assert (await tool.call("read_public_github", {}, "2"))["ok"]
    assert not (await tool.call("read_public_github", {}, "3"))["ok"]
    assert fn.await_count == 1 and fn.await_args.args[1][0].startswith(
        "https://api.github.com/repos/a/b/commits"
    )


async def test_scoped_revocation_before_and_after_fetch(agent, monkeypatch):
    req = msg("搜 Qwen 论文")

    async def fake(settings, query, check):
        assert query == "Qwen" and check()
        agent.db.set_state("features", "linkreader", False)
        assert not check()
        return {"text": "test-private-content"}

    monkeypatch.setattr(agent_public, "papers", fake)
    tools = owner_tools.OwnerTools(agent, req, None)
    result = await tools.call("find_public_papers", {}, "a")
    assert not result["ok"] and "test-private-content" not in str(result)
    assert not owner_tools.OwnerTools(agent, req, None).names


def response():
    return {"text": "完成", "files": [{"name": "结果.csv", "data": base64.b64encode(b"a,b\n1,2\n").decode()}]}


async def test_python_single_use_and_guarded_download(agent, env, monkeypatch):
    mock = AsyncMock(return_value=response())
    monkeypatch.setattr(sandbox_host, "request", mock)
    req = msg("用 Python 画图并导出 CSV")
    tool = PersonalTools(agent, req, None)
    payload = {"code": "print('synthetic')"}
    result = await tool.call("analyze_files", payload, "1")
    assert result["ok"] and result["data"]["files"] == ["结果.csv"]
    assert "https://admin.example/#global/agent/tools" in tool.extra.footer
    assert not (await PersonalTools(agent, req, None).call("analyze_files", payload, "2"))["ok"]
    mock.assert_awaited_once()
    async with client(env) as c:
        assert (await c.get(BASE)).status_code == 401
        headers = await login(c)
        data = (await c.get(BASE)).json()
        f = data["files"][0]
        assert f["name"] == "结果.csv" and f["expires"] - f["created"] == 86400
        assert "data" not in f
        url = BASE + "/files/" + f["id"]
        raw = await c.get(url)
        assert raw.content == b"a,b\n1,2\n" and raw.headers["content-disposition"].startswith("attachment")
        async with client(env) as guest:
            assert (await guest.get(url)).status_code == 401
        assert (
            await c.post(url + "/delete", json={"confirm": True}, headers={"Origin": ORIGIN})
        ).status_code == 403
        env.s.owner_qq = 901
        assert (await c.get(url)).status_code == 403
        env.s.owner_qq = 900
        assert (await c.post(url + "/delete", json={"confirm": True}, headers=headers)).status_code == 200
        assert (await c.get(url)).status_code == 404


async def test_admin_revision_and_cancellation(agent, env, monkeypatch):
    tool = PersonalTools(agent, msg("用 Python 计算数据"), None)
    async with client(env) as c:
        headers = await login(c)

        async def fake(directory, code, files):
            settings = {"revision": 0, "key": "python", "enabled": False}
            assert (await c.post(BASE, json=settings)).status_code == 403
            assert (await c.post(BASE, json=settings, headers=headers)).status_code == 200
            assert (await c.post(BASE, json=settings, headers=headers)).status_code == 409
            return response()

        monkeypatch.setattr(sandbox_host, "request", fake)
        result = await tool.call("analyze_files", dict(code="print(8)"), "1")
        assert not result["ok"] and not (await c.get(BASE)).json()["files"]
        assert not owner_tools.enabled(env.s, env.db, "python")


async def test_only_explicit_document_bytes_and_expiry(agent, env, monkeypatch):
    document = dict(id=7, version=3, name="a.csv", size=3, expires=time.time() + 300)
    docs = SimpleNamespace(
        resolve=lambda request: [document],
        raw=lambda doc, version: ("a.csv", b"a\n1"),
        check=lambda c, items: True,
    )
    monkeypatch.setattr(agent.memory, "library", docs, raising=False)
    mock = AsyncMock(return_value=response())
    monkeypatch.setattr(sandbox_host, "request", mock)
    tool = owner_tools.OwnerTools(agent, msg("用 Python 分析文件 #7"), None)
    assert "/input/input1.csv" in str(tool.specs) and "a.csv" not in str(tool.specs)
    assert (await tool.call("analyze_files", dict(code="print(1)"), "1"))["ok"]
    assert mock.await_args.args[2] == {"input1.csv": b"a\n1"}
    with env.db.transaction() as db:
        assert db.execute("SELECT expires FROM owner_artifacts").fetchone()[0] == document["expires"]
        owner_tools.cleanup(db, document["expires"] + 1)
        assert not db.execute("SELECT * FROM owner_artifacts").fetchall()


async def test_source_deletion_invalidates_only_related_output(agent):
    with agent.db.transaction() as db:
        if db.execute("select count(*) from sqlite_master where name='private_documents'").fetchone()[0]:
            # Test a real document when the optional library is installed.
            existing = True
        else:
            db.execute("create table private_documents(id integer primary key,scope text,version integer)")
            db.execute("insert into private_documents values(1,'800:private:900',1)")
            existing = False
    owner_tools.install(agent.db)
    i = 1
    if existing:
        i = agent.memory.library.add("a.txt", b"hello world")["id"]
    with agent.db.transaction() as db:
        for k, source in (("a", [{"id": i, "version": 1}]), ("b", [])):
            db.execute(
                "INSERT INTO owner_artifacts VALUES(?,?,?,?,?,?,?)",
                (
                    k,
                    agent.memory.scope,
                    "demo.txt",
                    time.time(),
                    time.time() + 100,
                    owner_tools.packed(source),
                    b"A",
                ),
            )
        db.execute("delete from private_documents where id=?", (i,))
        assert [r[0] for r in db.execute("select id from owner_artifacts")] == ["b"]


async def test_model_replay_footer_and_no_external_tools(agent, monkeypatch):
    monkeypatch.setattr(sandbox_host, "request", AsyncMock(return_value=response()))
    llm = agent.router.chat.gpt_llm
    llm.complete_message.side_effect = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "sandbox",
                    "type": "function",
                    "function": {"name": "analyze_files", "arguments": '{"code":"print(1)"}'},
                }
            ],
        },
        {"role": "assistant", "content": "已生成。"},
    ]
    send = AsyncMock(return_value={"message_id": 123})
    result = await agent.route(msg("用 Python 画图并导出 CSV"), send)
    assert "结果.csv" in result.text and "/#global/agent/tools" in result.text
    assert llm.complete_message.await_count == 2
    for call in llm.complete_message.await_args_list:
        assert not call.kwargs["web_search"]
        assert "read_webpage" not in [x["function"]["name"] for x in call.kwargs.get("tools") or ()]
    assert sandbox_host.request.await_count == 1
    with closing(agent.db.connect()) as c:
        assert "print(1)" not in str([r[0] for r in c.execute("select messages from conversations")])


@pytest.mark.parametrize("width", [375, 1360])
def test_dashboard_private_download_and_switches(agent, env, width):
    from pathlib import Path
    from urllib.parse import urlsplit
    from test_admin_workspace import directory
    from test_admin_management import PASSWORD
    from fastapi.testclient import TestClient

    pw = pytest.importorskip("playwright.sync_api")
    directory(env)
    identifier = "abcdef" * 4
    with env.db.transaction() as c:
        c.execute(
            "INSERT INTO owner_artifacts VALUES(?,?,?,?,?,?,?)",
            (
                identifier,
                agent.memory.scope,
                "样本.csv",
                time.time(),
                time.time() + 800,
                "[]",
                b"example-content",
            ),
        )
    with TestClient(env.app, base_url=ORIGIN) as c, pw.sync_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium missing")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 850})
        page.set_default_timeout(6500)
        problems = []

        def respond(route):
            req = route.request
            url = urlsplit(req.url)
            assert url.hostname == "admin.example"
            response = c.request(
                req.method,
                url.path + "?" + url.query,
                content=req.post_data_buffer or b"",
                headers={k: v for k, v in req.headers.items() if k not in ("host", "content-length")},
            )
            if url.path.startswith(BASE) and not response.is_success:
                problems.append((url.path, response.status_code))
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.on("dialog", lambda d: d.accept())
        page.on("pageerror", lambda err: problems.append(str(err)))
        page.route("**/*", respond)
        page.goto(ORIGIN + "/#global/agent/tools")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        main = page.locator(".agent-section")
        panel = main.get_by_role("switch", name="离线 Python 分析")
        pw.expect(panel).to_have_attribute("aria-checked", "true")
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        panel.click()
        pw.expect(panel).to_have_attribute("aria-checked", "false")
        pw.expect(main).to_contain_text("样本.csv")
        with page.expect_download() as event:
            main.get_by_role("button", name="下载", exact=True).click()
        assert event.value.suggested_filename == "样本.csv"
        assert event.value.path().read_bytes() == b"example-content"
        main.get_by_role("button", name="删除", exact=True).click()
        pw.expect(main).not_to_contain_text("样本.csv")
        assert not problems
        browser.close()


@pytest.mark.parametrize(
    "text",
    [
        "不准分析文件 #1",
        "别帮我画图",
        "请勿运行 Python 计算",
        "不允许使用沙箱",
        "假如我要用 Python 分析文件 #1",
        "解释这段 Python 画图的代码",
        "不要画图",
        "不想用 Python 计算数据",
        "不用你做图",
        "这个人说要画图是什么意思？",
    ],
)
def test_no_compute_for_negation_or_discussion(text):
    assert owner_tools._subject(text) is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("attachments", (object(),)),
        ("document_files", (object(),)),
        ("share_cards", (object(),)),
        ("forward_ids", ("f",)),
        ("has_quoted_share_card", True),
        ("reply_message_id", 123),
        ("quoted_text", "input"),
    ],
)
def test_unresolved_file_is_not_permission_to_compute(agent, field, value):
    req = msg("用 Python 画图")
    setattr(req, field, value)
    assert not owner_tools.OwnerTools(agent, req, None).specs
    assert owner_tools._subject("不要联网，用 Python 分析文件 #1") == ("python", None)
