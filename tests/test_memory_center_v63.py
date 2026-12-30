"""Local admin interface, including version races, erasure and disclosure boundaries."""

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from packages.core import chat_runtime, memory_candidates, memory_trace
from packages.core.chat import ConversationScope
from test_admin_management import client, login, env as env
from test_memory_admin_v2 import BASE, memory as memory


def ref(item):
    return {k: item[k] for k in ("id", "version")}


def fields(topic="烧烤安排", summary="确认明天下午在江边集合。", category="event"):
    return dict(topic=topic, summary=summary, category=category)


def pending_review(env, memory):
    row = memory.list_items(101)["items"][0]
    now = memory.clock() - 3
    with env.db.transaction() as conn:
        conn.execute(
            "INSERT INTO group_memory_reviews(bot,gid,mid,actor,kind,status,memory_id,version,at) "
            "VALUES(800,101,'90001001',203,'wrong','pending',?,?,?)",
            (row["id"], row["version"], now),
        )
    return row


async def test_center_requires_authorization_and_csrf_per_group(env, memory):
    row = pending_review(env, memory)
    body = {"action": "edit", "item": ref(row), "fields": fields()}
    async with client(env) as web:
        assert (await web.get(BASE + "/center")).status_code == 401
        headers = await login(web)
        for query in ("days=99", "panel=raw", "offset=-2"):
            assert (await web.get(BASE + "/center?" + query)).status_code == 422
        assert (await web.get(BASE.replace("/101/", "/999/") + "/center")).status_code == 403
        for path, data in (("/curate", body), ("/feedback", {"id": 1, "approve": True})):
            assert (await web.post(BASE + path, json=data)).status_code == 403
            assert (
                await web.post(BASE.replace("/101/", "/102/") + path, json=data, headers=headers)
            ).status_code == 409
        for data in (
            dict(body, fields=fields(summary="QQ 12345678")),
            dict(body, item={"id": True, "version": 1}),
            dict(body, fields=fields(summary="https://example.org/?token=abc")),
            dict(body, other={}),
        ):
            assert (await web.post(BASE + "/curate", json=data, headers=headers)).status_code == 422
        env.db.set_state("access", "groups", [102])
        assert (await web.post(BASE + "/curate", json=body, headers=headers)).status_code == 403
        assert (
            await web.post(BASE + "/feedback", json={"id": 1, "approve": True}, headers=headers)
        ).status_code == 403
    assert memory.list_items(101)["items"] == [row]


async def test_actions_are_atomic_and_preserve_provenance_on_split_and_merge(env, memory):
    old = memory.list_items(101)["items"][0]
    before = memory.get_epoch(101)
    async with client(env) as web:
        headers = await login(web)

        async def save(action, item, f, expected=200, **other):
            result = await web.post(
                BASE + "/curate",
                json={"action": action, "item": ref(item), "fields": f, **other},
                headers=headers,
            )
            assert result.status_code == expected, result.text

        await save("edit", old, fields())
        await save("edit", old, fields(), 409)
        current, original = memory.history(101, old["id"])
        assert current["origin"] == "owner" and current["support_count"] == 0 and original == old
        assert memory.get_epoch(101) > before
        assert current["event"]["date"] and current["version"] == 2
        await save("split", current, fields(), 422, other=fields(summary=""))
        assert memory.list_items(101)["total"] == 1
        await save("split", current, fields(), other=fields("采购", "自带饮料和零食。", "fact"))
        rows = memory.list_items(101, member_id=203)["items"]
        assert len(rows) == 2
        primary, secondary = sorted(rows, key=lambda r: r["id"])
        assert secondary["topic"] == "采购" and secondary["origin"] == "owner"
        merged = fields(summary="明天在江边烧烤，各自带上饮料。")
        await save("merge", primary, merged, 422, other=ref(primary))
        for wrong in (dict(ref(secondary), version=77), ref(memory.list_items(102)["items"][0])):
            await save("merge", primary, merged, 409, other=wrong)
        assert len(memory.history(101, primary["id"])) == 3
        await save("merge", primary, merged, other=ref(secondary))
        assert memory.history(101, primary["id"])[0]["version"] == 4
        assert memory.history(101, secondary["id"])[0]["status"] == "invalid"
        result = (await web.get(BASE + "/center?panel=events")).json()
        assert result["total"] == 1 and result["items"][0]["summary"] == merged["summary"]
        assert not result["items"][0]["participants"]
        audit = (await web.get(BASE + "/center")).json()["quality"]
        assert audit["manual_merge"] == audit["manual_split"] == audit["manual_edit"] == 1
    assert memory.reset_member(101, 203) == 2
    assert not memory.history(101, primary["id"])
    assert memory.list_items(102)["total"] == 1


