"""Owner relay controls in Chromium, with synthetic groups and no QQ or model traffic."""

import asyncio
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from packages.core.relay_art import ART_STANDARD, ILLUSTRATION_STANDARD
from packages.core.relay_v2 import FUN_STANDARD
from test_admin_management import ORIGIN, PASSWORD, env as env
from test_admin_workspace import directory


def material(index):
    chats = [
        ["明早的课程几点开始？", "八点。", "那我定个八点半的闹钟，刚好赶上第二节。"],
        [],
        ["你这张梗图怎么是空白的？", "这是我复习一周后，考试时脑子里的内容。"],
    ]
    nodes = [{"speaker": str(i % 2), "text": line, "images": []} for i, line in enumerate(chats[index])]
    return {
        "id": str(index),
        "gid": "103",
        "kind": "image" if index == 1 else "forward",
        "at": 1800000000 - index * 60,
        "name": "小蓝",
        "nodes": nodes or [{"speaker": "1", "text": "", "images": ["p", "q"]}],
    }


@contextmanager
def console(env, width, answer=None, state=None, items=None):
    directory(env)
    pw = pytest.importorskip("playwright.sync_api")
    errors = []
    with TestClient(env.app, base_url=ORIGIN) as client, pw.sync_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium unavailable")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 840}, timezone_id="America/New_York")
        page.set_default_timeout(5000)
        page.clock.install()
        page.on("pageerror", lambda error: errors.append(str(error)))

        def route(r):
            req = r.request
            assert req.url.startswith(ORIGIN + "/")
            url = urlsplit(req.url)
            if answer and url.path.startswith("/api/workspace/relay"):
                action = url.path.removeprefix("/api/workspace/relay").strip("/")
                if not action:
                    return r.fulfill(json=state)
                if action == "items":
                    query = parse_qs(url.query)
                    matched = [i for i in items if not query.get("kind") or i["kind"] == query["kind"][0]]
                    if category := query.get("category"):
                        matched = [i for i in matched if i.get("display_category") == category[0]]
                    if review_status := query.get("review_status"):
                        matched = [i for i in matched if i.get("review_status") == review_status[0]]
                    assert req.method == "GET"
                    scored = [item for item in matched if item.get("review", {}).get("score") is not None]
                    order = query["sort"][0]
                    assert order in ("score_desc", "score_asc", "recent")
                    if order != "recent":
                        scored.sort(key=lambda item: item["review"]["score"], reverse=order == "score_desc")
                        matched = scored + [item for item in matched if item not in scored]
                    return r.fulfill(json={"items": matched, "total": len(matched), "reviewed": len(scored)})
                if action == "image/103/sketch":
                    return r.fulfill(
                        content_type="image/svg+xml",
                        body="""<svg xmlns="http://www.w3.org/2000/svg" width="160" height="110">
                      <rect width="160" height="110" fill="#433e73"/>
                      <circle cx="105" cy="29" r="21" fill="#fce7d4"/>
                      <path d="M0 74L54 33 94 67 121 45 160 78V110H0Z" fill="#9778bf"/>
                      <path d="M0 72L36 58 74 86 115 60 160 83V110H0Z" fill="#653e89"/>
                      <path d="M0 81L43 94 88 90 160 74V110H0Z" fill="#241b49"/>
                    </svg>""",
                    )
                if action in ("image/103/p", "image/103/q"):
                    return r.fulfill(
                        content_type="image/svg+xml",
                        body="""<svg xmlns="http://www.w3.org/2000/svg" width="160" height="98">
                          <rect width="160" height="98" fill="#d9ecfd"/>
                          <text x="10" y="20" fill="#234974" font-size="12">本周补选安排</text>
                          <path d="M10 35H150M10 56H150M10 77H150" stroke="#b0c9e4" stroke-width="16"/>
                          <path d="M10 35H62M55 56H119M92 77H150" stroke="#3c7abf" stroke-width="16"/>
                        </svg>""",
                    )
                assert req.method == "POST" and req.headers["x-csrf-token"]
                return r.fulfill(json=answer(action, req.post_data_json))
            headers = {k: v for k, v in req.headers.items() if k not in {"host", "content-length"}}
            res = client.request(req.method, req.url, headers=headers, content=req.post_data_buffer)
            r.fulfill(status=res.status_code, headers=dict(res.headers), body=res.content)

        page.route("**/*", route)
        page.goto(ORIGIN + "/#groups")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        app, d = page.locator(".relay"), page.locator("dialog[open]")
        page.locator(".group-card").first.wait_for()

        def tab(name):
            page.locator("#workspace-tabs").get_by_role("link", name=name, exact=True).click()
            app.wait_for()

        def click(name, within=app):
            within.get_by_role("button", name=name, exact=True).click()

        def fit(name):
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            assert page.evaluate("""Array.from(document.querySelectorAll('dialog[open],.relay,.relay-item'))
                .every(e=>e.scrollWidth<=e.clientWidth)""")
            if folder := os.getenv("KURISU_RELAY_SCREENSHOTS"):
                if name in ("library", "blind", "results", "review"):
                    height = page.evaluate("document.documentElement.scrollHeight")
                    page.set_viewport_size({"width": width, "height": height})
                    page.evaluate("window.scrollTo(0,0)")
                page.screenshot(path=Path(folder) / f"relay-{width}-{name}.png", animations="disabled")
                page.set_viewport_size({"width": width, "height": 840})

        yield page, app, d, tab, click, fit
        assert not errors
        browser.close()


