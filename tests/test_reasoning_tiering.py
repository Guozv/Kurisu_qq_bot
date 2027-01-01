"""Synthetic Responses streams only. No OAuth login, production keys or QQ messages."""

import asyncio
import json
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from test_admin_management import ORIGIN, PASSWORD, client, login, env as env
from test_admin_workspace import directory
from test_gpt_chat_backend import _setup_router, _completed_sse, _sse_events

from apps.qqbot.router import Request
from packages.core.chat import ConversationScope
from packages.core.reasoning_policy import DEFAULTS, NS, enable_tiering
from packages.core.reasoning_turn import DEEP_NAME, shortcut, track


def setup(path, *responses):
    e = _setup_router(path, gpt_sse=responses)
    enable_tiering(e.settings, e.db)
    e.router.chat.backends.set_group(101, "gpt")
    e.router.chat.backends.set_private("gpt")
    return e


def message(text, i=1, group=True, reply=None):
    return Request(
        800,
        201,
        "group" if group else "private",
        101 if group else 201,
        text,
        message_id=i,
        reply_message_id=reply,
    )


def attempts(e):
    with closing(e.db.connect()) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM gpt_tier_turns ORDER BY id")]


@pytest.mark.parametrize(
    "text,previous,images,expected",
    [
        ("#gpt 你真厉害？", False, False, None),
        ("帮我分析性能区别", False, False, "explicit"),
        ("这是什么？", False, True, "image"),
        ("笑死我了，这也能赢？", False, False, None),
        ("那换成 4090 呢", True, False, "followup"),
        ("那你还挺厉害的", True, False, None),
        ("图片好可爱", False, True, None),
        ("帮我修复接口", False, False, "explicit"),
    ],
)
def test_shortcuts(text, previous, images, expected):
    assert shortcut(text, previous=previous, images=images) == expected


@pytest.mark.parametrize("group", [True, False])
async def test_direct_depth_followup_and_no_sticky_max(tmp_path, group):
    responses = []
    for i in range(4):
        if group and i < 2:
            responses.append(_completed_sse(tool_calls=[(f"upgrade{i}", DEEP_NAME, {})]))
        responses.append(_completed_sse("好。"))
    e = setup(tmp_path, *responses)
    for i, query in enumerate(["帮我分析显卡性能", "那换成4090呢", "那你还挺厉害的", "那换成4090呢"], 1):
        assert await e.router.handle(message(query, i, group)) == "好。"
    if group:
        assert [q["reasoning"]["effort"] for q in e.gpt_requests] == ["medium", "max", "medium", "max", "medium", "medium"]
        assert [r["route"] for r in attempts(e)] == ["tool", "tool", "ordinary", "ordinary"]
    else:
        assert [q["reasoning"]["effort"] for q in e.gpt_requests] == ["max", "max", "medium", "medium"]
        assert [r["route"] for r in attempts(e)] == ["explicit", "followup", "ordinary", "ordinary"]


async def test_tool_upgrade_is_atomic_and_single(tmp_path):
    e = setup(
        tmp_path,
        _completed_sse(
            "临时答复",
            tool_calls=[("a", DEEP_NAME, {}), ("b", "read_webpage", {"url": "https://example.org"})],
        ),
        _completed_sse("无效草稿", tool_calls=[("c", DEEP_NAME, {})]),
        _completed_sse("正式答复"),
    )
    e.router.chat.link_reader.read = AsyncMock()
    send = AsyncMock(return_value={"message_id": 73})
    report = await e.router.handle(message("说说 MoE 这件事"), send=send)
    assert report.text == "正式答复"
    assert send.await_count == 1
    e.router.chat.link_reader.read.assert_not_awaited()
    a, b, c = e.gpt_requests
    assert a["reasoning"]["effort"] == "medium"
    assert b["reasoning"]["effort"] == c["reasoning"]["effort"] == "max"
    assert DEEP_NAME in [t.get("name") for t in a["tools"]]
    assert DEEP_NAME not in [t.get("name") for t in b["tools"]]
    assert "临时答复" not in str(c) and "无效草稿" not in str(c)
    assert attempts(e)[0]["upgraded"] == 1
    assert "MoE" not in str(attempts(e))


