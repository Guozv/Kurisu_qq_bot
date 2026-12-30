"""Local HUB archive controls with an isolated admin session and a mock reader."""

import time
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from packages.core import hub_archive as archive, site_reader as site
from packages.core.personal_delivery import install, put
from packages.core.private_hybrid import private_scope
from test_admin_management import ORIGIN, client, env as env, login
from test_patrol_ui import console

ENDPOINT = "/api/workspace/agent/sites"
DAY = "2026-12-19"
NEXT = "2026-12-20"
ACCOUNT = "b" * 32
CREDENTIAL = "d" * 32
DETAIL = dict(action="archive", account=ACCOUNT, day="")


def schedule(day=DAY, title="线性代数", target="timetable"):
    return dict(
        column=target,
        title=title,
        date=day if target == "timetable" else "",
        text="节次 1-2 · 教室 东九" if target == "timetable" else "考试时间 12月20日 · 地点 东九",
        complete=True,
        key="internal-key",
    )


def seed(env):
    install(env.s, env.db)
    record = dict(account=ACCOUNT, credential=CREDENTIAL, targets=["timetable"], status="active")
    with env.db.transaction() as c:
        put(c, site.NS, private_scope(env.s), {ACCOUNT: record})
        for i, row in enumerate((schedule(), schedule(NEXT, "数值分析"))):
            assert archive.save(c, env.s, ACCOUNT, "timetable", [row], time.time() - 60 + i)
    return record


@pytest.mark.parametrize("target", ["timetable", "exam", "credit", "notice", "grade"])
async def test_verify_and_check_only_archive_selected_columns(env, monkeypatch, target):
    install(env.s, env.db)
    eligible = target in ("timetable", "exam", "credit")
    rpc = AsyncMock()
    monkeypatch.setattr(site, "rpc", rpc)
    async with client(env) as c:
        headers = await login(c)
        account = None
        for action, title in (("verify", "线性代数"), ("check", "计算方法")):
            saved = (
                [schedule(title=title, target=target)]
                if target in ("timetable", "exam")
                else [title + " · 已修学分 3"]
            )
            rpc.return_value = dict(
                count=1,
                at=time.time(),
                renew="",
                archive_rows=saved,
                rows=["即时显示"],
                token="private-token",
            )
            if action == "verify":
                body = dict(action=action, target=target, prior=None, flow="f" * 32)
            else:
                body = dict(action=action, account=account)
            result = await c.post(ENDPOINT, headers=headers, json=body)
            assert result.status_code == 200
            assert result.json().get("archived") is (True if eligible else None)
            assert (rpc.await_args.args[1].get("archive") is True) == eligible
            assert (
                "archive_rows" not in result.text
                and title not in result.text
                and "private-token" not in result.text
            )
            if action == "check":
                assert result.json()["rows"] == ["即时显示"]
            overview = await c.get(ENDPOINT)
            assert title not in overview.text and "private-token" not in overview.text
            (row,) = overview.json()["accounts"]
            account = row["account"]
            response = await c.post(ENDPOINT, headers=headers, json=dict(DETAIL, account=account))
            if eligible:
                assert row["archive"] == [
                    dict(at=row["last_read"], day=DAY if target == "timetable" else "", count=1)
                ]
                assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
                assert title in response.json()["rows"][0] and "internal-key" not in response.text
                assert set(response.json()) == {"at", "day", "rows"}
            else:
                assert "archive" not in row and response.status_code == 404
        assert rpc.await_count == 2