@pytest.mark.parametrize("width", [375, 1360])
def test_relay_center(env, width):
    pw = pytest.importorskip("playwright.sync_api")
    state = {
        "groups": [
            {"id": "101", "name": "资料分享", "joined": True, "allowed": True},
            {"id": "102", "name": "技术交流", "joined": True, "allowed": True},
            {"id": "103", "name": "选课互助", "joined": True, "allowed": False},
            {"id": "104", "name": "已退出群", "joined": False, "allowed": True},
        ],
        "sources": [],
        "rules": [],
        "stats": dict(
            count=3,
            bytes=9000,
            prefiltered=37,
            today_collected=3,
            today_sent=0,
            today_scored=2,
            today_skipped=1,
        ),
        "blind": dict(
            running=False, total=20, ready=0, voted=0, model="", report="", current=None, results=None
        ),
        "probe": {},
        "jobs": [],
        "picks": [],
        "deliveries": [],
    }
    items = [material(i) for i in range(3)]
    operations = set()
    art_sample = dict(items[1], id="art1", nodes=[dict(images=["sketch"], speaker="群友 A", text="")])
    context = {
        "before": [{"speaker": "群友 A", "text": "刚才谁说还有三节课可以选？"}],
        "after": [{"speaker": "群友 B", "text": "看完额度提醒，发现剩下的是三分钟。"}],
    }
    with_context = False

    def answer(action, body):
        op = UUID(body.pop("operation_id"))
        assert op not in operations
        operations.add(op)
        if action == "source":
            assert body["confirmed"] and body["gid"] == "103"
            state["sources"] = [{**body, "rev": body["rev"] + 1}]
        elif action == "backfill":
            assert body == {"gid": "103", "count": 500}
        elif action == "rule":
            rule = body["rule"]
            saved = {**rule, "id": rule["id"] or "r" + str(len(state["rules"]) + 1), "rev": rule["rev"] + 1}
            state["rules"] = [r for r in state["rules"] if r["id"] != saved["id"]] + [saved]
        elif action == "trial":
            state["picks"] = [
                dict(
                    id="t1",
                    lane="fun",
                    category="合并转发",
                    rule="r1",
                    status="trial",
                    ids=["0"],
                    items=items[:1],
                    at=1800000000,
                )
            ]
        elif action == "probe":
            state["probe"] = dict(available=True, vision=True, detail="已探测")
        elif action == "blind_start":
            if width == 375 or state["blind"]["ready"]:
                assert body == {"history_source": "103", "confirmed": True}
            else:
                assert body == {}
            state["blind"].update(running=True, history_source=body.get("history_source"))
            if not state["blind"]["ready"]:
                state["blind"].update(ready=19, voted=19, pool=dict(available=0, waiting=0, history=4))
        elif action == "vote":
            assert body == {"id": "round20", "vote": "a"}
            metric = dict(wins=8, ms=201, p95=450, errors=0, tokens=None, calls=20, daily=80)
            report = dict(qwen=metric, gpt=metric, both=2, neither=2, same=2)
            report["examples"] = [
                dict(id="id", vote="neither", qwen={"items": items[:1]}, gpt={"items": items[2:]})
            ]
            state["blind"].update(voted=20, current=None, running=False, results=report)
        elif action == "select_model":
            state["blind"]["model"] = body["model"]
        elif action == "preview":
            if "pick_id" in body:
                if body["pick_id"] == "ctx":
                    assert body == {"ids": ["1"], "targets": ["101"], "pick_id": "ctx"}
                    sample = {
                        **items[1],
                        "context": context if with_context else None,
                        "nodes": [dict(items[1]["nodes"][0], speaker="群友 B", images=["p"])],
                    }
                elif body["pick_id"] == "album":
                    assert body == {"ids": ["album1"], "targets": ["102"], "pick_id": "album"}
                    return dict(
                        token="preview-only", targets=body["targets"], message="核对目标",
                        delivery_mode="images_only", items=[dict(art_sample, id="album1")],
                    )
                else:
                    assert body == {"ids": ["art1"], "targets": ["102"], "pick_id": "art"}
                    sample = art_sample
                return dict(token="preview-only", items=[sample], targets=body["targets"], message="核对目标")
            assert body == {"ids": ["0"], "targets": ["101"]}
            anonymous = [
                {
                    "nodes": [
                        dict(n, speaker="群友 A" if n["speaker"] == "0" else "群友 B") for n in i["nodes"]
                    ],
                    "gid": i["gid"],
                    "kind": i["kind"],
                }
                for i in items[:1]
            ]
            anonymous[0]["nodes"][0]["text"] += " <b>原文</b>"
            return dict(token="once", items=anonymous, targets=["101"], message="匿名投递")
        elif action == "send":
            assert body == {"token": "once", "confirmed": True}
            state["deliveries"] = [dict(gid="103", target="101", status="uncertain", count=1, at=1800000000)]
        elif action == "exclude":
            assert body["ids"] == ["0", "1"]
            for i in items[:2]:
                i["excluded"] = body["excluded"]
        elif action == "delete":
            assert body["ids"] == ["0", "1"]
            del items[:2]
        elif action == "clear":
            state["sources"] = []
        else:
            pytest.fail(action)
        return {"message": "操作已受理"}

    with console(env, width, answer, state, items) as (page, app, d, tab, click, fit):
        tab("搬屎中心")
        pw.expect(app).to_contain_text("禁止发送")
        pw.expect(app).to_contain_text("本地预筛跳过 37 条候选")
        fit("overview")
        tab("来源群")
        pw.expect(app).not_to_contain_text("已退出群")
        source = app.locator(".relay-row").filter(has_text="选课互助")
        click("开启采集", source)
        pw.expect(d.get_by_role("button", name="确认开启")).to_be_disabled()
        d.get_by_label("我已告知").check()
        d.get_by_label("允许向 Qwen 与 GPT 发送脱敏文字").check()
        pw.expect(d).to_contain_text("新采集和手动补拉的素材会自动评分，不调用 GPT")
        pw.expect(d).to_contain_text("每条最多发送 5 张预览图")
        pw.expect(d).to_contain_text("评分仅供审阅")
        fit("consent")
        click("确认开启", d)
        pw.expect(source).to_contain_text("采集中")
        assert state["sources"][0]["models"] and not state["sources"][0]["images"]
        click("补拉历史", source)
        pw.expect(d).to_contain_text("手动补拉的素材会自动评分")
        d.get_by_label("消息数量").select_option("500")
        click("开始补拉", d)
        d.wait_for(state="hidden")
        tab("素材库")
        app.get_by_label("第 1 条").check()
        pw.expect(app.get_by_role("button", name="预览发送")).to_be_disabled()
        pw.expect(app).to_contain_text("素材库暂存候选，入库不代表入选")
        assert app.get_by_label("消息类型").locator("option").evaluate_all("rows=>rows.map(r=>r.value)") == [
            "",
            "forward",
            "image",
        ]
        app.get_by_label("消息类型").select_option("image")
        click("筛选")
        pw.expect(app.locator(".relay-item")).to_have_count(1)
        pw.expect(app.locator(".relay-photo")).to_have_count(2)
        app.locator(".relay-photo").last.click()
        pw.expect(d.locator("img")).to_be_visible()
        click("关闭", d)
        tab("转发规则")
        click("新建规则")
        d.get_by_label("规则名称").fill("聊天反转")
        d.get_by_label("选课互助").check()
        d.get_by_label("资料分享").check()
        d.get_by_label("技术交流").check()
        standard = d.get_by_label("自然语言筛选标准").input_value()
        assert standard == FUN_STANDARD
        pw.expect(d).to_contain_text("按需补充上下文")
        pw.expect(d).not_to_contain_text("引用次数")
        d.get_by_label("合并转发", exact=True).check()
        d.get_by_label("包含关键词").fill("选课，课表")
        pw.expect(d.get_by_label("保存后启用自动转发")).to_be_disabled()
        fit("rule")
        click("保存规则", d)
        pw.expect(app).to_contain_text("聊天反转")
        rule = state["rules"][0]
        assert not rule["enabled"] and rule["threshold"] == 75 and rule["delay"] == 60 and rule["hourly"] == 6
        assert rule["lane"] == "fun" and rule["kinds"] == ["forward"] and "replies" not in rule
        assert rule["targets"] == ["101", "102"] and rule["keywords"] == ["选课", "课表"]
        click("试运行")
        pw.expect(app).to_contain_text("聊天反转")
        tab("AI 精选")
        pw.expect(app).to_contain_text("未评分")
        pw.expect(app).to_contain_text("试运行 · 未投递")
        tab("模型盲测")
        click("重新探测")
        pw.expect(app).to_contain_text("已探测")
        pw.expect(app).to_contain_text("文字盲测只使用已打包的聊天记录")
        pw.expect(app).to_contain_text("纯反应表情不转发，有独立梗或槽点的表情可选")
        if width == 375:
            click("从暂存库取样")
            click("确认取样", d)
        else:
            click("开始对比")
            click("确认开始", d)
        pw.expect(app).to_contain_text("已生成 19 组")
        pw.expect(app).to_contain_text("当前范围暂无可用素材")
        pw.expect(app).to_contain_text("范围外未用历史 4 条")
        pw.expect(app).not_to_contain_text("恢复对比")
        pw.expect(app).not_to_contain_text("继续对比")
        if width == 375:
            pw.expect(app).to_contain_text("选课互助 · 103 的暂存和新消息")
            state["blind"].update(running=False)
            page.clock.fast_forward(5100)
            click("继续对比")
            pw.expect(d).to_contain_text("选课互助")
            click("确认开始", d)
            pw.expect(app).to_contain_text("每 5 秒自动更新")
        else:
            pw.expect(app).to_contain_text("所有已授权来源群的新消息")
        state["blind"]["pool"]["settling"] = 3
        page.clock.fast_forward(5100)
        pw.expect(app).to_contain_text("3 条新素材未满 30 秒")
        pw.expect(app).not_to_contain_text("当前范围暂无可用素材")
        state["blind"].update(
            report="模型忙", retry_at=1800000000, pool=dict(available=0, waiting=2, history=4)
        )
        page.clock.fast_forward(5100)
        pw.expect(app).to_contain_text("模型忙")
        pw.expect(app).to_contain_text("等待重试 2 条")
        pw.expect(app).to_contain_text("北京时间）起自动重试")
        pw.expect(app).not_to_contain_text("当前范围暂无可用素材")
        state["blind"].update(retry_at=0)
        current = dict(
            id="round20",
            a={"items": items[:1], "category": "合并转发"},
            b={"items": items[2:], "category": "涩图"},
            items=items[::2],
        )
        if width == 375:
            current.update(a={"items": []}, b={"items": []}, images_omitted=True)
        state["blind"].update(
            ready=20, current=current, report="已生成全部对比组", pool=dict(available=2, waiting=0, history=4)
        )
        page.clock.fast_forward(5100)
        pw.expect(app).to_contain_text("第 20 组")
        if width == 375:
            pw.expect(app).to_contain_text("双方均跳过本组全部素材")
            pw.expect(app).to_contain_text("本组只比较文字，图片未发送给模型")
            pw.expect(app.locator("details").get_by_text("明早的课程几点开始？")).to_be_visible()
        else:
            pw.expect(app).not_to_contain_text("双方均跳过")
            pw.expect(app.locator(".relay-option").get_by_text("屎", exact=True)).to_be_visible()
            pw.expect(app.locator(".relay-option").get_by_text("涩图", exact=True)).to_be_visible()
        fit("blind")
        click("从暂存库取样")
        pw.expect(d).to_contain_text("保留已投票")
        if width == 1360:
            click("确认取样", d)
            pw.expect(app).to_contain_text("选课互助 · 103 的暂存和新消息")
            pw.expect(app).to_contain_text("已投票 19 / 20")
            pw.expect(app).to_contain_text("第 20 组")
            app.locator("summary").click()
        else:
            click("关闭", d)
        vote = app.get_by_role("button", name="选 A")
        vote.focus()
        state["blind"].update(report="等待投票")
        page.clock.fast_forward(5100)
        pw.expect(app).to_contain_text("等待投票")
        pw.expect(vote).to_be_focused()
        pw.expect(app.locator("details")).to_have_attribute("open", "")
        click("选 A")
        pw.expect(app).to_contain_text("盲测结果")
        pw.expect(app).to_contain_text("Token 用量未返回")
        app.locator("summary").click()
        pw.expect(app).to_contain_text("当时投票 · 都不好")
        fit("results")
        click("选择 Qwen")
        click("确认选择", d)
        pw.expect(app).to_contain_text("已选 Qwen")
        tab("转发规则")
        click("启用")
        click("确认启用", d)
        pw.expect(app).to_contain_text("已开启")
        click("编辑")
        pw.expect(d.get_by_label("保存后启用自动转发")).to_be_checked()
        d.get_by_label("精选分类").select_option("art")
        pw.expect(d.get_by_label("保存后启用自动转发")).not_to_be_checked()
        pw.expect(d.get_by_label("保存后启用自动转发")).to_be_disabled()
        pw.expect(d.get_by_label("资料分享")).not_to_be_checked()
        pw.expect(d.get_by_label("技术交流")).not_to_be_checked()
        assert "非露骨" in d.get_by_label("自然语言筛选标准").input_value()
        click("保存规则", d)
        pw.expect(d).to_contain_text("请勾选来源群和目标群")
        d.get_by_label("技术交流").check()
        click("保存规则", d)
        pw.expect(d).to_contain_text("请先为所选来源群授权模型筛选及图片外发")
        d.get_by_label("精选分类").select_option("fun")
        pw.expect(d.get_by_label("技术交流")).not_to_be_checked()
        pw.expect(d.get_by_label("自然语言筛选标准")).to_have_value(standard)
        click("关闭", d)
        state["sources"][0]["images"] = True
        tab("来源群")
        tab("转发规则")
        click("新建规则")
        d.get_by_label("规则名称").fill("画集")
        d.get_by_label("精选分类").select_option("art")
        d.get_by_label("选课互助").check()
        d.get_by_label("技术交流").check()
        portraits = d.get_by_label("同时接收成人 Cosplay")
        albums = d.get_by_label("允许合并转发中的单图或多图")
        pw.expect(portraits).not_to_be_checked()
        pw.expect(albums).to_be_disabled()
        fit("art-rule")
        click("保存规则", d)
        pw.expect(app).to_contain_text("画集")
        first, second = state["rules"]
        assert first["lane"] == "fun" and second["lane"] == "art"
        assert first["sources"] == second["sources"] == ["103"]
        assert first["targets"] == ["101", "102"] and second["targets"] == ["102"]
        assert second["kinds"] == ["image"]
        assert not second["art_portraits"] and not second["art_albums"]
        pw.expect(app.get_by_text("涩图", exact=True)).to_be_visible()
        pw.expect(app).to_contain_text("仅接收二次元插画")
        click("编辑", app.locator(".relay-row").filter(has_text="画集"))
        text = d.get_by_label("自然语言筛选标准")
        original = text.input_value()
        portraits.check()
        pw.expect(d.get_by_label("精选分类").locator("option")).to_have_text(["屎", "涩图"])
        expanded = text.input_value()
        assert expanded == ART_STANDARD and original == ILLUSTRATION_STANDARD
        albums.check()
        portraits.uncheck()
        pw.expect(albums).to_be_disabled()
        pw.expect(albums).not_to_be_checked()
        pw.expect(text).to_have_value(original)
        text.fill("自定义构图标准")
        portraits.check()
        pw.expect(text).to_have_value("自定义构图标准")
        albums.check()
        fit("art-extended")
        click("保存规则", d)
        pw.expect(app).to_contain_text("允许打包图集")
        updated = state["rules"][1]
        assert updated["standard"] == "自定义构图标准"
        assert updated["art_portraits"] and updated["art_albums"]
        assert updated["kinds"] == ["image", "forward"]
        for key in ("sources", "targets", "threshold", "intake_threshold", "delay", "hourly", "enabled"):
            assert updated[key] == second[key]
        state["picks"] += [
            dict(
                id="ctx",
                lane="fun",
                category="屎",
                context_required=True,
                rule="r1",
                status="queued",
                ids=["1"],
                items=[dict(items[1], context=context)],
                at=1800000000,
                score=89,
            ),
            dict(
                id="art",
                lane="art",
                category="插画",
                rule="画集",
                rule_id="r2",
                status="trial",
                ids=["art1"],
                items=[art_sample],
                at=1800000000,
                score=91,
            ),
            dict(
                id="album",
                lane="art",
                category="涩图",
                is_portrait=True,
                rule="画集",
                rule_id="r2",
                status="trial",
                ids=["album1"],
                items=[dict(
                    art_sample, id="album1", kind="forward", art_album=True, delivery_mode="images_only",
                    nodes=[dict(speaker="群友 A", text="打包附言", images=["sketch"])],
                )],
                at=1800000000,
            ),
            dict(
                id="pending",
                lane="art",
                category="涩图",
                review_status="pending",
                is_portrait=True,
                rule_id="r2",
                status="trial",
                ids=["pending1"],
                items=[dict(art_sample, id="pending1")],
                at=1800000000,
            ),
            dict(
                id="not-album",
                lane="art",
                category="普通对话",
                rule="画集",
                rule_id="r2",
                status="trial",
                ids=["0"],
                items=[material(0)],
                at=1800000000,
            ),
        ]
        tab("AI 精选")
        pw.expect(app).to_contain_text("正式精选 · 已排队")
        pw.expect(app).to_contain_text("试运行 · 未投递")
        pw.expect(app).not_to_contain_text("画集")
        screenshot = app.locator(".workspace-card").filter(has_text="正式精选 · 已排队")
        pw.expect(screenshot.get_by_text("屎", exact=True)).to_be_visible()
        pw.expect(screenshot).not_to_contain_text("上下文截图")
        pw.expect(screenshot.locator(".relay-context")).to_have_count(2)
        click("预览发送", screenshot)
        d.get_by_label("资料分享").check()
        click("生成预览", d)
        pw.expect(d).to_contain_text("缺少关联讨论")
        pw.expect(d.get_by_role("button", name="确认发送")).to_have_count(0)
        with_context = True
        click("生成预览", d)
        pw.expect(d).to_contain_text("匿名讨论 · 截图后")
        assert d.locator(".relay-content").evaluate("e=>[...e.children].map(n=>n.tagName)") == [
            "BLOCKQUOTE",
            "DIV",
            "BLOCKQUOTE",
        ]
        fit("context")
        click("关闭", d)
        app.get_by_role("tab", name="涩图", exact=True).click()
        pw.expect(app).to_contain_text("画集")
        pw.expect(app).not_to_contain_text("上下文截图")
        pw.expect(app).to_contain_text("打包图集")
        pw.expect(app.locator(".workspace-card").get_by_text("涩图", exact=True)).to_have_count(2)
        pw.expect(app).not_to_contain_text("成人Cosplay")
        pw.expect(app).not_to_contain_text("普通对话")
        pw.expect(app.get_by_role("button", name="预览发送")).to_have_count(2)
        fit("art")
        album = app.locator(".workspace-card").filter(has_text="打包附言")
        pw.expect(album).to_contain_text("仅发全部原图")
        click("预览发送", album)
        d.get_by_label("技术交流").check()
        click("生成预览", d)
        pw.expect(d).to_contain_text("核对匿名内容")
        pw.expect(d).to_contain_text("仅发全部原图")
        pw.expect(d).not_to_contain_text("打包附言")
        pw.expect(d.get_by_role("img")).to_have_count(1)
        click("关闭", d)
        click("预览发送", app.locator(".workspace-card").filter(has_text="91 分"))
        d.get_by_label("技术交流").check()
        click("生成预览", d)
        pw.expect(d).to_contain_text("涩图 → 技术交流")
        click("关闭", d)
        app.get_by_role("tab", name="屎", exact=True).click()
        pw.expect(screenshot.locator(".relay-context")).to_have_count(2)
        tab("素材库")
        app.get_by_label("第 1 条").check()
        app.get_by_label("第 3 条").check()
        click("连续选择")
        pw.expect(app.get_by_label("第 2 条")).to_be_checked()
        pw.expect(app.get_by_role("button", name="预览发送")).to_be_disabled()
        click("取消选择")
        app.get_by_label("第 1 条").check()
        fit("library")
        click("预览发送")
        pw.expect(d).to_contain_text("素材库 · 未分类")
        click("生成预览", d)
        pw.expect(d).to_contain_text("请选择 1 至 10 个目标群")
        pw.expect(d).not_to_contain_text("已退出群")
        pw.expect(d).not_to_contain_text("选课互助")
        d.get_by_label("资料分享").check()
        click("生成预览", d)
        pw.expect(d).to_contain_text("<b>原文</b>")
        pw.expect(d).to_contain_text("群友 A")
        pw.expect(d).not_to_contain_text("小蓝")
        pw.expect(d.locator("b")).to_have_count(0)
        assert not state["deliveries"]
        fit("preview")
        click("确认发送", d)
        d.wait_for(state="hidden")
        tab("投递记录")
        pw.expect(app).to_contain_text("送达未知")
        tab("素材库")
        app.get_by_label("第 1 条").check()
        app.get_by_label("第 2 条").check()
        click("排除")
        pw.expect(app.get_by_text("已排除", exact=True)).to_have_count(2)
        app.get_by_label("第 1 条").check()
        app.get_by_label("第 2 条").check()
        click("删除")
        click("确认删除", d)
        pw.expect(app.locator(".relay-item")).to_have_count(1)
        tab("来源群")
        click("暂停采集", source)
        click("确认暂停", d)
        pw.expect(source).to_contain_text("已暂停")
        click("撤权并清空", source)
        click("确认清空", d)
        pw.expect(source).to_contain_text("未开启")
        page.locator("#logout").click()
        page.locator("#login-view").wait_for()
        assert "选课互助" not in page.content()


