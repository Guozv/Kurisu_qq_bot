"""Only synthetic attachments; no QQ sends, external network or production files."""

from __future__ import annotations

import base64
from contextlib import closing
import io
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from apps.qqbot.document_chat import answer
from apps.qqbot.personal import PersonalAgent
from apps.qqbot.router import Request
from packages.core.document_text import ExtractionError, parse, relevant
from packages.core.private_memory import PrivateMemory
from packages.core.profile_memory import ProfileError
from packages.core.semantic_memory import SemanticMemory
from packages.core.group_memory_store import GroupMemoryStore
from test_admin_management import ORIGIN, PASSWORD, client, login, env as env
from test_admin_workspace import directory

API = "/api/workspace/agent/documents"


def req(text="", mid=84, **kwargs):
    return Request(800, 900, "private", 900, text, message_id=mid, **kwargs)


def archive(paths):
    buf = io.BytesIO()
    with ZipFile(buf, "w") as z:
        for name, body in paths.items():
            z.writestr(name, body)
    return buf.getvalue()


@pytest.mark.parametrize(
    ("ext", "content", "expected"),
    [
        ("docx", {"word/document.xml": "<doc><p><t>标题和表格内容</t></p></doc>"}, "标题和表格内容"),
        ("pptx", {"ppt/slides/slide3.xml": "<s><p><t>课件内容</t></p></s>"}, "第 3 张幻灯片"),
        (
            "xlsx",
            {
                "xl/workbook.xml": '<workbook xmlns:r="rel"><sheets><sheet name="统计" r:id="R1"/></sheets></workbook>',
                "xl/_rels/workbook.xml.rels": '<rels><r Id="R1" Target="worksheets/sheet1.xml"/></rels>',
                "xl/worksheets/sheet1.xml": '<sheet><row r="3"><c t="s" r="C3"><v>0</v></c><c r="D3"><f>DO_NOT_EXECUTE()</f><v>14</v></c></row></sheet>',
                "xl/sharedStrings.xml": "<r><si><t>表格行</t></si></r>",
            },
            "统计 第 3 行",
        ),
        ("csv", "item,price\n测试,14", "第 2 行"),
        ("py", "def setup():\n    raise RuntimeError('never execute')", "def setup"),
        ("md", "## 软件需求\nFirefox", "软件需求"),
    ],
)
async def test_parser(ext, content, expected):
    body = archive(content) if isinstance(content, dict) else content.encode()
    doc = await parse(ext, body)
    assert expected in str(doc) and "DO_NOT_EXECUTE" not in str(doc)


async def test_bad_office_and_type_rejected():
    for files in [
        {"word/document.xml": "<!DOCTYPE a><a/>"},
        {"word/document.xml": "<doc/>", "word/vbaProject.bin": "bad"},
    ]:
        with pytest.raises(ExtractionError):
            await parse("docx", archive(files))
    for ext, data in [("exe", b"abc"), ("zip", b"zip"), ("pdf", b"not PDF"), ("txt", b"\0\0\0")]:
        with pytest.raises(ExtractionError):
            await parse(ext, data)


def test_passages_preserve_page_and_search_middle():
    article = "\n".join(
        [f"第 {k} 页\n" + ("张量分块约定" if k == 4 else "配色指南") * 220 for k in range(1, 14)]
    )
    excerpt = relevant(article, "张量分块", limit=1000)
    assert len(excerpt) <= 1000 and "第 4 页" in excerpt and "张量分块" in excerpt


