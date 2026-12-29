"""Run the full browser flows against a temporary database with no external requests."""

from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from packages.core.quiz import QuizStore
from packages.core.quiz_rules import BJ
from test_admin_management import ORIGIN, PASSWORD, env as env
from test_admin_workspace import directory


@contextmanager
def console(env, width, *, timed=False):
    pw = pytest.importorskip("playwright.sync_api")
    directory(env)
    errors = []
    with TestClient(env.app, base_url=ORIGIN) as client, pw.sync_playwright() as p:
        if not Path(p.chromium.executable_path).is_file():
            pytest.skip("Chromium not installed")
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": width, "height": 840}, timezone_id="America/New_York")
        page.set_default_timeout(5000)
        if timed:
            page.clock.install()
        page.on("pageerror", lambda e: errors.append(str(e)))

        def intercept(route):
            req = route.request
            url = urlsplit(req.url)
            assert url.hostname == "admin.example"
            headers = {k: v for k, v in req.headers.items() if k not in {"host", "content-length"}}
            r = client.request(
                req.method, url.path + "?" + url.query, content=req.post_data_buffer or b"", headers=headers
            )
            if url.path.endswith("/quiz") and r.status_code >= 400 and r.status_code != 422:
                errors.append((url.path, r.status_code, r.text))
            route.fulfill(status=r.status_code, headers=dict(r.headers), body=r.content)

        page.route("**/*", intercept)
        page.goto(ORIGIN + "/#groups")
        page.locator("#password").fill(PASSWORD)
        page.locator("#login-form button").click()
        page.locator('.group-card[data-id="101"]').get_by_text("管理这个群").click()
        page.locator("#workspace-tabs").get_by_role("link", name="竞猜中心").click()
        page.locator(".quiz-launch").wait_for()
        app = page.locator(".quiz")
        dialog = page.locator("dialog[open]")

        def fit():
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            assert page.evaluate(
                "Array.from(document.querySelectorAll('dialog[open], .quiz-round, .quiz-dialog form'))"
                ".every(d=>d.scrollWidth<=d.clientWidth)"
            )

        def click(name, within=app):
            within.get_by_role("button", name=name, exact=True).click()

        yield page, app, dialog, fit, click
        assert not errors
        browser.close()


