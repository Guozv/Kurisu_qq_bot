"""Local account console coverage with temporary credentials and no live logins."""

import base64
import io
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from packages.core import site_reader as site
from packages.core.personal_delivery import install
from services.admin_web import site_reader as reader
from test_admin_management import env as env
from test_admin_workspace import directory
from test_console_ui import console_page
from test_hub_archive_admin import DAY, seed


def go(page, path):
    page.evaluate("s=>{location.hash='#/accounts'+s}", path)
    page.get_by_role("navigation", name="账号栏目").wait_for()
    return page.locator("main")


def button(target, text):
    return target.get_by_role("button", name=text, exact=True)


def png():
    data = io.BytesIO()
    Image.new("RGB", (192, 192), "navy").save(data, "PNG")
    return data.getvalue()


def fit(page):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), page.url
    assert page.evaluate(
        "Array.from(document.querySelectorAll('dialog[open] .modal-body')).every(d=>d.scrollWidth<=d.clientWidth)"
    ), page.url


@pytest.mark.parametrize("width", [375, 1360])
def test_accounts_preview_and_archive(env, width, monkeypatch):
    directory(env)
    seed(env)
    monkeypatch.setattr(reader, "SOCKET", SimpleNamespace(is_socket=lambda: True))
    rpc = AsyncMock(side_effect=AssertionError("No live HUB operation in preview"))
    monkeypatch.setattr(site, "rpc", rpc)
    env.app.state.backend.status.return_value = dict(
        ready=False, bot_qq=800, protocol_backend="neronet", qr_available=True
    )
    mutations = []
    with console_page(env, width) as page:

        def inspect(r):
            if r.method == "POST" or r.url.endswith("/api/login-qr.png"):
                mutations.append(r.post_data_json if r.method == "POST" else "qr")

        page.on("request", inspect)
        content = go(page, "")
        button(content, "在本机登录").first.wait_for()
        assert button(content, "在本机登录").count() == 3
        assert all(b.is_disabled() for b in button(content, "在本机登录").all())
        fit(page)
        go(page, "/qq")
        assert button(content, "获取 / 刷新登录二维码").is_disabled()
        assert button(content, "恢复 QQ 连接端").count() == 0
        fit(page)
        go(page, "/devices")
        assert button(content, "退出全部设备").is_disabled()
        go(page, "/sports")
        assert button(content, "生成设置链接").is_disabled()
        assert content.get_by_role("link", name="校园跑个人管理").get_attribute("href") == "/sports/"
        fit(page)
        go(page, "/sites")
        assert button(content, "扫码登录").is_disabled()
        assert button(content, "只读检查").is_disabled()
        assert button(content, "撤销并删除").is_disabled()
        assert mutations == []
        fit(page)
        button(content, "查看留档").click()
        dialog = page.locator("dialog[open]")
        dialog.get_by_text("数值分析").wait_for()
        dialog.get_by_label("课表日期").select_option(DAY)
        dialog.get_by_text("线性代数").wait_for()
        assert "数值分析" not in dialog.inner_text()
        assert "internal-key" not in content.inner_text()
        fit(page)
        button(dialog, "关闭").click()
        assert "线性代数" not in page.content()
        assert "线性代数" not in page.evaluate("JSON.stringify([sessionStorage,localStorage,history.state])")
        page.clock.install()
        button(content, "查看留档").click()
        dialog.get_by_text("数值分析").wait_for()
        page.clock.fast_forward(61000)
        dialog.wait_for(state="hidden")
        assert "数值分析" not in page.content()
        assert [m["action"] for m in mutations] == ["archive"] * 3
        rpc.assert_not_awaited()