def test_relay_local_actions(env):
    """Exercise the real routes, SQLite cache and local-only trial worker."""
    pw = pytest.importorskip("playwright.sync_api")
    store = env.router.relay
    store.ai.pick = AsyncMock(side_effect=AssertionError("local trial must not contact a model"))
    with console(env, 375) as (page, app, d, tab, click, fit):
        page.keyboard.press("Control+k")
        page.locator(".jump-dialog input").fill("搬屎中心")
        page.locator(".jump-result").filter(has_text="搬屎中心").click()
        pw.expect(app).to_contain_text("禁止发送")
        tab("来源群")
        source = app.locator(".relay-row").filter(has_text="测试群 103")
        click("开启采集", source)
        pw.expect(d.get_by_label("允许向 Qwen 与 GPT 发送图片")).to_be_disabled()
        d.get_by_label("我已告知").check()
        click("确认开启", d)
        pw.expect(source).to_contain_text("采集中")
        assert not store.source(103)["models"]
        assert not next(g["allowed"] for g in store.view()["groups"] if g["id"] == "103")
        tab("转发规则")
        click("新建规则")
        d.get_by_label("规则名称").fill("资料分享")
        d.get_by_label("测试群 103").check()
        d.get_by_label("测试群 101").check()
        fit("draft")
        click("保存规则", d)
        pw.expect(app).to_contain_text("资料分享")
        assert store.view()["rules"][0]["enabled"] is False
        click("试运行")
        pw.expect(page.locator("#workspace-notice")).to_contain_text("排队")
        tab("概览")
        pw.expect(app).to_contain_text("规则试运行")
        assert store.view()["jobs"][0]["status"] == "queued"
        assert not store.view()["deliveries"]
        item = dict(
            material(0), at=time.time(), mid="456", uid="200", reply="", historical=False, incomplete=False
        )
        assert store.cache.save(item, {}, lambda: True) == "saved"
        tab("素材库")
        pw.expect(app).to_contain_text("明早的课程")
        app.get_by_label("关键词").fill("不匹配")
        click("筛选")
        pw.expect(app).to_contain_text("没有匹配的素材")
        app.get_by_label("关键词").fill("课程")
        click("筛选")
        app.get_by_label("第 1 条").check()
        click("排除")
        pw.expect(app).to_contain_text("已排除")
        app.get_by_label("第 1 条").check()
        click("恢复")
        pw.expect(app).not_to_contain_text("已排除")
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(asyncio.run, store.tick()).result(timeout=10)
        tab("AI 精选")
        pw.expect(app).to_contain_text("本地规则命中")
        pw.expect(app).to_contain_text("未评分")
        store.ai.pick.assert_not_awaited()
        assert not store.view()["deliveries"]
        fit("local")