@pytest.mark.parametrize("width", [375, 1360])
def test_quiz_center(env, width):
    pw = pytest.importorskip("playwright.sync_api")
    store = QuizStore(env.s, env.db)
    deadline = (datetime.now(BJ) + timedelta(days=2)).replace(hour=23, minute=45, second=0, microsecond=0)
    with console(env, width) as (page, app, d, fit, click):
        assert page.url.endswith("#group/101/quiz")
        click("单选题")
        d.get_by_label("题目").fill("今晚谁会获得冠军？")
        d.get_by_label("选项 A", exact=True).fill("蓝队")
        d.get_by_label("选项 B", exact=True).fill("蓝队")
        d.get_by_label("自动封盘").fill(deadline.strftime("%Y-%m-%dT%H:%M"))
        click("保存草稿", d)
        pw.expect(d).to_contain_text("不能重复")
        d.get_by_label("选项 B", exact=True).fill("红队")
        click("＋ 添加选项", d)
        d.get_by_label("选项 C", exact=True).fill("平局")
        fit()
        click("保存草稿", d)
        click("编辑")
        pw.expect(d.get_by_label("选项 C", exact=True)).to_have_value("平局")
        d.get_by_label("题目").fill("今晚哪一队获胜？")
        click("保存并预览开盘", d)
        pw.expect(d).to_contain_text("今晚哪一队获胜")
        q = store.view(101, admin=True)["rounds"][0]
        assert q["status"] == "draft" and q["deadline"] == deadline.timestamp()
        click("确认开盘", d)
        pw.expect(app).to_contain_text("开盘公告")
        for uid, name, answer, amount in [(201, "小雪", "A", 300), (202, "小夏", "B", 200)]:
            store.play(101, uid, name, "bet", q["id"], answer, amount, f"quiz-{uid}")
        page.get_by_role("button", name="刷新群状态").click()
        pw.expect(app).to_contain_text("1.67 倍")
        fit()
        click("参与明细")
        pw.expect(d).to_contain_text("小夏")
        fit()
        click("关闭", d)
        click("提前封盘")
        click("确认封盘", d)
        click("录入结果")
        d.get_by_label("正确选项").select_option("A")
        click("预览结算", d)
        pw.expect(d).to_contain_text("+200")
        assert store.view(101, admin=True)["rounds"][0]["status"] == "closed"
        fit()
        click("确认结算", d)
        pw.expect(app.locator(".quiz-round")).to_have_count(0)
        click("历史")
        pw.expect(app).to_contain_text("结果 · A · 蓝队")
        pw.expect(app).to_contain_text("结算公告")
        click("复制出题")
        pw.expect(d.get_by_label("自动封盘")).to_have_value("")
        click("保存草稿", d)
        click("开盘")
        click("确认开盘", d)
        pw.expect(app).to_contain_text("开盘公告")
        new = store.view(101, admin=True)["rounds"][0]
        store.play(101, 201, "小雪", "bet", new["id"], "C", 60, "cancel-me")
        page.get_by_role("button", name="刷新群状态").click()
        pw.expect(app).to_contain_text("1 人 · 60 币")
        click("取消退款")
        pw.expect(d).to_contain_text("共退还 60 币")
        click("确认取消", d)
        pw.expect(app.locator(".quiz-round")).to_have_count(0)
        click("群账户")
        app.get_by_label("搜索昵称或 QQ 号").fill("小雪")
        click("搜索")
        pw.expect(app).not_to_contain_text("小夏")
        click("查看流水")
        pw.expect(d).to_contain_text("初始发币")
        pw.expect(d).to_contain_text("取消退款")
        click("参与记录", d)
        pw.expect(d).to_contain_text("返还 500")
        fit()
        click("关闭", d)
        click("排行榜")
        pw.expect(app).to_contain_text("1,200 币")
        click("盈利榜")
        pw.expect(app).to_contain_text("+200 币")
        click("胜率榜")
        pw.expect(app).to_contain_text("暂时没有人上榜")
        click("参与榜")
        pw.expect(app).to_contain_text("小夏")
        fit()


def test_quiz_closest(env):
    pw = pytest.importorskip("playwright.sync_api")
    store = QuizStore(env.s, env.db)
    with console(env, 375) as (page, app, d, fit, click):
        for name, low, high, answer in [
            ("猜数字", "-1.5000", "2.0000", "-0.1234"),
            ("猜时刻", "2030-03-21T23:59:59", "2030-03-22T01:00", "2030-03-22T00:01:27"),
            ("猜时长", "0:10", "90:00", "1:00:01"),
        ]:
            click(name)
            d.get_by_label("题目").fill(name + "测试")
            pw.expect(d.get_by_label("统一入场")).to_have_value("100")
            if name == "猜数字":
                d.get_by_label("单位").fill("℃")
                d.get_by_label("数字精度").select_option("4")
            if name == "猜时刻":
                d.get_by_label("基准日期").fill("2030-03-21")
            d.locator("[name=minimum]:visible").fill(low)
            d.locator("[name=maximum]:visible").fill(high)
            fit()
            click("保存并预览开盘", d)
            click("确认开盘", d)
            pw.expect(app).to_contain_text("开盘公告")
            q = store.view(101, admin=True)["rounds"][0]
            for uid, value in [(201, low), (202, high)]:
                store.play(
                    101, uid, "甲" if uid == 201 else "乙", "bet", q["id"], value, None, f"{name}-{uid}"
                )
            page.get_by_role("button", name="刷新群状态").click()
            pw.expect(app).to_contain_text("独赢可得 200 币")
            click("参与明细")
            pw.expect(d.locator("progress")).to_have_count(2)
            fit()
            click("关闭", d)
            click("提前封盘")
            click("确认封盘", d)
            click("录入结果")
            d.locator("[name=answer]").fill(answer)
            click("预览结算", d)
            pw.expect(d).to_contain_text(answer.replace("T", " "))
            pw.expect(d).to_contain_text("最小误差")
            pw.expect(d).to_contain_text("+100")
            fit()
            click("确认结算", d)
            pw.expect(app.locator(".quiz-round")).to_have_count(0)
        assert store.view(101, admin=True)["total"] == 3


