"""Admin group memory controls never send previews or count them as delivered answers."""
import json
import os
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from packages.core.group_memory_store import GroupMemoryStore
from packages.core.profile_memory import MAX_DYNAMIC_FACTS, empty_document
from packages.core.semantic_memory import SemanticMemory
from test_admin_management import client, login
from test_admin_management import env as env

BASE = "/api/workspace/groups/101/memories"


@pytest.fixture
def memory(env):
    store = GroupMemoryStore(env.s, env.db)
    store.upsert_memories(101, [{
        "topic": "烧烤安排", "summary": "周六在江边集合 QQ 12345678", "speakers": [201, 202, 203],
        "evidence_speakers": [202], "subjects": [201], "direct_participants": [201],
    }])
    store.upsert_memories(102, [{"topic": "烧烤安排", "summary": "隔壁群聚会"}])
    return store


async def test_scope_ownership_roles_and_history(env, memory):
    item = memory.list_items(101)["items"][0]
    path = BASE + "/" + str(item["id"])
    async with client(env) as c:
        assert (await c.get(path + "/history")).status_code == 401
        headers = await login(c)
        denied = path.replace("/101/", "/999/")
        assert (await c.get(denied + "/history")).status_code == 403
        assert (await c.get(path.replace("/101/", "/102/") + "/history")).status_code == 404
        body = {"action": "pin", "version": item["version"]}
        assert (await c.post(path + "/review", json=body)).status_code == 403
        assert (await c.post(path + "/review", json={**body, "version": True}, headers=headers)).status_code == 422
        for uid, expected in ((201, ["涉及对象", "实际参与"]), (202, ["提供依据"]), (203, [])):
            row = (await c.get(BASE, params={"member": uid})).json()["long"]["items"][0]
            assert row["source_count"] == 3 and row["member_roles"] == expected
            assert row["roles"]["实际参与"]["count"] == 1
            assert "speakers_json" not in str(row) and "12345678" not in str(row)
        version = item["version"]
        for action in ("pin", "unpin", "invalidate", "confirm"):
            body = {"action": action, "version": version}
            response = await c.post(path + "/review", json=body, headers=headers)
            assert response.status_code == 200
            assert (await c.post(path + "/review", json=body, headers=headers)).status_code == 409
            version += 1
        versions = (await c.get(path + "/history")).json()["versions"]
        assert [r["version"] for r in versions] == [5, 4, 3, 2, 1]
        assert versions[0]["status"] == "active" and versions[1]["status"] == "invalid"
        assert not versions[2]["pinned"] and versions[3]["pinned"]
        assert "12345678" not in str(versions) and "隔壁" not in str(versions)
        env.db.set_state("access", "groups", [102])
        assert (await c.post(path + "/review", json=body, headers=headers)).status_code == 403
        assert (await c.get(path + "/history")).status_code == 403