@pytest.mark.parametrize("stale", [False, True])
async def test_review_protected_by_version_and_cannot_be_accepted_twice(env, memory, stale):
    old = pending_review(env, memory)
    if stale:
        memory.manage_item(101, old["id"], "pin")
    async with client(env) as web:
        headers = await login(web)
        panel = (await web.get(BASE + "/center?panel=conflicts")).json()
        (entry,) = panel["items"]
        assert entry["type"] == "suggestion" and entry["stale"] is stale and "90001001" not in str(entry)
        data = {"id": entry["record"], "approve": True}
        assert (await web.post(BASE + "/feedback", headers=headers, json=data)).status_code == (
            409 if stale else 200
        )
        assert (await web.post(BASE + "/feedback", headers=headers, json=data)).status_code == 409
        if stale:
            assert (
                await web.post(BASE + "/feedback", headers=headers, json=dict(data, approve=False))
            ).status_code == 200
        assert (await web.get(BASE + "/center?panel=conflicts")).json()["total"] == 0
        assert memory.history(101, old["id"])[0]["status"] == ("active" if stale else "invalid")


def sample_topics(env):
    now = time.time()
    segs = [
        dict(
            start_at=now - delta - 10,
            end_at=now - delta,
            speakers=[201, 202],
            text="不要显示本段正文",
            topic_refs=["raw-key"],
            threads=[dict(title="开黑 QQ 12345678", count=4, people=2, at=now - delta)],
        )
        for delta in (86500, 50)
    ]
    with env.db.transaction() as conn:
        conn.execute(
            "INSERT INTO group_context_archives(bot,gid,segments_json) VALUES(800,101,?)", (json.dumps(segs),)
        )


async def test_topics_trace_disclosure_expiry_version_and_group_scope(env, memory):
    sample_topics(env)
    key = memory.list_items(101)["items"][0]["id"]
    now = memory.clock()
    trace = memory_trace.Trace(800, 101, refs={key: (1, "event")}, profiles={201: 0}, short_at=now - 90)
    draft = SimpleNamespace(
        scope=ConversationScope(800, "group", 101), sender=201, memory_hits=[], memory_trace=trace
    )
    with env.db.transaction() as conn:
        for delta in (9, 8 * 86400):
            identifier = "receipt-private-" + str(delta)
            conn.execute(
                "INSERT INTO chat_deliveries(id,scope,sender,incoming,created_at,state,body_total,receipts)"
                "VALUES(?,'800:group:101',201,?,?,'sent',1,'[98765432]')",
                (identifier, str(delta + 12345678), now - delta),
            )
            memory_trace.save(conn, draft, SimpleNamespace(id=identifier, state="sent"), memory)
    memory.manage_item(101, key, "pin")
    async with client(env) as web:
        await login(web)
        traces = (await web.get(BASE + "/center?panel=traces")).json()
        topics = (await web.get(BASE + "/center?panel=topics")).json()
        assert topics["items"] == [dict(title="开黑", count=4, people=2, at=topics["items"][0]["at"])]
        assert traces["total"] == 1
        (entry,) = traces["items"]
        assert entry["profiles"] == [dict(name="测试成员", revision=0)] and entry["short_at"]
        assert entry["refs"][0] == dict(topic="烧烤安排", version=1, current=False, id=key, method="当前事件")
        for token in ("12345678", "98765432", "不要显示", "raw-key", "receipt-private", "隔壁", "speakers"):
            assert token not in str([traces, topics])
        for panel in ("traces", "topics"):
            assert (await web.get(BASE.replace("/101/", "/102/") + "/center?panel=" + panel)).json()[
                "total"
            ] == 0
        memory.reset_member(101, 201)
        assert (await web.get(BASE + "/center?panel=traces")).json()["total"] == 0