@pytest.mark.parametrize("width", [375, 1360])
def test_relay_screening_history(env, width):
    pw = pytest.importorskip("playwright.sync_api")
    rule = dict(
        id="r1",
        name="聊天反转",
        lane="fun",
        model="qwen",
        threshold=80,
        delay=60,
        hourly=6,
        sources=["103"],
        targets=["101"],
        enabled=True,
        rev=2,
    )
    decision = dict(
        id="s1",
        rule_id="r1",
        rule="聊天反转",
        lane="fun",
        gid="103",
        count=3,
        model="qwen",
        at=1800000000,
        status="skipped",
        score=61,
        threshold=75,
        reason="评分低于转发门槛",
    )
    state = dict(
        groups=[dict(id="103", name="选课互助"), dict(id="101", name="资料分享")],
        rules=[rule, dict(rule, id="r2", name="画集", lane="art", enabled=False)],
        blind=dict(model="qwen", running=False, total=20, voted=20, ready=20),
        stats=dict(today_collected=3, today_sent=0, today_scored=2, today_skipped=1, count=3, bytes=500),
        sources=[dict(gid="103", enabled=True, images=True, models=True)],
        jobs=[],
        deliveries=[],
        picks=[dict(id="s1", rule="r1", status="skipped", items=[material(0)], at=1800000000)],
        decisions=[
            decision,
            dict(
                decision,
                id="s2",
                at=1799999999,
                rule_id="r2",
                rule="画集",
                lane="art",
                status="prefiltered",
                model="",
                score=None,
                threshold=None,
                reason="素材类型不在规则范围内",
            ),
            dict(decision, id="s3", at=1799999998, status="queued", score=90, reason="已进入待发队列"),
            dict(decision, id="s4", at=1799999997, status="qwen_error", score=None, reason="模型超时"),
            dict(
                decision,
                id="s5",
                at=1799999996,
                status="gpt_error",
                model="gpt",
                score=None,
                reason="图片处理失败 <b>原文</b>",
            ),
            dict(
                decision,
                id="s6",
                at=1799999995,
                score=None,
                threshold=None,
                model="",
                reason="旧版未记录具体原因",
                code="legacy",
            ),
        ],
    )

    def no_writes(action, body):
        pytest.fail(action)

    with console(env, width, no_writes, state) as (page, app, d, tab, click, fit):
        tab("搬屎中心")
        app.get_by_role("button", name="今日跳过").click()
        pw.expect(d.locator(".relay-decision")).to_have_count(6)
        click("关闭", d)
        tab("转发规则")
        first = app.locator(".relay-row").filter(has_text="聊天反转")
        recent = first.locator(".relay-latest")
        for text in (
            "最近筛选",
            "已跳过",
            decision["reason"],
            "本批 3 条",
            "61 分",
            "当时门槛 75 分",
            "16:00:00",
        ):
            pw.expect(recent).to_contain_text(text)
        pw.expect(recent).not_to_contain_text("模型超时")
        pw.expect(app.locator(".relay-latest").last).to_contain_text("本地预筛跳过")
        fit("recent")
        click("筛选记录", first)
        selector = d.get_by_label("按规则查看")
        pw.expect(selector).to_have_value("r1")
        rows = d.locator(".relay-decision")
        pw.expect(rows).to_have_count(5)
        pw.expect(rows.last).to_contain_text("旧版未记录具体原因")
        pw.expect(rows.last).to_contain_text("评分未记录")
        pw.expect(rows.last).not_to_contain_text("0 分")
        for text in ("已入队", "Qwen 出错", "GPT 出错", "<b>原文</b>"):
            pw.expect(d).to_contain_text(text)
        pw.expect(d.locator("b")).to_have_count(0)
        pw.expect(d.locator(".relay-history button")).to_have_count(0)
        fit("history")
        selector.select_option("r2")
        pw.expect(rows).to_have_count(1)
        pw.expect(rows).to_contain_text("素材类型不在规则范围内")
        pw.expect(rows).to_contain_text("未评分")
        selector.select_option("")
        pw.expect(rows).to_have_count(6)
        click("关闭", d)
        tab("AI 精选")
        pw.expect(app).to_contain_text("已跳过 · 未投递")
        pw.expect(app.get_by_role("button", name="预览发送")).to_have_count(0)
        click("筛选记录与跳过原因")
        pw.expect(rows).to_have_count(6)
        click("关闭", d)
        state["decisions"] = []
        tab("转发规则")
        pw.expect(first).to_contain_text("近期暂无正式筛选记录")
        click("筛选记录", first)
        pw.expect(d).to_contain_text("试运行和盲测不计入这里")