async def test_preview_body_not_logged_or_counted(env, memory, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("KURISU_VECTOR_DIR", str(tmp_path / "missing"))
    outbound = AsyncMock(side_effect=AssertionError("preview must stay local"))
    monkeypatch.setattr("packages.core.napcat.NapCatClient.call", outbound)
    monkeypatch.setattr("packages.core.hybrid.AuxiliaryClient.request", outbound)
    question = "烧烤安排 合成预览专有句子"
    async with client(env) as c:
        headers = await login(c)
        for payload in ({"query": ""}, {"query": "字" * 257}, {"query": "烧烤", "gid": 102}):
            assert (await c.post(BASE + "/preview", json=payload, headers=headers)).status_code == 422
        payload = {"query": question}
        assert (await c.post(BASE + "/preview", json=payload)).status_code == 403
        result = (await c.post(BASE + "/preview", json=payload, headers=headers)).json()
        assert result["count"] == 1 and not result["used_vectors"]
        assert "江边" in result["text"] and "隔壁" not in result["text"]
        assert "12345678" not in str(result)
        assert memory.list_items(101)["items"][0]["access_count"] == 0
        assert question not in caplog.text
        with closing(env.db.connect()) as conn:
            assert question not in "".join(conn.iterdump())
        env.db.set_state("access", "groups", [])
        assert (await c.post(BASE + "/preview", json=payload, headers=headers)).status_code == 403
    outbound.assert_not_awaited()


@pytest.mark.skipif(not os.getenv("KURISU_VECTOR_DIR"), reason="requires pinned local model")
async def test_preview_uses_existing_local_vectors(env, memory):
    semantic = SemanticMemory(memory)
    try:
        assert await semantic.warmup()
        assert await semantic.refresh(101) == 1
    finally:
        semantic.close()
    async with client(env) as c:
        headers = await login(c)
        result = (await c.post(BASE + "/preview", json={"query": "烧烤去哪里"}, headers=headers)).json()
        assert result["used_vectors"] and result["count"] == 1
        assert memory.list_items(101)["items"][0]["access_count"] == 0


async def test_real_memory_controls_in_chromium(env, memory, monkeypatch, tmp_path):
    """Run the shipped JS against the in-process ASGI app. No listening port or external requests."""
    from pathlib import Path

    playwright = pytest.importorskip("playwright.async_api")
    monkeypatch.setenv("KURISU_VECTOR_DIR", str(tmp_path / "no-model"))
    static = Path(__file__).resolve().parents[1] / "services/admin_web/static"
    async with playwright.async_playwright() as pw, client(env) as c:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Chromium is not installed")
        headers = await login(c)
        calls = []

        async def api(path, options):
            assert path.startswith(BASE)
            calls.append(path)
            response = await c.request(options.get("method", "GET"), path, content=options.get("body"),
                                       headers={**headers, **options.get("headers", {})})
            assert response.status_code == 200
            return response.json()

        browser = await pw.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            page = await browser.new_page(viewport={"width": 1280, "height": 900})
            page.set_default_timeout(4000)
            await page.route("**/*", lambda route: route.abort())
            await page.expose_function("api", api)
            page.on("dialog", lambda dialog: dialog.accept())
            await page.set_content('<div id="root"></div><div id="workspace-error"></div>')
            await page.add_style_tag(path=static / "workspace.css")
            await page.evaluate("""() => {
                window.authenticated=true;
                window.showMessage=(id,text)=>{if (id==='workspace-error') document.getElementById(id).textContent=text};
                window.request=async(path,options)=>{const value=await api(path,options);return {json:()=>value}};
            }""")
            for filename in ("workspace.js", "workspace-memories.js"):
                await page.add_script_tag(path=static / filename)
            await page.evaluate("KurisuMemories.render(document.getElementById('root'),{},{group:'101'},0)")
            await playwright.expect(page.locator(".memory-profiles")).to_contain_text("近期和临时状态")
            await playwright.expect(page.locator(".memory-short")).to_contain_text("窗口外待压缩")
            for label in ("向量索引 0 / 1", "重要度", "访问 0 次", "来源分段 3 人", "实际参与 1 人"):
                await playwright.expect(page.locator(".memory-long")).to_contain_text(label)
            await page.get_by_text("本群召回测试").click()
            await page.get_by_label("输入测试问题").fill("烧烤安排")
            await page.get_by_role("button", name="测试召回").click()
            await playwright.expect(page.locator(".memory-long")).to_contain_text("关键词 · 命中 1 条")
            await page.get_by_role("button", name="置顶", exact=True).click()
            await playwright.expect(page.get_by_role("button", name="取消置顶")).to_be_visible()
            await page.get_by_role("button", name="版本历史").click()
            await playwright.expect(page.get_by_role("dialog")).to_contain_text("版本 2")
            await page.get_by_role("button", name="关闭").click()
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.get_by_role("button", name="取消置顶").click()
            await playwright.expect(page.get_by_role("button", name="置顶", exact=True)).to_be_visible()
            for button, status in (("设为失效", "已失效"), ("确认", "生效中")):
                await page.get_by_role("button", name=button, exact=True).click()
                await playwright.expect(page.locator(".entity-row")).to_contain_text(status)
            assert not await page.locator("#workspace-error").text_content()
            assert len([path for path in calls if path.endswith("/review")]) == 4
            assert memory.list_items(101)["items"][0]["access_count"] == 0
        finally:
            await browser.close()


async def test_admin_preview_does_not_guess_the_user_or_duplicate_name(env, memory):
    env.db.set_state("group_profiles", "101", {
        "enabled": True, "members": {"201": {"nickname": "阿明"}, "202": {"nickname": "阿明"}},
    })
    memory.upsert_memories(101, [{
        "topic": "显卡", "category": "fact", "summary": "阿明用的是 4060", "subjects": [201],
        "speakers": [201], "direct_participants": [201],
    }])
    async with client(env) as c:
        headers = await login(c)
        for query in ("阿明", "我的显卡", "阿明的显卡"):
            response = await c.post(BASE + "/preview", headers=headers, json={"query": query})
            assert response.status_code == 200 and response.json()["count"] == 0
            assert "4060" not in response.text


async def test_memory_stats_are_scoped_safe_and_not_sliced_by_search(env, memory):
    now = memory.clock()
    memory.upsert_memories(101, [
        dict(topic="即将结束", summary="仅限今天", expires_at=now + 3600),
        dict(topic="失效安排", summary="无效", expires_at=now - 10),
        dict(topic="未生效计划", summary="推迟", start_at=now + 90, expires_at=now + 1000),
    ])
    profile = env.profiles.memory
    doc = empty_document()
    doc["facts"] = [
        profile._fact({"text": "今天去游泳", "kind": "temporary"}, source="auto"),
        profile._fact({"text": "机械键盘", "kind": "fact"}, source="owner"),
    ]
    with env.db.transaction() as conn:
        profile._put(conn, 101, 201, doc)
        conn.execute("INSERT INTO group_context_archives(bot,gid,error,segments_json) VALUES(800,101,?,?)",
                     ("sensitive-model-message", json.dumps([dict(text="游泳安排", speakers=[201],
                                                                   end_at=now-23*3600)])))
        conn.executemany(
            "INSERT INTO group_context_buffer(bot,gid,message_id,speaker_id,speaker_name,role,text,at) "
            "VALUES(800,101,?,201,'测试','user','sensitive-buffer',?)",
            [(str(i), now-23*3600) for i in range(env.s.group_context_messages+3)],
        )
    async with client(env) as c:
        await login(c)
        result = (await c.get(BASE, params={"query": "烧烤"})).json()
        assert "sensitive-" not in str(result)
        assert result["long"]["total"] == 1
        assert result["long"]["stats"] == {
            "total": 4, "active": 2, "indexed": 0, "coverage": 0, "expiring": 1,
        }
        assert result["short"]["error"] == "unknown" and result["short"]["expiring"] == 1
        assert result["short"]["backlog"]["pending"] == result["short"]["backlog"]["urgent"] == 3
        assert result["members"]["facts"] == 2 and result["members"]["capacity"] == MAX_DYNAMIC_FACTS
        assert result["members"]["short_lived"] == result["members"]["expiring"] == 1
        one = (await c.get(BASE, params={"member": "201"})).json()
        assert "backlog" not in one["short"] and "stats" not in one["long"]
        assert one["member"]["short_lived"] == 1 and one["profile"]["capacity"] == MAX_DYNAMIC_FACTS