async def test_same_window_counters_do_not_charge_skipped_work_or_recount_sources(env, memory):
    now = time.time()
    with env.db.transaction() as conn:
        for kind, outcome in (
            ("memory_call", "success"),
            ("qwen_memory", "success"),
            ("qwen_memory", "busy"),
            ("recall", "hit"),
            ("recall", "miss"),
        ):
            chat_runtime.record(conn, 800, 101, kind, outcome, usage=(100, 25), now=now)
        chat_runtime.record(conn, 800, 102, "memory_call", "success", now=now)
        chat_runtime.record(conn, 800, 101, "memory_call", "success", now=now - 90000)
        conn.executemany(
            "INSERT INTO group_context_buffer VALUES(800,101,?,201,'A','user','test',?,0)",
            [(str(i), now) for i in range(100)],
        )
        for quiet in (True, False):
            memory_candidates.retain(
                conn,
                800,
                101,
                [{"message_id": str(i), "at": now} for i in range(100)],
                "example",
                now,
                86400,
                quiet=quiet,
                rejected=[],
                speakers=[],
                segments=[],
            )
    async with client(env) as web:
        await login(web)
        stats = (await web.get(BASE + "/center?days=1")).json()["quality"]
        assert stats["processed"] == 100 and stats["calls_per_100"] == 2 and stats["tokens_per_100"] == 250
        assert stats["hits"] == 1 and stats["hit_rate"] == 50
        week = (await web.get(BASE + "/center?days=7")).json()["quality"]
        assert week["calls"] == 3 and week["usage"] == 2 and week["tokens_per_100"] is None
        other = (await web.get(BASE.replace("/101/", "/102/") + "/center")).json()["quality"]
        assert other["calls_per_100"] is None and other["queries"] == 0


async def test_synthetic_desktop_and_phone_controls_use_real_api(env, memory, tmp_path):
    playwright = pytest.importorskip("playwright.async_api")
    sample_topics(env)
    pending_review(env, memory)
    static = Path(__file__).resolve().parents[1] / "services/admin_web/static"
    async with playwright.async_playwright() as pw, client(env) as web:
        if not Path(pw.chromium.executable_path).exists():
            pytest.skip("Chromium is not installed")
        headers = await login(web)
        browser = await pw.chromium.launch(headless=True, args=["--no-sandbox"])
        errors = []
        try:

            async def api(path, options):
                assert path.startswith(BASE)
                response = await web.request(
                    options.get("method", "GET"),
                    path,
                    content=options.get("body"),
                    headers={**headers, **options.get("headers", {})},
                )
                if response.status_code != 200:
                    errors.append(response.text)
                    raise ValueError(response.text)
                return response.json()

            page = await browser.new_page(viewport={"width": 1360, "height": 900})
            page.set_default_timeout(6000)
            page.on("dialog", lambda dialog: dialog.accept())
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            await page.route("**/*", lambda route: route.abort())
            await page.expose_function("api", api)
            await page.set_content('<div id="root"></div><div id="workspace-error"></div>')
            for name in ("style.css", "workspace.css"):
                await page.add_style_tag(path=static / name)
            await page.evaluate("""() => {
                window.authenticated=true;
                window.showMessage=(id,text)=>{if(id==='workspace-error') document.getElementById(id).textContent=text};
                window.request=async(path,options)=>{const data=await api(path,options);return {json:()=>data}};
            }""")
            for name in ("workspace.js", "workspace-memories.js"):
                await page.add_script_tag(path=static / name)
            await page.evaluate("KurisuMemories.render(document.getElementById('root'),{},{group:'101'},0)")
            center = page.locator(".memory-center")
            long = page.locator(".memory-long")

            def button(label):
                return page.get_by_role("button", name=label, exact=True)

            expect = playwright.expect
            await expect(center).to_contain_text("纠错建议 1 条")
            await page.get_by_label("统计时段").select_option("1")
            await expect(center).to_contain_text("每百条模型调用")
            await page.screenshot(path=tmp_path / "memory-overview.png", full_page=True)
            await button("近期话题").click()
            await expect(center).to_contain_text("开黑")
            await button("待核对").click()
            await button("忽略建议").click()
            await expect(center).to_contain_text("当前没有相关记录")
            await long.get_by_text("编辑与整理").click()
            await button("编辑").click()
            dialog = page.get_by_role("dialog")
            await dialog.get_by_label("正文").fill("明天在江边集合。")
            await dialog.get_by_label("分类").select_option("event")
            await button("保存编辑").click()
            await expect(long).to_contain_text("明天在江边集合。")
            await button("事件时间线").click()
            await expect(center).to_contain_text("烧烤安排")
            await page.set_viewport_size({"width": 390, "height": 844})
            await button("质量概览").click()
            await expect(center).to_contain_text("纠错建议 0 条")
            await page.screenshot(path=tmp_path / "memory-phone.png", full_page=True)
            assert await page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            await long.get_by_text("编辑与整理").click()
            await button("拆分").click()
            await dialog.get_by_label("主题").last.fill("采购")
            await dialog.get_by_label("正文").last.fill("自带饮料。")
            await dialog.get_by_label("分类").last.select_option("knowledge")
            await button("保存拆分").click()
            await expect(long.locator(".entity-row")).to_have_count(2)
            original = long.locator(".entity-row").filter(has_text="烧烤安排")
            await original.get_by_text("编辑与整理").click()
            await button("合并").click()
            await button("并入所选记忆").click()
            await expect(dialog.get_by_label("正文")).to_have_value("明天在江边集合。\n自带饮料。")
            assert await dialog.evaluate("node=>node.scrollWidth<=node.clientWidth+1")
            await button("保存合并").click()
            await expect(original).to_contain_text("自带饮料。")
            await long.get_by_text("删除选项").click()
            await button("删除").click()
            await expect(long.locator(".entity-row")).to_have_count(1)
            await button("回复依据").click()
            await expect(center).to_contain_text("当前没有相关记录")
            await page.evaluate(
                "KurisuMemories.render(document.getElementById('root'),{},{group:'101',member:'201'},0)"
            )
            await expect(center).to_have_count(0)
            await expect(long.locator(".memory-edit")).to_have_count(0)
            assert not await page.locator("#workspace-error").text_content()
            assert not errors
        finally:
            await browser.close()