async def test_file_lifetime_isolation_and_index(env):
    now = [300.0]
    memory = PrivateMemory(env.s, env.db, clock=lambda: now[0])
    p = memory.project("create", name="论文")
    t = memory.project("create", name="笔记")
    library = memory.library
    row = library.add(
        "测试文档.md", "## 微分方法\n粒子群优化测试".encode(), project=p, source="abc", reply=555
    )
    assert library.add("另一份.md", b"xyz", source="abc")["id"] == row["id"]
    assert row["expires"] == now[0] + 86400
    assert library.resolve(req("如何实现", reply_message_id=555))[0]["id"] == row["id"]
    assert library.resolve(Request(800, 900, "group", 101, "文件 #1")) == []
    assert not library.resolve(Request(800, 201, "private", 201, "文件 #1"))
    assert await library.tick()
    assert library.list(p)["items"][0]["status"] == "ready"
    data = await library.search("优化方法", p)
    assert data and "粒子群" in data[0]["body"]
    assert not await library.search("优化方法", t)
    with pytest.raises(ProfileError):
        PrivateMemory(env.s.model_copy(update={"owner_qq": 999}), env.db).library.raw(row["id"], 1)
    assert library.valid(data)
    now[0] += 86400
    assert not library.valid(data)
    assert not library.list(p)["items"]
    with pytest.raises(ProfileError):
        library.change(row["id"], 1, "save")
    memory.configure({"documents": False})
    await library.tick()
    with closing(env.db.connect()) as c:
        for key in ("private_documents", "private_passages", "private_passage_fts"):
            assert c.execute("select count(*) from " + key).fetchone()[0] == 0


async def test_move_archive_reparse_and_late_result(env):
    m = PrivateMemory(env.s, env.db)
    p = m.project("create", name="主机")
    lib = m.library
    item = lib.add("first.txt", b"versioned content")
    i = item["id"]
    claimed, lease = lib._claim()
    moved = lib.change(i, 1, "move", p)
    assert moved["project"] == p and moved["status"] == "queued" and moved["version"] == 2
    assert not lib._finish(claimed, lease, {"chunks": [("a", "outdated")]}, "")
    assert await lib.tick()
    assert lib.change(i, 2, "save")["expires"] is None
    with pytest.raises(ProfileError):
        lib.raw(i, 2)
    assert lib.raw(i, 3)[1] == b"versioned content"
    m.project("archive", project=p, version=1)
    with pytest.raises(ProfileError):
        lib.raw(i, 3)
    m.project("restore", project=p, version=2)
    assert lib.change(i, 3, "parse")["version"] == 4
    assert await lib.tick()
    m.project("delete", project=p, version=3, confirmed=True)
    assert not lib.list()["items"]
    with pytest.raises(ProfileError):
        lib.preview(i, 4, 0)


async def test_entities_split_conflict_and_explicit_replacement(env):
    m = PrivateMemory(env.s, env.db)
    p = m.project("create", name="家庭服务器")
    t = m.project("create", name="好友设备", keywords=["朋友本子"])
    text = "记住，家庭服务器是4090，朋友本子是4060"
    assert m.project_id(req(text)) is None
    assert "已记住" in await m.handle(req(text))
    assert m.view(project=p)["items"][0]["text"] == "家庭服务器是4090"
    assert m.view(project=t)["items"][0]["text"] == "朋友本子是4060"
    assert "待确认" in await m.handle(req("记住家庭服务器是4080", mid=85))
    pending = next(x for x in m.view(project=p)["items"] if x["status"] == "pending")
    m.record("confirm", item=pending["id"], project=p, version=pending["version"])
    assert "已记住" in await m.handle(req("记住家庭服务器的显卡换成5090", mid=86))
    assert len(m.view(project=p, status="invalid")["items"]) == 2
    found = await m.prepare(req("家庭服务器显卡是什么"))
    assert "5090" in found["text"] and "4060" not in found["text"] and "4080" not in found["text"]
    m.record("clear", version=m.epoch(), confirmed=True)
    with closing(env.db.connect()) as c:
        assert not c.execute("SELECT * FROM private_facts").fetchall()