def test_quiz_scope_and_option_limit(env):
    pw = pytest.importorskip("playwright.sync_api")
    with console(env, 375) as (page, app, d, fit, click):
        click("＋ 出题")
        d.get_by_label("题目").fill("本群专属题目")
        for i, key in enumerate("ABCDEFGH"):
            if i >= 2:
                click("＋ 添加选项", d)
            d.get_by_label(f"选项 {key}", exact=True).fill(key * 30)
        pw.expect(d.get_by_text("＋ 添加选项")).to_be_hidden()
        fit()
        click("保存草稿", d)
        pw.expect(app).to_contain_text("本群专属题目")
        fit()
        page.get_by_role("link", name="群管理", exact=True).click()
        page.locator('.group-card[data-id="102"]').get_by_text("竞猜中心").click()
        page.locator(".quiz-launch").wait_for()
        assert page.url.endswith("#group/102/quiz")
        pw.expect(app).not_to_contain_text("本群专属题目")
        pw.expect(app).to_contain_text("草稿 · 0")


def test_quiz_background_refresh(env):
    pw = pytest.importorskip("playwright.sync_api")
    store = QuizStore(env.s, env.db)
    data = {"title": "首局获胜方", "kind": "choice", "options": ["蓝队", "红队"]}
    q = store.manage(101, 900, "save", data, "draft")["round"]
    ref = {"id": q["id"], "version": q["version"]}
    token = store.manage(101, 900, "open", ref, "preview")["token"]
    store.manage(101, 900, "confirm", {"token": token}, "publish")
    with console(env, 375, timed=True) as (page, app, d, fit, click):
        pw.expect(app).to_contain_text("开盘公告 待发送")
        store.play(101, 201, "小雪", "bet", q["id"], "A", 100, "first")
        with env.db.transaction() as conn:
            conn.execute("UPDATE outbox SET status='sent' WHERE dedupe_key LIKE 'quiz:%'")
        focus = app.get_by_role("button", name="提前封盘")
        focus.focus()
        scroll = page.evaluate("scrollY")
        page.clock.fast_forward(9500)
        pw.expect(app).to_contain_text("开盘公告 已发送")
        pw.expect(app).to_contain_text("1 人 · 100 币")
        pw.expect(focus).to_be_focused()
        assert abs(page.evaluate("scrollY") - scroll) < 2

        # Hold one real response after the server returns, including across dialog and group changes.
        page.evaluate("""() => {
            const fetch = window.fetch;
            window.reads = 0;
            window.fetch = async (url,opts) => {
              if (!url.includes('/groups/101/quiz?')) return fetch(url,opts);
              window.reads++;
              const response = await fetch(url,opts);
              document.body.dataset.held = "yes";
              await new Promise(resolve => {window.release = resolve;});
              delete document.body.dataset.held;
              return response;
            };
        }""")
        page.evaluate("Object.defineProperty(document, 'hidden', {value:true, configurable:true})")
        page.clock.fast_forward(9500)
        assert page.evaluate("window.reads") == 0
        page.evaluate("delete document.hidden")
        store.play(101, 202, "小夏", "bet", q["id"], "B", 300, "second")
        page.clock.fast_forward(9500)
        page.locator("body[data-held]").wait_for()
        page.clock.fast_forward(9500)
        assert page.evaluate("window.reads") == 1
        click("＋ 出题")
        d.get_by_label("题目").fill("未保存内容")
        page.evaluate("window.release()")
        page.clock.fast_forward(9500)
        assert page.evaluate("window.reads") == 1
        pw.expect(d.get_by_label("题目")).to_have_value("未保存内容")
        pw.expect(app).not_to_contain_text("2 人 · 400 币")
        click("关闭", d)
        page.clock.fast_forward(9500)
        page.locator("body[data-held]").wait_for()
        page.evaluate("location.hash='#group/102/quiz'")
        pw.expect(app).to_contain_text("当前没有进行中的竞猜")
        page.evaluate("window.release()")
        page.clock.fast_forward(10000)
        assert page.evaluate("window.reads") == 2
        pw.expect(app).not_to_contain_text("首局获胜方")
        click("群账户")
        app.get_by_label("搜索昵称或 QQ 号").fill("筛选中")
        page.clock.fast_forward(10000)
        pw.expect(app.get_by_label("搜索昵称或 QQ 号")).to_have_value("筛选中")
        fit()