def test_failure_after_split_insert_rolls_back_both_rows_and_source_metadata(env, memory, monkeypatch):
    from services.admin_web.memory_center import _write

    row = memory.list_items(101)["items"][0]
    before = memory.get_epoch(101)

    def broken(conn, prior, values):
        assert conn.execute("SELECT count(*) FROM group_long_term_memories WHERE gid=101").fetchone()[0] == 2
        raise RuntimeError("synthetic persistence failure")

    monkeypatch.setattr(memory, "_change", broken)
    with pytest.raises(RuntimeError, match="synthetic persistence"):
        _write(
            memory,
            101,
            dict(
                action="split",
                item=ref(row),
                fields=fields(),
                other=fields("采购", "自带饮料。", "knowledge"),
            ),
            False,
        )
    assert memory.list_items(101)["items"] == [row]
    assert memory.history(101, row["id"]) == [row] and memory.get_epoch(101) == before


def test_pinned_or_conflicted_merge_and_capacity_do_not_lose_records(env, memory, monkeypatch):
    from services.admin_web.memory_center import _write
    from packages.core.profile_memory import ProfileError

    old = memory.list_items(101)["items"][0]
    memory.upsert_memories(101, [fields("饮料", "带饮料。", "discussion")])
    second = next(x for x in memory.list_items(101)["items"] if x["id"] != old["id"])
    memory.manage_item(101, second["id"], "pin")
    newer = memory.history(101, second["id"])[0]
    with pytest.raises(ProfileError, match="已置顶"):
        _write(memory, 101, dict(action="merge", item=ref(old), other=ref(newer), fields=fields()), False)
    monkeypatch.setattr(type(memory), "max_items", property(lambda _: 2))
    with pytest.raises(ProfileError, match="已满"):
        _write(
            memory,
            101,
            dict(action="split", item=ref(old), other=fields("餐具", "各带餐具。"), fields=fields()),
            False,
        )
    assert memory.list_items(101)["total"] == 2
    assert memory.history(101, old["id"]) == [old]
    assert memory.history(101, newer["id"])[0] == newer


def test_expired_alternative_no_longer_blocks_current_summary_or_editing(env, memory):
    from services.admin_web.memory_center import _write
    from packages.core import memory_events

    now = memory.clock()
    record = {
        **fields("游园会", "游园会在东九楼举行。"),
        "speakers": [201],
        "publisher": 201,
        "evidence_speakers": [201],
    }
    memory.upsert_memories(101, [record])
    memory.upsert_memories(
        101, [{**record, "summary": "游园会在西十二楼举行。", "conflict": True, "expires_at": now + 60}]
    )
    text = "游园会在东九楼举行。"
    with env.db.transaction() as conn:
        assert not memory_events.scrub(text, memory_events.rules(conn, 800, 101, now=now))
        assert memory_events.scrub(text, memory_events.rules(conn, 800, 101, now=now + 180)) == text
    memory.clock = lambda: now + 180
    parent = next(
        r for r in memory.list_items(101)["items"] if r["status"] == "active" and r["topic"] == "游园会"
    )
    assert not parent["conflict"]
    _write(
        memory,
        101,
        dict(action="edit", item=ref(parent), fields=fields("游园会", "游园会在南校区举行。")),
        False,
    )
    assert memory.history(101, parent["id"])[0]["summary"] == "游园会在南校区举行。"