async def test_upload_and_search_admin_permissions(env):
    name = base64.b64encode("用户材料.txt".encode()).decode()
    async with client(env) as c:
        assert (await c.get(API)).status_code == 401
        headers = await login(c)
        headers.update({"Content-Type": "application/octet-stream", "X-Filename-B64": name})
        upload = API + "/upload"
        assert (await c.post(upload, headers={"Origin": ORIGIN}, content=b"hello")).status_code == 403
        assert (await c.post(upload, headers=headers, content=b"")).status_code == 413
        assert (
            await c.post(upload, headers={**headers, "content-length": str(21 * 1024**2)}, content=b"x")
        ).status_code == 413
        response = await c.post(upload, headers=headers, content="临时文档内容".encode())
        assert response.status_code == 200
        m = PrivateMemory(env.s, env.db)
        assert await m.library.tick()
        auth = await login(c)
        r = await c.post(API + "/search", headers=auth, json={"query": "临时", "project": 0})
        assert r.json()["items"][0]["body"] == "临时文档内容"
        doc = f"{API}/{response.json()['id']}"
        assert (await c.get(doc + "/download?version=1")).content == "临时文档内容".encode()
        assert (await c.post(doc, headers=auth, json={"action": "delete", "version": 1})).status_code == 409
        assert (
            await c.post(doc, headers=auth, json={"action": "delete", "confirmed": True, "version": 1})
        ).status_code == 200
        assert (await c.get(doc + "/download?version=1")).status_code == 404


@pytest.mark.parametrize("source", ["https://example.org/file", "http://file.qq.com:80/document?auth=demo"])
async def test_private_file_no_chat_leak_and_late_delete(env, monkeypatch, source):
    app = PersonalAgent(env.router)
    env.router.personal = env.router.chat.personal = app
    router = env.router
    media = router.chat.media
    data = "## 总结\n测试结果为 14"
    fake = AsyncMock(return_value={"url": source})
    monkeypatch.setattr(media.napcat, "call", fake)
    monkeypatch.setattr(media, "_fetch", AsyncMock(return_value=(data.encode(), "text/plain")))
    incoming = req(document_files=({"name": "研究.md", "file_id": "qqdocument", "file_size": "25"},))
    assert "临时保留" in await router.handle(incoming)
    assert fake.await_args.args[0] == "get_private_file_url"
    assert media._fetch.await_args.args[0] == source.replace("http://file.qq.com:80", "https://file.qq.com")
    assert media._fetch.await_args.kwargs["https_only"]
    incoming.user_id = 201
    assert await answer(router, incoming) is None
    assert fake.await_count == 1
    lib = app.memory.library
    assert await lib.tick()
    client = SimpleNamespace(
        configured=True, complete_message=AsyncMock(return_value={"content": "结果是 14 [1]"})
    )
    router.chat.gpt_llm = client
    router.chat.backends.set_private("gpt")
    send = AsyncMock(return_value={"message_id": 185})
    actual = await app.route(req("文件 #1 结果", 85), send)
    assert actual.state == "sent" and "结果是 14" in actual.text and "研究.md" in actual.text
    assert not client.complete_message.await_args.kwargs["web_search"]
    assert data.splitlines()[-1] in str(client.complete_message.await_args)
    with closing(env.db.connect()) as c:
        assert c.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM private_work").fetchone()[0] == 0

    async def delete_late(*a, **kw):
        lib.change(1, 1, "delete")
        return {"content": "禁止发送 [1]"}

    client.complete_message.side_effect = delete_late
    assert not await app.route(req("文件 #1 结果", 86), send)
    assert send.await_count == 1


