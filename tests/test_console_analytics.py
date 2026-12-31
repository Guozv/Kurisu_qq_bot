"""Exercise monitoring against an isolated local owner, with no worker or model connection."""

import time
from contextlib import closing

import pytest

from packages.core import ai_egress, chat_runtime, vision_diagnostics
from test_admin_management import ORIGIN, env as env
from test_admin_workspace import directory
from test_console_ui import console_page
from test_vision_diagnostics import GROUP, SAMPLE


def seed(env):
    directory(env)
    env.db.set_state("personal_delivery", "active", {"bot": 800, "owner": 900})
    env.db.set_state("quality_rollout", "v47", {"started": time.time() - 86400, "version": "4.7.1"})
    env.db.set_state(ai_egress.NS, "policy", {"verified": True, "generation": 1, "paused": False})
    with env.db.transaction() as c:
        chat_runtime.record(c, 800, 101, "qwen_judge", "success", ms=81, usage=(135, 13))
        chat_runtime.record(c, 800, 101, "qwen_judge", "timeout", ms=5000)
        c.execute(
            "INSERT INTO agent_samples VALUES (800,900,?,'sample','private','gpt_call',762,112,801,50,'ok')",
            (time.time(),),
        )
    vision_diagnostics.record(env.db, GROUP, SAMPLE)


@pytest.mark.parametrize("width", [375, 1360])
def test_analytics_console_readonly(env, width):
    pw = pytest.importorskip("playwright.sync_api")
    seed(env)
    with console_page(env, width) as p:
        # The app startup routine has already run. An ordinary GET must not prune old rows.
        with env.db.transaction() as c:
            c.execute(
                "INSERT INTO vision_diagnostics SELECT at-691200,bot,kind,target,auto_reply,mode,reason,"
                "focus,candidates,quote,requested,sent,cache_hits,failed,lookups,calls,extra_calls,"
                "elapsed_ms,model_calls FROM vision_diagnostics"
            )
        writes = []
        p.on("request", lambda r: writes.append(r.url) if r.method != "GET" else None)
        p.goto(ORIGIN + "/console/#/system/analytics")
        nav = p.get_by_role("navigation", name="监控视图")
        main = p.locator("main")

        def tab(name):
            nav.get_by_role("link", name=name, exact=True).click()
            assert p.evaluate("document.documentElement.scrollWidth <= innerWidth")

        pw.expect(main).to_contain_text("群记忆诊断")
        pw.expect(main).to_contain_text("功能使用统计")
        pw.expect(p.get_by_role("switch", name="默认处理群记忆")).to_be_disabled()
        p.get_by_role("group", name="统计时段", exact=True).get_by_text("30 天").click()
        pw.expect(main).to_contain_text("近 720 小时群记忆模型用量")
        tab("GPT 专线")
        pw.expect(p.get_by_role("button", name="测试连接")).to_be_disabled()
        pw.expect(main).to_contain_text("GPT 分业务表现")
        tab("性能分析")
        pw.expect(main).to_contain_text("762 ms")
        p.get_by_role("button", name="P99", exact=True).click()
        pw.expect(p.get_by_role("progressbar", name="模型调用 P99")).to_have_attribute("value", "762")
        tab("模型用量")
        pw.expect(p.get_by_role("button", name="保存额度设置")).to_be_disabled()
        tab("质量与反馈")
        pw.expect(p.get_by_role("img", name="Qwen 接话成功率趋势")).to_be_visible()
        pw.expect(p.get_by_role("switch", name="接受私聊反馈")).to_be_disabled()
        p.get_by_role("button", name="版本对照").click()
        pw.expect(main).to_contain_text("版本 4.7.1")
        tab("图片理解")
        p.get_by_label("会话范围").select_option("group")
        p.get_by_label("筛选群聊").select_option("101")
        pw.expect(main).to_contain_text("127 ms")
        p.get_by_label("会话范围").select_option("private")
        pw.expect(main).to_contain_text("当前范围暂无图片理解记录")
        assert not writes
    with closing(env.db.connect()) as c:
        assert c.execute("SELECT count(*) FROM vision_diagnostics").fetchone()[0] == 2
    assert not env.db.get_state(ai_egress.NS, "request")


def test_analytics_console_system_controls(env):
    pw = pytest.importorskip("playwright.sync_api")
    seed(env)
    with console_page(env, write={"system"}) as p:
        p.on("dialog", lambda d: d.accept())
        p.goto(ORIGIN + "/console/#/system/analytics")
        nav = p.get_by_role("navigation", name="监控视图")
        progress = p.get_by_role("switch", name="长时间处理时发送进度提醒")
        progress.click()
        pw.expect(progress).to_have_attribute("aria-checked", "false")
        assert not chat_runtime.controls(env.db, 800)["progress"]
        nav.get_by_text("模型用量").click()
        p.get_by_label("每日提醒阈值").fill("47")
        p.get_by_role("button", name="保存额度设置").click()
        pw.expect(p.get_by_text("额度设置已保存。", exact=True)).to_be_visible()
        assert env.db.get_state("agent_limits", "800:900")["warn"] == 47
        nav.get_by_text("质量与反馈").click()
        toggle = p.get_by_role("switch", name="正文发送前等待重连")
        toggle.click()
        pw.expect(toggle).to_have_attribute("aria-checked", "false")
        assert env.db.get_state("quality_rollout", "revision") == 1
        nav.get_by_text("GPT 专线").click()
        p.get_by_role("button", name="暂停请求").click()
        pw.expect(p.get_by_role("button", name="恢复请求")).to_be_visible()
        assert env.db.get_state(ai_egress.NS, "policy")["paused"]