def test_hub_scopes_retries_and_cleanup(env, monkeypatch):
    directory(env)
    install(env.s, env.db)
    monkeypatch.setattr(reader, "SOCKET", SimpleNamespace(is_socket=lambda: True))
    calls = []

    async def rpc(sock, params):
        op = params["action"]
        calls.append((op, params.get("target")))
        if op in {"start", "refresh"}:
            assert params["approved"] is True and params["targets"] == list(site.TARGETS)
            return {"phase": "waiting", "qr": base64.b64encode(png()).decode()}
        if op == "poll":
            return {"phase": "verified"}
        if op == "verify":
            if params["target"] == "exam" and calls.count(("verify", "exam")) == 1:
                raise site.SiteUnavailable("模拟栏目未通过")
            return {"count": 1, "renew": ""}
        if op == "check":
            return {"count": 1, "rows": ["只在弹窗展示的临时信息"], "at": time.time()}
        assert op in {"close", "revoke"}
        return {}

    monkeypatch.setattr(site, "rpc", rpc)
    with console_page(env, 375, write={"accounts"}) as page:
        content = go(page, "/sites")
        button(content, "扫码登录").click()
        dialog = page.locator("dialog[open]")
        assert "pass.hust.edu.cn" in dialog.inner_text()
        assert not calls and dialog.locator("input").count() == 0
        button(dialog, "确认授权并获取二维码").click()
        dialog.locator("img").wait_for()
        fit(page)
        dialog.get_by_text("已验证 4 / 5").wait_for()
        button(dialog, "仅重试考试安排").click()
        dialog.get_by_text("已验证 5 / 5").wait_for()
        assert [t for op, t in calls if op == "verify"] == [*site.TARGETS, "exam"]
        assert dialog.locator("img").count() == 0
        button(dialog, "完成").click()
        button(content, "只读检查").first.click()
        dialog.get_by_text("只在弹窗展示的临时信息").wait_for()
        button(dialog, "关闭").click()
        assert "只在弹窗展示的临时信息" not in page.content()
        button(content, "扫码登录").click()
        button(dialog, "确认授权并获取二维码").click()
        dialog.locator("img").wait_for()
        with page.expect_response(
            lambda response: (
                response.url.endswith("/agent/sites")
                and response.request.method == "POST"
                and response.request.post_data_json["action"] == "close"
            )
        ):
            go(page, "/devices")
        assert calls.count(("close", None)) == 2
        assert "data:image/png;base64," not in page.content()


def test_account_operations_and_local_links(env):
    directory(env)
    install(env.s, env.db)
    with console_page(env, write={"accounts"}) as page:
        content = go(page, "/sports")
        page.on("dialog", lambda d: d.accept())
        button(content, "从群成员选择").click()
        dialog = page.locator("dialog[open]")
        button(dialog, "选择此成员").first.click()
        assert content.get_by_label("QQ 号").input_value() == "201"
        button(content, "生成设置链接").click()
        link = dialog.get_by_label("一次性设置链接").input_value()
        assert "/sports/#setup=" in link
        token = link.split("#setup=")[-1]
        button(dialog, "关闭").click()
        assert token not in page.content()
        assert token not in page.evaluate("JSON.stringify([sessionStorage,localStorage,history.state])")
        button(content, "撤销校园跑授权").first.click()
        content.get_by_text("已撤销授权").wait_for()
        go(page, "/devices")
        button(content, "退出全部设备").click()
        page.locator("#password").wait_for()


def test_current_qr_and_automatic_cleanup(env):
    directory(env)
    install(env.s, env.db)
    backend = env.app.state.backend
    backend.neronet_mode = True
    backend.status.return_value = dict(ready=False, bot_qq=800, protocol_backend="neronet", qr_available=True)
    backend.neronet_qr_image = AsyncMock(return_value=png())
    with console_page(env, write={"accounts"}) as page:
        content = go(page, "/qq")
        button(content, "获取 / 刷新登录二维码").click()
        image = content.get_by_alt_text("机器人 QQ 登录二维码")
        image.wait_for()
        assert backend.neronet_qr_image.await_count == 1
        button(content, "获取 / 刷新登录二维码").click()
        image.wait_for()
        backend.neronet_qr_image.assert_awaited_with(refresh=True)
        backend.status.return_value = dict(
            ready=True, status="online", bot_qq=800, protocol_backend="neronet", qr_available=False
        )
        button(content, "刷新状态").click()
        image.wait_for(state="detached")
        assert button(content, "恢复 QQ 连接端").count() == 0