async def test_competing_upgrade_does_not_commit_ddl_proposal(tmp_path):
    e = setup(
        tmp_path,
        _completed_sse(tool_calls=[("q", "manage_ddl", {"action": "list"}), ("u", DEEP_NAME, {})]),
        _completed_sse("完成。"),
    )
    e.settings.ddl_enabled = True
    await e.router.handle(message("查看我的待办提醒", group=False))
    assert [x["reasoning"]["effort"] for x in e.gpt_requests] == ["medium", "max"]
    outs = [
        x["output"]
        for x in e.gpt_requests[1]["input"]
        if x["type"] == "function_call_output" and x["call_id"] == "q"
    ]
    assert outs and "未执行" in outs[0]


async def test_receipt_gates_and_private_prompt_only_to_owner(tmp_path, monkeypatch):
    e = setup(
        tmp_path,
        _completed_sse(tool_calls=[("u", DEEP_NAME, {}), ("a", "remember_private", {})]),
        _completed_sse(tool_calls=[("b", "remember_private", {})]),
        _completed_sse("群回复"),
    )

    async def prepare(req):
        req.personal = {"epoch": 1}

    e.router.personal = e.router.chat.personal = SimpleNamespace(handle=prepare, valid=lambda req: True)
    tool = SimpleNamespace(
        prompt=lambda: "私人代号测试",
        call=AsyncMock(return_value={"ok": True, "receipt": "已保存。"}),
        specs=[
            {
                "type": "function",
                "function": {"name": "remember_private", "parameters": {"type": "object", "properties": {}}},
            }
        ],
    )
    monkeypatch.setitem(
        sys.modules, "packages.core.personal_tools", SimpleNamespace(get_tools=lambda *a: tool)
    )
    assert await e.router.handle(message("记住我的偏好", group=False)) == "已保存。"
    tool.call.assert_awaited_once_with("remember_private", {}, "b")
    await e.router.handle(message("你好"))
    for body in e.gpt_requests[:2]:
        assert "私人代号测试" in str(body) and "web_search" not in [
            t.get("type") for t in body.get("tools", [])
        ]
        assert "read_webpage" not in [t.get("name") for t in body["tools"]]
    assert "私人代号测试" not in str(e.gpt_requests[-1])
    assert "remember_private" not in str(e.gpt_requests[-1])


async def test_unsupported_max_cached_but_generic_bad_request_not_retried(tmp_path):
    e = setup(
        tmp_path,
        httpx.Response(400, json={"error": {"code": "unsupported_value", "param": "reasoning.effort"}}),
        _completed_sse("使用次高档。"),
        _completed_sse("已缓存。"),
        httpx.Response(400, json={"error": {"code": "other"}}),
    )
    e.db.set_state(NS, "800:group:101", {"mode": "fixed", "fixed":"max"})
    for i in range(3):
        await e.router.handle(message("详细分析这段代码", i + 1))
    assert [x["reasoning"]["effort"] for x in e.gpt_requests] == ["max", "xhigh", "xhigh", "xhigh"]
    metrics = attempts(e)
    assert metrics[0]["effort"] == "xhigh"
    assert [x["outcome"] for x in json.loads(metrics[0]["attempts"])] == ["fallback", "ok"]
    assert metrics[-1]["completed"] == 0


