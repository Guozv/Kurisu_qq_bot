"""Check both rule editors against the same synthetic owner state and capture every write."""

from urllib.parse import urlsplit

import pytest

from packages.core.relay import RelayStore
from packages.core.relay_art import ILLUSTRATION_STANDARD
from test_admin_management import env as env
from test_admin_workspace import directory
from test_console_ui import console_page
from test_relay_admin import operation
from test_relay_ui import console

PORTRAIT = (
    "按主要分享目的识别涩图。二次元插画、成人 Cosplay 和公开成人写真以欣赏画面为主即可，"
    "不要求笑点、专业构图或出处证明。排除普通随拍、表情和聊天截图。"
)


@pytest.mark.parametrize("legacy", [False, True], ids=["react", "legacy"])
@pytest.mark.parametrize("width", [375, 1360])
def test_art_classification_only_preserves_settings_and_approval(env, legacy, width):
    pw = pytest.importorskip("playwright.sync_api")
    directory(env)
    relay = RelayStore(env.s, env.db)
    relay.action("source", operation(gid="103", rev=0, enabled=True, models=True, images=True, confirmed=True))
    relay.action("v2_settings", operation(confirmed=True, settings={"enabled": True}))
    rule = dict(
        id="", rev=0, gpt_images=False, name="画集", lane="art", enabled=False, model="qwen", outbound_model="manual",
        sources=["103"], targets=["101"], threshold=83, intake_threshold=63, delay=130, hourly=3,
        kinds=["image"], standard=ILLUSTRATION_STANDARD, keywords=["画集"], image_ocr=True,
    )
    relay.action("rule", operation(confirmed=True, rule=rule))
    writes = []

    def record(req):
        if req.method == "POST" and urlsplit(req.url).path.endswith("/relay/rule"):
            body = req.post_data_json
            assert req.headers["x-csrf-token"] and body["confirmed"] and body["operation_id"]
            writes.append(body["rule"])

    with console(env, width) if legacy else console_page(env, width, write={"relay"}) as session:
        page = session[0] if legacy else session
        page.on("request", record)
        page.evaluate("hash => location.hash=hash", "#groups/relay/rules" if legacy else "#/relay/rules")
        edit = page.get_by_role("button", name="编辑", exact=True)
        edit.click()
        form = page.locator("dialog[open]")
        save = form.get_by_role("button", name="保存规则")
        toggle = form.get_by_role("checkbox", name="仅初评分类", exact=True)
        model = form.locator('[name="outbound_model"]')
        intake = form.locator('[name="intake_threshold"]')
        final = form.locator('[name="threshold"]')
        text = form.get_by_label("自然语言筛选标准")
        pw.expect(toggle).not_to_be_checked()
        pw.expect(toggle).to_be_disabled()
        pw.expect(form).to_contain_text("人工审核与仅初评分类不能同时启用")
        model.select_option("qwen")
        pw.expect(toggle).to_be_enabled()
        pw.expect(text).to_have_value(ILLUSTRATION_STANDARD)
        form.get_by_label("同时接收成人 Cosplay").check()
        pw.expect(text).to_have_value(PORTRAIT)
        for hint in ("普通作品无需提供出处或年龄证明", "未成年人性化", "偷拍", "私密影像泄露", "露骨内容",
                     "待核素材不能投递", "授权", "表情预检", "去重和限流"):
            pw.expect(form).to_contain_text(hint)
        pw.expect(form).not_to_contain_text("年龄或公开来源不明")
        expected_standard = PORTRAIT
        if width == 1360:
            expected_standard = "保留我的自定义标准"
            text.fill(expected_standard)
        intake.fill("57")
        final.fill("91")
        toggle.check()
        for hint in ("仅对新素材生效", "旧分数和复评标准会保留，不参与自动筛选", "人工补发仍按原规则执行"):
            pw.expect(form).to_contain_text(hint)
        for field in (model, intake, final):
            pw.expect(field).to_be_disabled()
        pw.expect(form.get_by_label("发送延迟")).to_be_enabled()
        assert form.evaluate("el => el.scrollWidth <= el.clientWidth")
        save.click()
        pw.expect(form).not_to_be_visible()
        pw.expect(page.get_by_text("仅初评分类 · 分数仅供参考", exact=False)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        first, = writes
        assert first["art_intake_only"] is True and first["outbound_model"] == "qwen"
        assert (first["intake_threshold"], first["threshold"]) == (57, 91)
        assert first["standard"] == expected_standard
        saved, = relay.view()["rules"]
        for key in ("standard", "art_intake_only", "outbound_model", "threshold", "intake_threshold"):
            assert saved[key] == first[key]
        for key in ("sources", "targets", "enabled", "delay", "hourly", "keywords", "kinds", "image_ocr"):
            assert first[key] == saved[key] == rule[key]
        edit.click()
        pw.expect(toggle).to_be_checked()
        pw.expect(text).to_have_value(expected_standard)
        toggle.uncheck()
        for field, value in ((model, "qwen"), (intake, "57"), (final, "91")):
            pw.expect(field).to_be_enabled()
            pw.expect(field).to_have_value(value)
        save.click()
        pw.expect(form).not_to_be_visible()
        assert writes[1]["art_intake_only"] is False
        restored, = relay.view()["rules"]
        assert restored["art_intake_only"] is False
        assert restored["standard"] == expected_standard
        assert (restored["intake_threshold"], restored["threshold"]) == (57, 91)
        edit.click()
        toggle.check()
        form.get_by_label("精选分类").select_option("fun")
        pw.expect(toggle).not_to_be_visible()
        pw.expect(model).to_be_enabled()
        form.get_by_label("测试群 102").check()
        save.click()
        pw.expect(form).not_to_be_visible()
        assert len(writes) == 3 and writes[-1]["lane"] == "fun"
        assert "art_intake_only" not in writes[-1] and writes[-1]["targets"] == ["102"]
        switched, = relay.view()["rules"]
        assert switched["lane"] == "fun" and not switched.get("art_intake_only")
        assert not relay.view()["deliveries"]
