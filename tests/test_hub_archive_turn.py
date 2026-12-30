"""Owner-only local HUB fallbacks. Synthetic reader, provider and QQ delivery."""

from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from packages.core import hub_archive as archive, site_reader
from packages.core.llm import LLMUnavailable
from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_agent_runtime import call, live as live, reply
from test_agent_sources import call as invoke, turn
from test_hub_tool import ACCOUNT, COURSE, DAY, call as legacy_call, hub as hub

STAMP = "2026-12-17T22:23:24+08:00"
AT = datetime.fromisoformat(STAMP).timestamp()
OTHER = "b" * 32
NEXT = "2026-12-31"
RECORDS = {
    "timetable": [COURSE],
    "credit": ["数学分析 · 学分 3"],
    "exam": [dict(column="exam", title="数学分析", text="考试地点 西五", complete=True)],
}


def seed(app, target="timetable", *, account=ACCOUNT, rows=None, status="expired"):
    grants = app.db.get_state(site_reader.NS, app.memory.scope)
    grants[account] = dict(account=account, targets=[target], status="active")
    app.db.set_state(site_reader.NS, app.memory.scope, grants)
    with app.db.transaction() as c:
        assert archive.save(c, app.settings, account, target, rows or RECORDS[target], AT)
    grants[account]["status"] = status
    app.db.set_state(site_reader.NS, app.memory.scope, grants)


def assert_archived(text):
    assert "本地留档" in text and "非实时" in text and "2026-12-17 22:23:24" in text
    assert ACCOUNT not in text and OTHER not in text


@pytest.mark.parametrize(
    "target,text", [("timetable", "今天有什么课"), ("credit", "查我的学分"), ("exam", "查考试安排")]
)
async def test_legacy_expiry_then_offline_receipt(hub, target, text):
    seed(hub, target, status="active")
    site_reader.rpc.side_effect = site_reader.SiteExpired("private session")
    for mid in (31, 32):
        req = q(text, mid)
        result = await hub.router.handle(req)
        assert_archived(result)
        assert "数学分析" in result and "private session" not in result and "当前列表" not in result
        assert req._site_grant["kind"] == "hub_archive"
    site_reader.rpc.assert_awaited_once()
    hub.router.chat.gpt_llm.complete_message.assert_not_awaited()


@pytest.mark.parametrize("target", ["credit", "exam", "timetable"])
async def test_tool_prefers_live_then_uses_latest_same_account_on_failure(hub, target):
    seed(hub, target, status="active")
    rows = [
        r.replace("数学分析", "代数") if isinstance(r, str) else dict(r, title="代数")
        for r in RECORDS[target]
    ]
    site_reader.rpc.return_value = {"rows": rows}
    fresh = await invoke(turn(hub, "查教务"), "read_hub", target=target)
    assert "代数" in str(fresh) and "留档" not in str(fresh)
    site_reader.rpc.side_effect = site_reader.SiteUnavailable()
    t = turn(hub, "查教务")
    result = await invoke(t, "read_hub", target=target)
    data = result["data"]
    assert not data["realtime"] and datetime.fromisoformat(data["archived_at"]).utcoffset()
    assert "代数" in str(data) and "数学分析" not in str(data) and "本地留档" in data["source"]
    assert ACCOUNT not in t.output(result) and t.allowed()
    with hub.db.transaction() as c:
        archive.remove(c, hub.settings, ACCOUNT)
    assert not t.allowed()


async def test_mismatch_does_not_imply_empty_or_use_other_days(hub):
    seed(hub, rows=[dict(COURSE, date=NEXT)])
    text = await hub.router.handle(q("今天有什么课"))
    assert DAY in text and NEXT not in text and "不能据此判断" in text and "数学分析" not in text
    assert "查看已留档日期" in text
    result = await invoke(turn(hub, "今天有什么课"), "read_hub", target="timetable")
    assert not result["ok"] and NEXT not in str(result) and "数学分析" not in str(result)
    assert "查看已留档日期" in result["error"]
    receipt = await hub.router.handle(q(f"查 {NEXT} 的课表", 35))
    assert_archived(receipt)
    assert NEXT in receipt and "数学分析" in receipt
    site_reader.rpc.assert_not_awaited()


async def test_other_day_read_can_only_fall_back_to_requested_day(hub):
    seed(hub, status="active")
    site_reader.rpc.return_value = {"rows": [dict(COURSE, date=NEXT, title="英语")]}
    result = await hub.router.handle(q("今天有什么课"))
    assert_archived(result)
    assert "数学分析" in result and "英语" not in result
    site_reader.rpc.return_value = {"rows": [dict(COURSE, text="日期 2026-12-31")]}
    ambiguous = await hub.router.handle(q("今天有什么课", 42))
    assert "不能据此判断" in ambiguous and "数学分析" not in ambiguous


async def test_multiple_expired_grants_are_not_interchangeable(hub):
    seed(hub)
    seed(hub, account=OTHER, rows=[dict(COURSE, title="英语")])
    t = turn(hub, "今天有什么课")
    for kwargs in [{}, {"account": "bbbbb"}]:
        denied = await invoke(t, "read_hub", target="timetable", **kwargs)
        assert not denied["ok"] and "尾号" in str(denied) and "英语" not in str(denied)
    selected = await invoke(turn(hub, "用 bbbbb 查"), "read_hub", target="timetable", account="bbbbb")
    assert "英语" in str(selected) and "数学分析" not in str(selected)
    assert "尾号" in await hub.router.handle(q("今天有什么课"))
    assert "英语" in await hub.router.handle(q("查尾号bbbbb今天的课表", 35))
    site_reader.rpc.assert_not_awaited()