async def test_offline_detail_permissions_and_failed_revoke(env, monkeypatch):
    record = seed(env)
    rpc = AsyncMock(side_effect=site.SiteExpired())
    monkeypatch.setattr(site, "rpc", rpc)
    async with client(env) as c:
        assert (await c.post(ENDPOINT, json=DETAIL, headers={"Origin": ORIGIN})).status_code == 401
        headers = await login(c)
        assert (await c.post(ENDPOINT, json=DETAIL, headers={"Origin": ORIGIN})).status_code == 403

        async def post(**changes):
            return await c.post(ENDPOINT, json=dict(DETAIL, **changes), headers=headers)

        check = await c.post(ENDPOINT, json=dict(action="check", account=ACCOUNT), headers=headers)
        assert check.status_code == 409 and rpc.await_args.args[1]["account"] == CREDENTIAL
        overview = await c.get(ENDPOINT)
        assert CREDENTIAL not in overview.text and overview.json()["accounts"][0]["status"] == "expired"
        assert "数值分析" in (await post()).text
        assert "线性代数" in (await post(day=DAY)).text
        assert (await post(day="2026-12-21")).status_code == 404
        assert (await post(account=CREDENTIAL)).status_code == 404
        assert (await post(day=[])).status_code == 422
        assert (await post(target="credit")).status_code == 422
        assert rpc.await_count == 1

        rpc.side_effect = site.SiteUnavailable("offline")
        revoke = await c.post(ENDPOINT, json=dict(action="revoke", account=ACCOUNT), headers=headers)
        assert revoke.status_code == 409
        assert (await post()).status_code == 404
        # Even restoring the old grant cannot revive deleted snapshots.
        env.db.set_state(site.NS, private_scope(env.s), {ACCOUNT: record})
        assert (await post()).status_code == 404
        env.s.owner_qq += 1
        assert (await post()).status_code == 403


async def test_check_discards_stale_archive_on_renewal(env, monkeypatch):
    record = seed(env)

    async def renew(*_):
        env.db.set_state(site.NS, private_scope(env.s), {ACCOUNT: dict(record, credential="e" * 32)})
        return dict(
            at=time.time(), count=1, rows=["已变更"], archive_rows=[schedule(NEXT, "旧凭据返回的数据")]
        )

    monkeypatch.setattr(site, "rpc", renew)
    async with client(env) as c:
        headers = await login(c)
        check = await c.post(ENDPOINT, json=dict(action="check", account=ACCOUNT), headers=headers)
        assert check.status_code == 409
        detail = await c.post(ENDPOINT, json=DETAIL, headers=headers)
        assert "数值分析" in detail.text and "旧凭据" not in detail.text


@pytest.mark.parametrize("action", ["verify", "check", "revoke"])
async def test_grant_and_archive_roll_back_together(env, monkeypatch, action):
    original = seed(env)
    rpc = AsyncMock(
        return_value=dict(
            at=time.time(), count=1, renew=CREDENTIAL, archive_rows=[schedule(NEXT, "未提交的结果")]
        )
    )
    monkeypatch.setattr(site, "rpc", rpc)
    operation = "remove" if action == "revoke" else "save"
    write = getattr(archive, operation)
    attempted = []

    def fail_after_write(c, *args):
        assert c.in_transaction
        write(c, *args)
        attempted.append(True)
        raise HTTPException(409, "模拟事务中断")

    monkeypatch.setattr(archive, operation, fail_after_write)
    async with client(env) as c:
        headers = await login(c)
        body = dict(action=action, account=ACCOUNT)
        if action == "verify":
            body = dict(action=action, target="timetable", prior=ACCOUNT, flow="f" * 32)
        assert (await c.post(ENDPOINT, json=body, headers=headers)).status_code == 409
        assert attempted == [True]
        assert env.db.get_state(site.NS, private_scope(env.s)) == {ACCOUNT: original}
        detail = await c.post(ENDPOINT, json=DETAIL, headers=headers)
        assert "数值分析" in detail.text and "未提交的结果" not in detail.text


@pytest.mark.parametrize("width", [375, 1360])
def test_saved_days_in_expired_console(env, width):
    expect = pytest.importorskip("playwright.sync_api").expect
    record = seed(env)
    env.db.set_state(site.NS, private_scope(env.s), {ACCOUNT: dict(record, status="expired")})
    with console(env, width, "sites") as (page, _, dialog, fit, click, _):
        expect(page.get_by_text("最新留档", exact=False)).to_contain_text("1 条")
        expect(page.get_by_text("数值分析", exact=False)).to_have_count(0)
        click("查看留档", page)
        expect(dialog).to_contain_text("登录已过期")
        expect(dialog).to_contain_text("数值分析")
        select = dialog.get_by_label("课表日期")
        expect(select.locator("option")).to_have_text([NEXT, DAY])
        select.select_option(DAY)
        expect(dialog).to_contain_text("线性代数")
        expect(dialog).not_to_contain_text("数值分析")
        fit()
        body = dialog.locator(":scope > div").element_handle()
        click("关闭", dialog)
        expect(dialog).to_have_count(0)
        page.wait_for_function("body => !body.textContent", arg=body)