@pytest.mark.skipif(not os.getenv("KURISU_VECTOR_DIR"), reason="verified local BGE model required")
async def test_hybrid_document_hits(env):
    sem = SemanticMemory(GroupMemoryStore(env.s, env.db))
    assert await sem.warmup()
    m = PrivateMemory(env.s, env.db, sem)
    p = m.project("create", name="论文")
    try:
        for topic in (
            "海外旅行",
            "天气预报",
            "线性代数",
            "显存优化",
            "模型量化",
            "足球联赛",
            "环境保护",
            "天体物理",
            "野生动物",
            "软件开发",
        ):
            m.library.add(topic + ".txt", (topic + "可参考第四页实验结论").encode(), project=p)
            assert await m.library.tick()
        queries = (
            "出国旅行",
            "天气情况",
            "矩阵运算",
            "减少GPU显存",
            "量化模型",
            "足球比赛",
            "保护自然环境",
            "宇宙天体",
            "野生动物",
            "应用程序开发",
        )
        hits = 0
        for topic, q in zip(
            (
                "海外旅行",
                "天气预报",
                "线性代数",
                "显存优化",
                "模型量化",
                "足球联赛",
                "环境保护",
                "天体物理",
                "野生动物",
                "软件开发",
            ),
            queries,
            strict=True,
        ):
            found = await m.library.search(q, p)
            hits += int(any(x["name"] == topic + ".txt" for x in found))
        assert hits >= 9
        with closing(env.db.connect()) as c:
            assert (
                c.execute("SELECT count(*) FROM private_passages WHERE vector IS NOT NULL").fetchone()[0]
                == 10
            )
            assert not c.execute("SELECT * FROM group_memory_vectors").fetchall()
    finally:
        sem.close()