@pytest.mark.parametrize("width", [375, 1360])
def test_relay_library_reviews(env, width):
    pw = pytest.importorskip("playwright.sync_api")
    state = dict(groups=[dict(id="103", name="选课互助")], sources=[], blind=dict(model=""))
    review = dict(status="scored", score=0, category="插画", reason="画面普通", views=2, at=1800000000)
    items = [
        material(0),
        dict(material(1), excluded=True, review=review, display_category="涩图"),
        dict(material(2), review=dict(review, score=94, category="反转", reason="妙答 <b>原文</b>", views=0)),
        dict(
            material(0),
            id="3",
            excluded=True,
            review=dict(review, status="excluded", score=None, category="", reason="本地跳过"),
        ),
        dict(
            material(0),
            id="4",
            review=dict(review, status="unavailable", score=None, category="", reason="模型超时"),
        ),
    ]

    def no_writes(action, body):
        pytest.fail(action)

    with console(env, width, no_writes, state, items) as (page, app, d, tab, click, fit):
        page.evaluate("location.hash = '#groups/relay/library'")
        app.wait_for()
        pw.expect(app).to_contain_text("Qwen 已评分 2 / 5 条")
        pw.expect(app).to_contain_text("评分仅供审阅")
        app.get_by_text("自动评分与素材管理说明", exact=True).click()
        pw.expect(app.get_by_text("选定 Qwen 并授权来源群", exact=False)).to_be_visible()
        pw.expect(app).to_contain_text("「涩图」看画面质量")
        pw.expect(app).to_contain_text("未评分的不会再送给模型")
        app.get_by_text("自动评分与素材管理说明", exact=True).click()
        lines = app.locator(".relay-review")
        sort = app.get_by_label("排序", exact=True)
        pw.expect(sort).to_have_value("recent")
        pw.expect(lines.first).to_have_text("未评分")
        sort.select_option("score_desc")
        pw.expect(lines).to_have_count(5)
        for text in ("94 分", "屎", "妙答 <b>原文</b>", "预览 0 张"):
            pw.expect(lines.first).to_contain_text(text)
        pw.expect(lines.first.locator("b")).to_have_count(0)
        for text in ("0 分", "涩图", "画面普通", "预览 2 张"):
            pw.expect(lines.nth(1)).to_contain_text(text)
        pw.expect(app.locator(".relay-item").nth(1)).to_contain_text("已排除")
        pw.expect(lines.nth(2)).to_have_text("未评分")
        pw.expect(lines.nth(3)).to_contain_text("已跳过评分")
        pw.expect(lines.last).to_contain_text("评分不可用")
        pw.expect(lines.last).not_to_contain_text("0 分")
        fit("review")
        sort.select_option("score_asc")
        pw.expect(lines.first).to_contain_text("0 分")
        review["score"] = 3
        click("重新加载")
        pw.expect(lines.first).to_contain_text("3 分")
        sort.select_option("recent")
        pw.expect(lines.first).to_have_text("未评分")
        app.get_by_label("评分分类").select_option("涩图")
        click("筛选")
        pw.expect(app).to_contain_text("Qwen 已评分 1 / 1 条")
        pw.expect(lines.first).to_contain_text("3 分")
        pw.expect(lines).to_have_count(1)