async def test_first_token_and_no_reasoning_text_logged(tmp_path):
    events = [
        {"type": "response.reasoning.delta", "delta": "不要记录思考"},
        {"type": "response.output_text.delta", "delta": "收到"},
        {
            "type": "response.completed",
            "response": {
                "status": "completed",
                "usage": {"input_tokens": 30, "output_tokens": 5},
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "收到"}],
                    }
                ],
            },
        },
    ]
    e = setup(tmp_path, httpx.Response(200, text=_sse_events(events)))
    assert await e.router.handle(message("随口问问")) == "收到"
    rec = json.loads(attempts(e)[0]["attempts"])[0]
    assert rec["first_ms"] is not None and rec["input_tokens"] == 30 and rec["output_tokens"] == 5
    assert "不要记录思考" not in str(rec)


@pytest.mark.parametrize("upgrade", [True, False])
async def test_only_confirmed_questions_get_one_progress_notice(tmp_path, upgrade):
    e = setup(tmp_path)
    e.db.set_state("chat_controls", "800", {"group_delay": 0})
    replies = []

    async def complete(*args, **kwargs):
        replies.append(kwargs["reasoning_effort"])
        await asyncio.sleep(0.04)
        if upgrade and len(replies) == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "r", "type": "function", "function": {"name": DEEP_NAME, "arguments": "{}"}}
                ],
            }
        return {"role": "assistant", "content": "完成。"}

    e.router.chat.gpt_llm.complete_message = complete
    send = AsyncMock(return_value={"message_id": 655})
    await e.router.handle(message("有空说说这个吗"), send=send)
    assert send.await_count == 1 + upgrade


async def test_freshness_retry_keeps_original_upgrade_budget(tmp_path):
    e = setup(
        tmp_path,
        _completed_sse(tool_calls=[("a", DEEP_NAME, {})]),
        _completed_sse("第一份"),
        _completed_sse("重新生成"),
    )
    scope = ConversationScope(800, "group", 101)
    with track(e.settings, e.db, scope, automatic=True) as turn:
        for _ in range(2):
            await e.router.chat.reply(
                scope, 101, "测试", "怎么办", backend="gpt", auto_reply=True, defer_commit=True
            )
    assert turn.upgraded
    assert [r["reasoning"]["effort"] for r in e.gpt_requests] == ["medium", "max", "max"]


async def test_per_scope_mode_correction_and_permissions(env):
    path = "/api/workspace/reasoning/"
    with track(env.s, env.db, ConversationScope(800, "group", 101)) as turn:
        turn.choose(
            env.s, env.db, "该怎么解决", images=False, previous=False, replying_to_bot=False, reminder=False
        )
    async with client(env) as c:
        assert (await c.get(path + "101")).status_code == 401
        headers = await login(c)
        assert (await c.post(path + "101", json=DEFAULTS)).status_code == 403
        assert (await c.post(path + "999", json=DEFAULTS, headers=headers)).status_code == 403
        assert (
            await c.post(path + "private", json={**DEFAULTS, "seconds": 301}, headers=headers)
        ).status_code == 422
        assert (
            await c.post(path + "101", json={**DEFAULTS, "mode": "fixed", "fixed": "medium"}, headers=headers)
        ).status_code == 200
        assert (await c.get(path + "102")).json()["config"] == DEFAULTS
        this = (await c.get(path + "101")).json()
        assert this["config"]["fixed"] == "medium"
        row = this["stats"]["recent"][0]
        payload = {"id": row["id"], "intent": "question"}
        assert (await c.post(path + "102/correction", json=payload, headers=headers)).status_code == 404
        assert (await c.post(path + "101/correction", json=payload, headers=headers)).status_code == 200
        env.router.set_group_access(101, False)
        env.router.set_group_access(101, True)
        assert (await c.get(path + "101")).json()["stats"]["turns"] == 0
        assert not env.db.get_state(NS, "800:group:101")