@pytest.mark.parametrize("width", [1360, 375])
def test_private_documents_browser(env, width):
    browser_api = pytest.importorskip("playwright.sync_api")
    expect = browser_api.expect
    directory(env)
    memory = PrivateMemory(env.s, env.db)
    errors = []
    with TestClient(env.app, base_url=ORIGIN) as local, browser_api.sync_playwright() as p:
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
            route.fulfill(status=res.status_code, headers=dict(res.headers), body=res.content)

        page.route("**/*", respond)
        page.goto(ORIGIN + "/#global/documents")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()

        def btn(title):
            return page.get_by_role("button", name=title, exact=True)

        expect(btn("上传文件")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        file = page.get_by_label("选择文件")
        file.set_input_files(
            {"name": "人工资料.md", "mimeType": "text/markdown", "buffer": "## 合成资料\n示范测试".encode()}
        )
        btn("上传文件").click()
        expect(page.locator("article").filter(has_text="人工资料.md")).to_be_visible()
        local.portal.call(memory.library.tick)
        page.locator("#workspace-content").get_by_role("button", name="刷新", exact=True).click()
        expect(btn("预览")).to_be_enabled()
        btn("预览").click()
        expect(page.locator("dialog")).to_contain_text("示范测试")
        page.keyboard.press("Escape")
        btn("长期保存").click()
        expect(page.locator("article").filter(has_text="人工资料.md")).to_contain_text("长期保存")
        expect(btn("长期保存")).not_to_be_visible()
        assert memory.library.list()["items"][0]["expires"] is None
        btn("记一条关系").click()
        page.get_by_label("人物、设备或项目").fill("家庭服务器")
        page.get_by_label("当前值").fill("4090")
        btn("确认记录").click()
        expect(page.locator("article").filter(has_text="家庭服务器").first).to_contain_text("4090")
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        btn("删除").click()
        expect(page.locator("article").filter(has_text="人工资料.md")).not_to_be_visible()
        assert not errors
        browser.close()


@pytest.mark.parametrize(
    "text",
    [
        "不要保存到项目",
        "请示例如何保存到项目",
        "文件 #1 保存到知识库？",
        "示例：收进项目",
        "如果收进项目会怎样",
        "保存到项目 未创建项目",
        "文件 #1 保存到知识库吗",
    ],
)
async def test_archive_only_affirmative_owner_order(env, text):
    a = PersonalAgent(env.router)
    env.router.personal = a
    file = a.memory.library.add("task.md", b"sample", reply=66)
    assert "未" in await answer(env.router, req(text, reply_message_id=66))
    assert a.memory.library.list()["items"][0]["expires"] == file["expires"]
    assert not a.memory.view()["projects"]


async def test_explicit_qq_save_into_named_project(env):
    a = PersonalAgent(env.router)
    env.router.personal = a
    project = a.memory.project("create", name="课程")
    file = a.memory.library.add("task.md", b"sample")
    assert "已长期" in await answer(env.router, req(f"文件 #{file['id']} 收进项目 课程"))
    assert a.memory.library.list(project)["items"][0]["expires"] is None


async def test_local_ocr_and_rasterization():
    import shutil
    from PIL import Image, ImageDraw, ImageFont

    if not shutil.which("tesseract") or not shutil.which("pdftoppm"):
        pytest.skip("document OCR runtime optional in dev")
    image = Image.new("RGB", (860, 250), "white")
    ImageDraw.Draw(image).text(
        (30, 40), "Foxtrot Pilot Data", font=ImageFont.load_default(size=58), fill="black"
    )
    for ext in ("PNG", "PDF"):
        f = io.BytesIO()
        image.save(f, format=ext)
        doc = await parse(ext.lower(), f.getvalue())
        assert "Foxtrot" in doc["chunks"][0][1] and "OCR" in doc["chunks"][0][0]


async def test_ephemeral_documents_are_omitted_from_daily_backups(env):
    from packages.core.maintenance import backup
    import sqlite3

    library = PrivateMemory(env.s, env.db).library
    library.add("archive.txt", b"archive retained", permanent=True)
    library.add("scratch.txt", b"scratch marker")
    await library.tick()
    await library.tick()
    path = backup(env.db, env.s.data_dir / "backups", "day")
    assert b"scratch marker" not in path.read_bytes()
    with closing(sqlite3.connect(path)) as c:
        assert c.execute("select count(*) from private_documents").fetchone()[0] == 1
        assert c.execute("select count(*) from private_passage_fts").fetchone()[0] == 1
        assert c.execute("pragma quick_check").fetchone()[0] == "ok"
    assert library.list()["total"] == 2


async def test_doc_selection_revoked_if_toggle_off_then_back(env):
    router = env.router
    router.personal = PersonalAgent(router)
    m = router.personal.memory
    lib = m.library
    lib.add("doc.txt", b"device description")
    await lib.tick()
    router.chat.backends.set_private("gpt")

    async def delayed(*a, **kw):
        m.configure({"documents": False})
        m.configure({"documents": True})
        return {"content": "revoked [1]"}

    router.chat.gpt_llm = SimpleNamespace(configured=True, complete_message=delayed)
    send = AsyncMock()
    assert await router.personal.route(req("文件 #1 内容"), send) is None
    send.assert_not_called()


def test_exact_filename_never_adds_unrelated_suffix_inputs(env):
    m = PrivateMemory(env.s, env.db)
    lib = m.library
    p = m.project("create", name="其他项目")
    lib.add("report.csv", b"secret", project=p)
    lib.add("材料.txt", b"secret", project=p)
    lib.add("project-report.csv", b"public")
    lib.add("实验材料.txt", b"public")
    assert [r["id"] for r in lib.resolve(req("分析 project-report.csv"))] == [3]
    assert [r["id"] for r in lib.resolve(req("分析实验材料.txt"))] == [4]
    assert [r["id"] for r in lib.resolve(req("比较文件 #4 和 #3 与 #1"))] == [4, 3, 1]
    assert not lib.resolve(req("分析 other-report.csv"))
    lib.add("report.csv", b"more")
    with pytest.raises(ProfileError):
        lib.resolve(req("分析 report.csv"))


def test_private_daily_backup_excludes_temporary_artifacts_and_mail(tmp_path):
    from packages.core.maintenance import backup
    import sqlite3

    from packages.core.db import Database

    db = Database(tmp_path / "test.sqlite3")
    with db.transaction() as c:
        for name in ("mail_reads", "owner_artifacts"):
            c.execute(f"CREATE TABLE {name} (body BLOB)")
            c.execute(f"INSERT INTO {name} VALUES(?)", (b"ephemeral result",))
    path = backup(db, tmp_path / "backups", "day")
    assert b"ephemeral result" not in path.read_bytes()
    with closing(sqlite3.connect(path)) as c:
        for name in ("mail_reads", "owner_artifacts"):
            assert c.execute("SELECT count(*) FROM " + name).fetchone()[0] == 0