def test_relay_views_load_on_demand(env):
    """A direct queue link works without first rendering overview or fetching every view."""
    pw = pytest.importorskip("playwright.sync_api")
    with console(env, 1360) as (page, app, _dialog, tab, *_):
        scripts = []

        def collect_script(request):
            path = urlsplit(request.url).path
            if path.startswith("/static/relay/"):
                scripts.append(Path(path).name)

        page.on("request", collect_script)
        page.evaluate("location.hash = '#groups/relay/queue'")
        pw.expect(app).to_contain_text("持久化处理队列")
        assert "queue.js" in scripts
        assert not {"blind.js", "library.js", "models.js", "overview.js", "reassessment.js"}.intersection(scripts)

        for label, heading in (
            ("模型与额度", "启用 V2 双阶段智能筛选流水线"),
            ("审美偏好", "审美偏好与反馈统计"),
            ("模型对照", "模型对照（Qwen vs GPT）"),
            ("待审核", "待审核队列"),
            ("评分对比", "暂无重评批次"),
            ("处理队列", "持久化处理队列"),
        ):
            tab(label)
            pw.expect(app).to_contain_text(heading)
            if label == "模型与额度":
                pw.expect(app).to_contain_text("复评模型看不到初评分数和理由")
                pw.expect(app.get_by_role("checkbox", name="独立复评")).to_have_count(0)
        assert scripts.count("queue.js") == scripts.count("models.js") == 1
        assert "library.js" in scripts
        assert "blind.js" not in scripts