@pytest.mark.parametrize("width", [1360, 375])
def test_reasoning_dashboard_browser(env, width, monkeypatch, tmp_path):
    playwright = pytest.importorskip("playwright.sync_api")
    directory(env)
    with TestClient(env.app, base_url=ORIGIN) as c, playwright.sync_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium not installed")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 860})
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.set_default_timeout(4500)

        def respond(route):
            req = route.request
            url = urlsplit(req.url)
            assert url.hostname == "admin.example"
            r = c.request(
                req.method,
                url.path + "?" + url.query,
                content=req.post_data_buffer or b"",
                headers={k: v for k, v in req.headers.items() if k.lower() not in {"host", "content-length"}},
            )
            route.fulfill(status=r.status_code, body=r.content, headers=dict(r.headers))

        page.route("**/*", respond)
        page.goto(ORIGIN + "/#global/reasoning/review")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        playwright.expect(page.get_by_text("小样本评测", exact=True)).to_be_visible()
        page.get_by_role("button", name="主人私聊", exact=True).click()
        page.get_by_label("推理模式").select_option("fixed")
        page.get_by_label("固定推理档位").select_option("xhigh")
        page.get_by_role("button", name="保存推理设置").click()
        playwright.expect(page.get_by_text("推理策略已保存。", exact=True)).to_be_visible()
        assert env.db.get_state(NS, "800:private:900")["fixed"] == "xhigh"
        from services.admin_web import reasoning
        from scripts.replay_reasoning import publish

        with track(env.s, env.db, ConversationScope(800, "private", 900)) as turn:
            turn.choose(
                env.s, env.db, "你好", images=False, previous=False, replying_to_bot=False, reminder=False
            )
            turn.completed = True

        review = page.get_by_role("button", name="分类评测与纠错")
        review.click()
        pw = playwright.expect
        pw(page.get_by_text("已保存 0 条人工标注", exact=True)).to_be_visible()
        pw(page.get_by_role("button", name="导出 labels.json")).to_have_count(0)
        pw(page.get_by_text("第 1 条", exact=False)).to_be_hidden()
        page.get_by_role("button", name="应当深度思考").click()
        pw(page.get_by_text("闲聊 → 求问 1 次", exact=True)).to_be_visible()
        page.get_by_role("button", name="这是操作指令").click()
        pw(page.get_by_text("闲聊 → 操作 1 次", exact=True)).to_be_visible()
        pw(page.get_by_role("button", name="普通闲聊即可")).to_have_count(0)
        review.click()
        pw(page.get_by_text("已保存的纠正（1）", exact=True)).to_be_visible()
        page.get_by_role("button", name="撤销纠正", exact=True).click()
        pw(page.get_by_text("已保存的纠正（0）", exact=True)).to_be_visible()
        page.get_by_text("查看标注与备用题库（可选）", exact=True).click()
        page.get_by_role("button", name="操作", exact=True).click()
        pw(page.get_by_text("已保存 1 条人工标注", exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.get_by_role("button", name="下一条", exact=True).click()
        pw(page.get_by_text("第 2 条", exact=False)).to_be_visible()
        page.get_by_role("button", name="上一条", exact=True).click()
        page.get_by_role("button", name="重新加载进度").click()
        pw(page.get_by_role("button", name="操作", exact=True)).to_have_attribute("aria-pressed", "true")
        version, key, items = reasoning._blind_set(env.s)
        with page.expect_download() as download:
            page.get_by_role("button", name="导出 labels.json").click()
        assert json.loads(download.value.path().read_text()) == {items[0][0]: "operation"}
        page.get_by_role("button", name="撤销本条", exact=True).click()
        pw(page.get_by_text("已保存 0 条人工标注", exact=True)).to_be_visible()

        # A saved partial report is independent of the unlabelled deck and daily corrections.
        expected = {items[0][0]: "operation", items[1][0]: "casual", items[2][0]: "question"}
        decisions = {
            items[n][0]: dict(predicted=prediction, route=route, ms=ms, reason="回放说明 <b>文本</b>")
            for n, (prediction, route, ms) in enumerate(
                [("question", "tool", 120), ("failed", "failed", 300), ("skipped", "skipped", None)]
            )
        }
        env.db.set_state(reasoning._REVIEW_NS, key, {"revision": 5, "choices": expected})
        publish(env.s, env.db, version, 5, decisions, model="example-model", at=12345678)
        review.click()
        pw(page.get_by_text("已保存 3 条人工标注", exact=True)).to_be_visible()
        pw(page.get_by_text("失败 1 条 · 跳过 1 条", exact=False)).to_be_visible()
        pw(page.get_by_text("求问召回率", exact=True)).to_be_visible()
        page.get_by_text("查看误判与未完成项（3）", exact=True).click()
        pw(page.get_by_text("你的标注「操作」 · 回放结果「求问」", exact=True)).to_be_visible()
        pw(page.get_by_text("回放说明 <b>文本</b>", exact=True)).to_have_count(3)
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        page.get_by_text("查看标注与备用题库（可选）", exact=True).click()
        page.get_by_role("button", name="下一条已标", exact=True).click()
        pw(page.get_by_role("button", name="闲聊", exact=True)).to_have_attribute("aria-pressed", "true")
        page.get_by_role("button", name="操作", exact=True).click()
        pw(page.get_by_text("当前标注尚无对应的模型回放结果。", exact=True)).to_be_visible()
        pw(page.get_by_text("求问召回率", exact=True)).to_have_count(0)

        # A one-row test deck still exercises the complete download.
        deck = tmp_path / "fixture.tsv"
        deck.write_text(
            "scope\tcontext\tlabel\ttext\nprivate\tplain\tquestion\t人造标签样例\n", encoding="utf8"
        )
        monkeypatch.setattr(reasoning, "_SAMPLES", deck)
        page.get_by_role("button", name="重新加载进度").click()
        pw(page.get_by_text("人造标签样例")).to_be_visible()
        page.get_by_role("button", name="闲聊", exact=True).click()
        with page.expect_download() as download:
            page.get_by_role("button", name="导出 labels.json").click()
        assert download.value.suggested_filename == "labels.json"
        assert json.loads(download.value.path().read_text()) == {"1": "casual"}
        with track(env.s, env.db, ConversationScope(800, "group", 101)) as turn:
            turn.choose(
                env.s, env.db, "你好", images=False, previous=False, replying_to_bot=False, reminder=True
            )
            turn.completed = True
        page.evaluate("window.location.hash='#group/101/reasoning'")
        pw(page.get_by_label("推理模式")).to_have_value("smart")
        page.get_by_text("查看最近分类与纠正记录", exact=True).click()
        page.get_by_role("button", name="普通闲聊即可").click()
        pw(page.get_by_text("群 101 · 操作 → 闲聊", exact=True)).to_be_visible()
        page.evaluate("window.location.hash='#global/reasoning/review'")
        pw(page.get_by_text("操作 → 闲聊 1 次", exact=True)).to_be_visible()
        page.get_by_role("button", name="撤销纠正", exact=True).click()
        pw(page.get_by_text("已保存的纠正（0）", exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        assert not errors
        browser.close()


def test_offline_suite_never_treats_routing_only_as_model_results():
    from scripts.eval_reasoning import samples, evaluate

    rows = samples()
    assert len(rows) == len({v["text"] for v in rows.values()}) == 200
    result = evaluate(rows)
    assert result["labels"] == {"casual": 80, "question": 100, "operation": 20}
    assert "accepted" not in result and "recall" not in result and result["needs_model"]
    labels = {k: r["label"] for k, r in rows.items()}
    assert not evaluate(rows, predictions=labels)["accepted"]
    with pytest.raises(ValueError):
        evaluate(rows, predictions={"1": "casual"})
    predictions = {k: "failed" if v == "question" else v for k, v in labels.items()}
    assert not evaluate(rows, labels=labels, predictions=predictions)["accepted"]


async def test_malformed_upgrade_in_same_batch_cannot_trigger_action(tmp_path, monkeypatch):
    e = setup(
        tmp_path,
        _completed_sse(tool_calls=[("u", DEEP_NAME, {"argument": "bad"}), ("a", "remember_private", {})]),
        _completed_sse("无法处理"),
    )

    async def prepare(req):
        req.personal = {"epoch": 1}

    e.router.personal = e.router.chat.personal = SimpleNamespace(handle=prepare, valid=lambda req: True)
    tool = SimpleNamespace(
        prompt=lambda: "",
        call=AsyncMock(return_value={"ok": True, "receipt": "已保存。"}),
        specs=[
            {
                "type": "function",
                "function": {"name": "remember_private", "parameters": {"type": "object", "properties": {}}},
            }
        ],
    )
    monkeypatch.setitem(
        sys.modules, "packages.core.personal_tools", SimpleNamespace(get_tools=lambda *a: tool)
    )
    assert await e.router.handle(message("帮我记住偏好", group=False)) == "无法处理"
    tool.call.assert_not_awaited()
    for req in e.gpt_requests:
        assert "web_search" not in [t.get("type") for t in req.get("tools", [])]


async def test_budget_revocation_prevents_retries_and_preserves_transport_counters(tmp_path, monkeypatch):
    from packages.core.agent_metrics import BudgetExceeded

    e = setup(tmp_path, _completed_sse("不能发送"))
    guard = AsyncMock(side_effect=BudgetExceeded)
    monkeypatch.setattr("packages.core.chatgpt_llm.before_gpt", guard)
    with pytest.raises(BudgetExceeded):
        await e.router.handle(message("帮我分析一下这件事"))
    assert not e.gpt_requests
    assert json.loads(attempts(e)[0]["attempts"]) == []


async def test_recall_protected_if_personal_policy_revoked_during_upgrade(tmp_path, monkeypatch):
    e = setup(tmp_path)
    current = True

    async def prepare(req):
        req.personal = {"epoch": 1}

    e.router.personal = e.router.chat.personal = SimpleNamespace(handle=prepare, valid=lambda req: current)
    tool = SimpleNamespace(prompt=lambda: "未过期", specs=[])
    monkeypatch.setitem(
        sys.modules, "packages.core.personal_tools", SimpleNamespace(get_tools=lambda *a: tool)
    )

    async def complete(*args, **kwargs):
        nonlocal current
        current = False
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "a", "type": "function", "function": {"name": DEEP_NAME, "arguments": "{}"}}
            ],
        }

    client = AsyncMock(side_effect=complete)
    e.router.chat.gpt_llm.complete_message = client
    send = AsyncMock()
    assert await e.router.handle(message("随口问问", group=False), send=send) is None
    client.assert_awaited_once()
    send.assert_not_awaited()


@pytest.mark.parametrize("group", [True, False])
async def test_forbidden_network_carries_over_to_deep_reasoning(tmp_path, group):
    e = setup(
        tmp_path,
        _completed_sse(tool_calls=[("1", DEEP_NAME, {})]),
        _completed_sse(tool_calls=[("2", "read_webpage", {"url": "https://example.org/test"})]),
        _completed_sse("离线结论"),
    )
    e.settings.websearch_auto = e.settings.websearch_enabled = True
    e.router.link_reader.read = AsyncMock()
    req = message("禁止联网，说说 https://example.org/test 的域名", group=group)
    assert await e.router.handle(req) == "离线结论"
    e.router.link_reader.read.assert_not_awaited()
    assert [x["reasoning"]["effort"] for x in e.gpt_requests] == ["medium", "max", "max"]
    for body in e.gpt_requests:
        assert not any(
            t.get("type", "").startswith("web_search") or t.get("name") == "read_webpage"
            for t in body.get("tools", [])
        )


async def test_upgrade_reuses_tool_result_with_new_call_id_and_argument_order(tmp_path):
    name = "hltv_veto"
    e = setup(
        tmp_path,
        _completed_sse(tool_calls=[("list", "load_hltv_tools", {})]),
        _completed_sse(tool_calls=[("1", name, {"a": 1, "b": 2})]),
        _completed_sse(tool_calls=[("2", DEEP_NAME, {})]),
        _completed_sse(tool_calls=[("3", name, {"b": 2, "a": 1})]),
        _completed_sse(tool_calls=[("4", name, {"a": 2, "b": 2})]),
        _completed_sse("选图结果"),
    )
    e.settings.cs_enabled = True
    e.router.chat.hltv_mcp = SimpleNamespace(
        enabled=True,
        tools=AsyncMock(
            return_value=[
                {
                    "type": "function",
                    "function": {"name": name, "parameters": {"type": "object", "properties": {}}},
                }
            ]
        ),
        call=AsyncMock(return_value={"ok": True, "status": "pending"}),
    )
    assert await e.router.handle(message("查一下选图结果")) == "选图结果"
    calls = e.router.chat.hltv_mcp.call.await_args_list
    assert [c.args[1] for c in calls] == [{"a": 1, "b": 2}, {"a": 2, "b": 2}]
    outputs = {
        row["call_id"]: row["output"]
        for row in e.gpt_requests[-1]["input"]
        if row["type"] == "function_call_output"
    }
    assert outputs["1"] == outputs["3"] and "pending" in outputs["3"]


async def test_blind_review_is_owner_bound_persistent_and_does_not_seed_labels(env):
    from scripts.eval_reasoning import evaluate, samples

    path = "/api/workspace/reasoning/review/"
    rows = samples()
    ids = {r["text"]: i for i, r in rows.items()}
    expected = {}
    async with client(env) as c:
        assert (await c.get(path + "items")).status_code == 401
        assert (await c.get(path + "labels.json")).status_code == 401
        headers = await login(c)
        info = (await c.get(path + "items")).json()
        assert info["done"] == 0 and len(info["items"]) == 200
        assert set(info) == {"version", "revision", "done", "items", "report"}
        assert info["report"] is None
        assert all(
            set(r) == {"scope", "text", "context", "choice"} and r["choice"] is None for r in info["items"]
        )
        order = [ids[r["text"]] for r in info["items"]]
        assert set(order) == set(rows) and order != list(rows)
        body = {"index": 0, "version": info["version"], "revision": info["revision"], "choice": "casual"}
        assert (await c.post(path + "items", json=body, headers={"Origin": ORIGIN})).status_code == 403
        for invalid in (
            {"index": -1},
            {"index": True},
            {"index": 200},
            {"choice": "direct"},
            {"label": "question"},
        ):
            assert (
                await c.post(path + "items", json={**body, **invalid}, headers=headers)
            ).status_code == 422
        assert (await c.get(path + "labels.json")).status_code == 409
        for n, i in enumerate(order):
            expected[i] = ("casual", "question", "operation")[n % 3]
            response = await c.post(
                path + "items",
                json={**body, "index": n, "revision": n, "choice": expected[i]},
                headers=headers,
            )
            assert response.json() == {"revision": n + 1, "done": n + 1}
        assert (await c.post(path + "items", json=body, headers=headers)).status_code == 409
        saved = (await c.get(path + "items")).json()
        assert [r["choice"] for r in saved["items"]] == [expected[k] for k in order]
        answer = await c.get(path + "labels.json")
        assert answer.headers["content-disposition"] == 'attachment; filename="labels.json"'
        assert answer.json() == expected
        assert evaluate(rows, labels=answer.json())["reviewed_labels"]
        env.s.owner_qq = 901
        assert (await c.get(path + "items")).json()["done"] == 0
        assert (await c.get(path + "labels.json")).status_code == 409
        assert env.db.get_state(NS, "800") is None
