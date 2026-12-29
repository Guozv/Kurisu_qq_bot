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

from test_admin_management import ORIGIN, PASSWORD, env as env
from test_admin_workspace import directory


def material(index):
    samples = [
        "课程记录更新了，选课时间改到周五下午，记得看系统通知。",
        "整理了本周的补选安排，蓝色是机房开放时段。",
        "跨院选课要提前准备哪些材料？",
    ]
    return {
        "id": str(index),
        "gid": "103",
        "kind": ["text", "mixed", "forward"][index],
        "at": 1800000000 - index * 60,
        "name": "小蓝",
        "nodes": [{"speaker": "a", "text": samples[index], "images": ["p"] if index == 1 else []}],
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
                    return r.fulfill(json={"items": matched, "total": len(matched)})
                if action == "image/103/p":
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
                if name in ("library", "blind", "results"):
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
            state["rules"] = [{**rule, "id": "r1", "rev": rule["rev"] + 1}]
        elif action == "trial":
            state["picks"] = [dict(rule="r1", status="trial", ids=["0"], items=items[:1], at=1800000000)]
        elif action == "probe":
            state["probe"] = dict(available=True, vision=True, detail="已探测")
        elif action == "blind_start":
            state["blind"].update(running=True, ready=19, voted=19)
        elif action == "vote":
            assert body == {"id": "round20", "vote": "a"}
            metric = dict(wins=8, ms=201, p95=450, errors=0, tokens=None, calls=20, daily=80)
            report = dict(qwen=metric, gpt=metric, both=2, neither=2, same=2)
            report["examples"] = [
                dict(id="id", vote="neither", qwen={"items": items[:1]}, gpt={"items": items[1:]})
            ]
            state["blind"].update(voted=20, current=None, running=False, results=report)
        elif action == "select_model":
            state["blind"]["model"] = body["model"]
        elif action == "preview":
            assert body == {"ids": ["2", "1", "0"], "targets": ["101"]}
            anonymous = [
                {"nodes": [dict(i["nodes"][0], speaker="群友 A")], "gid": i["gid"]} for i in items[::-1]
            ]
            anonymous[0]["nodes"][0]["text"] += " <b>原文</b>"
            return dict(token="once", items=anonymous, targets=["101"], message="匿名投递")
        elif action == "send":
            assert body == {"token": "once", "confirmed": True}
            state["deliveries"] = [dict(gid="103", target="101", status="uncertain", count=3, at=1800000000)]
        elif action == "exclude":
            items[0]["excluded"] = body["excluded"]
        elif action == "delete":
            items.pop(0)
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
        fit("consent")
        click("确认开启", d)
        pw.expect(source).to_contain_text("采集中")
        assert state["sources"][0]["models"] and not state["sources"][0]["images"]
        click("补拉历史", source)
        d.get_by_label("消息数量").select_option("500")
        click("开始补拉", d)
        d.wait_for(state="hidden")
        tab("素材库")
        app.get_by_label("第 1 条").check()
        pw.expect(app.get_by_role("button", name="预览发送")).to_be_disabled()
        app.get_by_label("消息类型").select_option("mixed")
        click("筛选")
        pw.expect(app.locator(".relay-item")).to_have_count(1)
        click("放大图片")
        pw.expect(d.locator("img")).to_be_visible()
        click("关闭", d)
        tab("转发规则")
        click("新建规则")
        d.get_by_label("规则名称").fill("选课攻略")
        d.get_by_label("选课互助").check()
        d.get_by_label("资料分享").check()
        d.get_by_label("技术交流").check()
        d.get_by_label("自然语言筛选标准").fill("只要选课攻略")
        d.get_by_label("包含关键词").fill("选课，课表")
        pw.expect(d.get_by_label("保存后启用自动转发")).to_be_disabled()
        fit("rule")
        click("保存规则", d)
        pw.expect(app).to_contain_text("选课攻略")
        rule = state["rules"][0]
        assert not rule["enabled"] and rule["threshold"] == 75 and rule["delay"] == 60 and rule["hourly"] == 6
        assert rule["targets"] == ["101", "102"] and rule["keywords"] == ["选课", "课表"]
        click("试运行")
        pw.expect(app).to_contain_text("选课攻略")
        tab("AI 精选")
        pw.expect(app).to_contain_text("未评分")
        tab("模型盲测")
        click("重新探测")
        pw.expect(app).to_contain_text("已探测")
        click("开始对比")
        click("确认开始", d)
        pw.expect(app).to_contain_text("已生成 19 组")
        current = dict(id="round20", a={"items": items[:1]}, b={"items": items[1:]}, items=items)
        state["blind"].update(ready=20, current=current)
        page.clock.fast_forward(5100)
        pw.expect(app).to_contain_text("第 20 组")
        fit("blind")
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
        tab("素材库")
        app.get_by_label("第 1 条").check()
        app.get_by_label("第 3 条").check()
        click("连续选择")
        pw.expect(app.get_by_label("第 2 条")).to_be_checked()
        fit("library")
        click("预览发送")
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
        click("排除")
        pw.expect(app).to_contain_text("已排除")
        app.get_by_label("第 1 条").check()
        click("删除")
        click("确认删除", d)
        pw.expect(app.locator(".relay-item")).to_have_count(2)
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
        pw.expect(app).to_contain_text("课程记录")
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