def test_relay_scoring_v22_sample_and_legacy_details(env):
    pw = pytest.importorskip("playwright.sync_api")
    state = dict(groups=[dict(id="103", name="选课互助")], sources=[], blind=dict(model=""),
                 v2={"enabled": True}, categories={"好屎精选": ["怪图"]})
    common = dict(category="怪图", score=85, views=5, model="qwen", prompt_version="relay-v2.2")
    row = dict(
        material(1),
        intake=dict(
            common,
            origin="manual",
            share_score=85,
            art_score=10,
            samples={"total": 9, "positions": [1, 3, 5, 7, 9]},
        ),
        outbound=dict(common, recommend=True, samples={"total": 9, "positions": [2, 4, 5, 6, 8]}),
    )
    older = dict(material(0), intake=dict(common, legacy=True, humor_score=75, prompt_version="relay-v2.1"))
    with console(env, 375, lambda *args: pytest.fail("unexpected write"), state, [row, older]) as (page, app, d, _, click, fit):
        page.evaluate("location.hash = '#groups/relay/library'")
        app.wait_for()
        entries = app.locator(".relay-item")
        pw.expect(entries.first).to_contain_text("人工重评仅供审阅，不会自动投递")
        pw.expect(entries.first).to_contain_text("审美 10")
        app.get_by_label("初评来源").select_option("manual")
        categories = app.get_by_label("评分分类")
        pw.expect(categories.locator("option")).to_have_text(["全部分类", "屎", "涩图"])
        categories.select_option("涩图")
        with page.expect_request("**/relay/items?*") as items_request:
            click("筛选")
        params = parse_qs(urlsplit(items_request.value.url).query)
        assert params["intake_origin"] == ["manual"] and params["category"] == ["涩图"]
        categories.select_option("")
        app.get_by_label("初评来源").select_option("")
        click("筛选")
        click("详情", entries.first)
        for text in ("初评 85", "审美 10", "分享 85", "第 1、3、5、7、9 张", "第 2、4、5、6、8 张"):
            pw.expect(d).to_contain_text(text)
        fit("scoring-details")
        click("关闭", d)
        pw.expect(entries.last).to_contain_text("旧版")
        click("详情", entries.last)
        pw.expect(d).to_contain_text("旧版搞笑分 75")
        pw.expect(d).not_to_contain_text("分享 75")


