"""Owner-only image compression controls on the two real frontends."""

import pytest

from test_admin_management import ORIGIN, env as env
from test_admin_workspace import directory
from test_console_ui import console_page
from test_relay_ui import console as classic


def _change(page, expect, dialog):
    page.get_by_role("button", name="调整图片大小", exact=True).click()
    expect(dialog).to_be_visible()
    switch = dialog.get_by_label("自动压缩搬运图片")
    expect(switch).to_be_checked()
    mib = dialog.get_by_label("单图上限（MiB）")
    edge = dialog.get_by_label("最长边（像素）")
    expect(mib).to_have_value("8")
    expect(edge).to_have_value("0")
    switch.uncheck()
    expect(mib).to_be_disabled()
    expect(edge).to_be_disabled()
    switch.check()
    mib.fill("2.5")
    edge.fill("1920")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith("/workspace/relay/compression")
    ) as req:
        dialog.get_by_role("button", name="保存压缩设置", exact=True).click()
    assert req.value.status == 200 and req.value.request.post_data_json["confirmed"] is True
    expect(dialog).to_have_count(0)
    expect(page.get_by_text("最长边 1920 px", exact=False).first).to_be_visible()


@pytest.mark.parametrize("width", [375, 1360])
def test_current_and_readonly_preview(env, width):
    expect = pytest.importorskip("playwright.sync_api").expect
    directory(env)
    with console_page(env, width=width, write={"relay"}) as page:
        page.goto(ORIGIN + "/console/#/relay/overview")
        _change(page, expect, page.get_by_role("dialog"))
        assert env.router.relay.view()["compression"] == dict(
            rev=1, enabled=True, target_kib=2560, max_edge=1920
        )
    with console_page(env, width=width, write=False) as page:
        page.goto(ORIGIN + "/console/#/relay/overview")
        expect(page.get_by_role("button", name="调整图片大小", exact=True)).to_be_disabled()


def test_classic_compression(env):
    expect = pytest.importorskip("playwright.sync_api").expect
    with classic(env, 375) as (page, app, d, tab, click, fit):
        page.keyboard.press("Control+k")
        page.locator(".jump-dialog input").fill("搬屎中心")
        page.locator(".jump-result").filter(has_text="搬屎中心").click()
        expect(app).to_be_visible()
        tab("概览")
        _change(page, expect, d)
        fit("compression")
        assert env.router.relay.view()["compression"] == dict(
            rev=1, enabled=True, target_kib=2560, max_edge=1920
        )