async def test_unique_active_never_falls_back_to_another_account(hub):
    seed(hub, account=OTHER, rows=[dict(COURSE, title="英语")])
    site_reader.rpc.side_effect = site_reader.SiteExpired()
    result = await hub.router.handle(q("今天有什么课"))
    assert "重新扫码" in result and "英语" not in result
    assert site_reader.rpc.await_args.args[1]["account"] == ACCOUNT
    # Even if the agent retries with a new day, a date is not an account selector.
    seed(hub, rows=[dict(COURSE, date=NEXT)])
    assert "尾号" in await hub.router.handle(q("今天有什么课", 41))
    site_reader.rpc.assert_awaited_once()


@pytest.mark.parametrize("autonomous", [True, False])
@pytest.mark.parametrize("outage", [True, False])
async def test_model_cannot_omit_archive_notice_even_on_provider_failure(request, autonomous, outage):
    app = request.getfixturevalue("live" if autonomous else "hub")
    seed(app)
    first = reply(call("read_hub", 1, target="timetable")) if autonomous else legacy_call("read_hub")
    client = app.router.chat.gpt_llm.complete_message
    client.side_effect = [first, LLMUnavailable("synthetic") if outage else {"content": "建议课后复习。"}]
    result = await app.route(
        q("根据我今天的课表帮我安排复习时间"), AsyncMock(return_value={"message_id": 73})
    )
    assert result.state == "sent"
    assert_archived(result.text)
    assert result.text.count("本地留档") == 1
    assert ("数学分析" if outage else "建议课后复习") in result.text
    payload = str(client.await_args.args[0])
    assert_archived(payload)
    assert "数学分析" in payload
    if autonomous:
        assert STAMP in payload
    assert "数学分析" not in str(app.db.get_state("agent_working_turns", app.memory.scope))
    site_reader.rpc.assert_not_awaited()


async def test_group_or_revoked_login_cannot_read_archive(hub):
    seed(hub)
    for kwargs in [dict(kind="group"), dict(user=901)]:
        result = await invoke(turn(hub, "我的课表", **kwargs), "read_hub", target="timetable")
        assert not result["ok"] and "数学分析" not in str(result)
    hub.db.set_state(site_reader.NS, hub.memory.scope, {})
    assert "数学分析" not in await hub.router.handle(q("我的课表"))
    site_reader.rpc.assert_not_awaited()


async def test_two_dates_share_one_live_view_and_guard(hub):
    site_reader.rpc.side_effect = [
        {"rows": [COURSE, dict(COURSE, date=NEXT, title="英语")]},
        site_reader.SiteExpired(),
    ]
    t = turn(hub, "今天和明天各有什么课")
    today = await invoke(t, "read_hub", target="timetable", date=DAY)
    tomorrow = await invoke(t, "read_hub", target="timetable", date=NEXT)
    assert "数学分析" in str(today) and "英语" not in str(today)
    assert "英语" in str(tomorrow) and "数学分析" not in str(tomorrow)
    site_reader.rpc.assert_awaited_once()
    assert t.allowed()
    hub.db.set_state(site_reader.NS, hub.memory.scope, {})
    assert not t.allowed()


async def test_failed_first_lookup_cannot_switch_to_other_expired_account(hub):
    seed(hub, account=OTHER, rows=[dict(COURSE, date=NEXT, title="英语")])
    site_reader.rpc.side_effect = site_reader.SiteExpired()
    t = turn(hub, "今天和明天有课吗")
    today = await invoke(t, "read_hub", target="timetable", date=DAY)
    tomorrow = await invoke(t, "read_hub", target="timetable", date=NEXT)
    assert not today["ok"] and not tomorrow["ok"]
    assert "英语" not in str(tomorrow)
    site_reader.rpc.assert_awaited_once()


async def test_legacy_followup_stays_with_previously_selected_account(hub):
    seed(hub)
    first = await hub.route(q("今天有什么课"), AsyncMock(return_value={"message_id": 78}))
    assert "数学分析" in first.text
    seed(hub, account=OTHER, status="active", rows=[dict(COURSE, date=NEXT, title="英语")])
    site_reader.rpc.return_value = {"rows": [dict(COURSE, date=NEXT, title="英语")]}
    followup = await hub.router.handle(q("那明天呢", 34))
    assert "英语" not in followup and "不能据此判断" in followup
    site_reader.rpc.assert_not_awaited()


async def test_empty_exam_fallback_is_explicit_and_dated(live):
    seed(live, "exam", rows=[dict(column="exam", title="当前列表为空", text="", empty=True, complete=True)])
    client = live.router.chat.gpt_llm.complete_message
    client.side_effect = [reply(call("read_hub", 1, target="exam")), LLMUnavailable("synthetic")]
    result = await live.router.handle(q("考试安排"))
    assert_archived(result)
    assert "留档时考试安排列表为空" in result
    site_reader.rpc.assert_not_awaited()