@pytest.mark.parametrize("width", [375, 1360])
def test_relay_review_status_is_separate_from_category_and_zero_score(env, width):
    pw = pytest.importorskip("playwright.sync_api")
    state = dict(
        groups=[dict(id="103", name="选课互助")],
        sources=[dict(gid="103", enabled=True)],
        blind=dict(model="qwen"),
        v2=dict(enabled=True),
        categories={"屎": ["屎"], "涩图": ["涩图"]},
    )
    reason = "无法确认是否公开发布"
    pending = dict(
        material(1),
        display_category="涩图",
        review_status="pending",
        review_reason=reason,
        intake=dict(category="公开成人写真", primary_category="写真", model="qwen", score=85),
        outbound=dict(category="写真待核", model="gpt", score=0, reason=reason),
        queue=dict(status="category_mismatch", skip_reason="分类不匹配"),
    )
    skipped = dict(
        material(2),
        display_category="屎",
        review_status="skipped",
        review_reason="缺乏分享价值",
        intake=dict(category="怪图", score=85, model="qwen"),
        outbound=dict(category="普通图片", model="gpt", score=0, reason="缺乏分享价值"),
        queue=dict(status="skipped"),
    )
    empty = dict(material(0), display_category="", intake=dict(category="普通图片", model="qwen", score=0))
    with console(env, width, lambda *args: pytest.fail("unexpected write"), state, [pending, skipped, empty]) as (
        page, app, d, _, click, fit
    ):
        page.evaluate("location.hash = '#groups/relay/library'")
        entries = app.locator(".relay-item")
        pw.expect(entries).to_have_count(3)
        pw.expect(entries.last.locator(".relay-scores")).not_to_contain_text("屎")
        pw.expect(entries.last.locator(".relay-scores")).not_to_contain_text("涩图")
        categories = app.get_by_label("评分分类")
        review = app.get_by_label("复评状态")
        pw.expect(categories.locator("option")).to_have_text(["全部分类", "屎", "涩图"])
        categories.select_option("涩图")
        review.select_option("pending")
        with page.expect_request("**/relay/items?*") as request:
            click("筛选")
        params = parse_qs(urlsplit(request.value.url).query)
        assert params["category"] == ["涩图"] and params["review_status"] == ["pending"]
        pw.expect(entries).to_have_count(1)
        for text in ("涩图", "85 分", "复评 —", "待核", reason):
            pw.expect(entries.first).to_contain_text(text)
        for text in ("0 分", "分类不匹配", "写真待核", "公开成人写真"):
            pw.expect(entries.first).not_to_contain_text(text)
        pw.expect(entries.first.get_by_role("button", name="手动发送")).to_be_disabled()
        app.get_by_label("第 1 条").check()
        pw.expect(app.get_by_role("button", name="预览发送")).to_be_disabled()
        click("修正分类", entries.first)
        pw.expect(d.get_by_label("正确分类").locator("option")).to_have_text(["屎", "涩图"])
        pw.expect(d.get_by_label("正确分类")).to_have_value("涩图")
        click("关闭", d)
        click("详情", entries.first)
        for text in ("涩图", "初评 85", "复评 —", "待核", reason):
            pw.expect(d).to_contain_text(text)
        for text in ("复评 0", "分类不匹配", "写真待核", "公开成人写真"):
            pw.expect(d).not_to_contain_text(text)
        fit("pending")
        click("关闭", d)
        categories.select_option("屎")
        review.select_option("skipped")
        click("筛选")
        pw.expect(entries.first).to_contain_text("缺乏分享价值")
        pw.expect(entries.first.get_by_text("已跳过", exact=True)).to_have_count(1)
        pw.expect(entries.first).to_contain_text("0 分")
        pw.expect(entries.first.get_by_role("button", name="手动发送")).to_be_disabled()
        click("详情", entries.first)
        pw.expect(d).to_contain_text("复评 0")
        pw.expect(d).to_contain_text("已跳过")