def test_connections_verification_and_unsafe_helper_links(env, monkeypatch):
    from services.admin_web import connections

    directory(env)
    install(env.s, env.db)
    calls = []

    def local_action(store, provider, action, revision):
        calls.append((provider, action))
        return "success" if action == "check" else "disconnected"

    monkeypatch.setattr(connections, "local_action", local_action)
    monkeypatch.setattr(connections.Grants, "configured", lambda self, p: p == "gmail")
    with console_page(env, write={"accounts"}) as page:
        content = go(page, "")
        button(content, "检查连接").click()
        content.get_by_text("最近验证成功").wait_for()
        button(content, "断开授权").click()
        assert calls == [("gmail", "check")]
        page.on("dialog", lambda d: d.accept())
        button(content, "断开授权").click()
        content.get_by_text("已断开").wait_for()
        assert calls == [("gmail", "check"), ("gmail", "disconnect")]

        # A malformed login response must never cause navigation or launch a helper.
        def malformed(r):
            if r.request.method == "POST":
                assert r.request.headers.get("x-csrf-token")
                return r.fulfill(json={"link": "https://untrusted.invalid/login/opaque-placeholder"})
            return r.fallback()

        page.route("**/api/workspace/connections", malformed)
        button(content, "在本机登录").first.click()
        page.get_by_text("未能核对本机助手链接。").wait_for()
        assert "opaque-placeholder" not in page.content()
        assert "opaque-placeholder" not in page.evaluate(
            "JSON.stringify([sessionStorage,localStorage,history.state])"
        )


def test_native_qq_qr_and_recovery(env):
    directory(env)
    install(env.s, env.db)
    backend = env.app.state.backend
    backend.status.return_value = dict(
        ready=False, bot_qq=800, protocol_backend="napcat", qr_available=True, recovery_available=True
    )
    now = time.time()
    backend.refresh_qr = AsyncMock(return_value=dict(ok=True, generated_at=now, expires_at=now + 120))
    backend.qr_image = png
    backend.recovery = SimpleNamespace(begin=AsyncMock(return_value={"ok": True}))
    with console_page(env, write={"accounts"}) as page:
        content = go(page, "/qq")
        button(content, "获取 / 刷新登录二维码").click()
        image = content.get_by_alt_text("机器人 QQ 登录二维码")
        image.wait_for()
        backend.refresh_qr.assert_awaited_once()
        button(content, "恢复 QQ 连接端").click()
        backend.recovery.begin.assert_not_awaited()
        page.on("dialog", lambda d: d.accept())
        button(content, "恢复 QQ 连接端").click()
        page.get_by_text("已提交恢复请求，请等待状态更新。").wait_for()
        image.wait_for(state="detached")
        backend.recovery.begin.assert_awaited_once()


def test_account_existing_route_preview(env):
    directory(env)
    install(env.s, env.db)
    with console_page(env) as page:
        calls = []

        def route(r):
            assert r.request.method == "GET"
            url = r.request.url
            calls.append(url)
            if url.endswith("/users"):
                return r.fulfill(
                    json={
                        "users": [
                            {
                                "qq": 201,
                                "active": True,
                                "is_owner": False,
                                "has_password": True,
                                "label": "演练",
                            }
                        ],
                        "enabled": True,
                        "maintenance": False,
                    }
                )
            if "/routes?" in url:
                return r.fulfill(json={"page": 1, "pages": 1, "jobs": [{"id": 3, "day": "2026-12-01"}]})
            return r.fulfill(body=png(), content_type="image/png")

        page.route("**/api/sports/users**", route)
        content = go(page, "/sports")
        button(content, "路线与历史轨迹").first.wait_for()
        assert len(calls) == 1
        assert button(content, "重置网页密码").is_disabled()
        button(content, "路线与历史轨迹").click()
        dialog = page.locator("dialog[open]")
        dialog.get_by_alt_text("校园跑路线地图").wait_for()
        button(dialog, "#3 · 2026-12-01 · 查看轨迹").click()
        dialog.get_by_alt_text("校园跑路线地图").wait_for()
        assert calls[-1].endswith("/201/jobs/3/route/image")
        button(dialog, "关闭").click()
        assert "data:image/png;base64," not in page.content()
