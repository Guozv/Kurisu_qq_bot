"""Synthetic HUB sessions only. No live browser requests, QQ sends or model calls."""

from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from packages.core import personal_hub, site_reader
from services.site_reader import academic, hub
from test_admin_management import env as env
from test_agent_engine import agent as agent, q

DAY = date(2026, 12, 19)  # Saturday
ACCOUNT = "a" * 32
GRANT = dict(account=ACCOUNT, status="active", targets=["timetable"])
TEXT = "上课时间 08:00-09:35 · 教室 东九 A101"


def course(**kwargs):
    return dict(
        dict(column="timetable", title="高等数学", date=DAY.isoformat(), text=TEXT, complete=True), **kwargs
    )


@pytest.fixture
def schedule(agent, tmp_path, monkeypatch):
    agent.settings.chatgpt_search_dir = tmp_path
    (tmp_path / ".site-reader-client").write_text("fixture")
    agent.db.set_state(site_reader.NS, agent.memory.scope, {ACCOUNT: GRANT})
    agent.store.clock = lambda: datetime(2026, 12, 18, 16, tzinfo=timezone.utc).timestamp()
    rpc = AsyncMock(return_value={"rows": [course()]})
    monkeypatch.setattr(site_reader, "rpc", rpc)
    return rpc


async def test_today_is_beijing_and_grant_is_local(agent, schedule):
    req = q("我今天什么课")
    result = await personal_hub.today(agent, req, allowed=lambda: True)
    assert result["date"] == "2026-12-19"
    assert result["status"] == "ok" and result["complete"]
    assert result["courses"] == [{"title": "高等数学", "text": TEXT}]
    assert ACCOUNT not in str(result)
    assert req._site_grant == dict(kind="site", account=ACCOUNT, target="timetable")
    payload = schedule.await_args.args[1]
    assert payload["target"] == "timetable" and payload["local"] is False
    assert "date" not in payload and "url" not in payload


@pytest.mark.parametrize(
    "row,found",
    [
        (course(date="", text="日期 2026年12月19日 · 星期 六 · 节次 3-4"), True),
        (course(date="", text="上课时间 2026/12/19 08:00"), True),
        (course(date="", text="教学周 2026-12-14 至 2026-12-20 · 星期 6 · 节次 1-2"), True),
        (course(date="", text="周次 1-16 · 星期 六 · 节次 1-2"), False),
        (course(date="", text="上课时间 周六"), False),
        (course(date="", text="日期 2026-12-32"), False),
        (course(text="星期 五 · 节次 1-2"), False),
        (course(text="日期 2026-12-20 · 节次 1-2"), False),
        (course(date="2026-12-18"), False),
    ],
)
async def test_explicit_evidence_only(agent, schedule, row, found):
    schedule.return_value = {"rows": [row]}
    result = await personal_hub.timetable(agent, q("查课表"), allowed=lambda: True, day=DAY)
    assert result["status"] == ("ok" if found else "unknown")
    assert bool(result["courses"]) is found


async def test_teaching_week_requires_same_week_and_term_evidence(agent, schedule):
    anchor = course(term="fall", date="2026-12-14", text="教学周 第14周 · 星期 一 · 节次 1-2")
    weekly = course(term="fall", date="", title="物理", text="周次 1-16周(双) · 星期 六 · 节次 3-4")
    odd = dict(weekly, title="英语", text="周次 1-16周(单) · 星期 六 · 节次 3-4")
    schedule.return_value = {"rows": [anchor, weekly, odd]}
    result = await personal_hub.today(agent, q("我今天什么课"), allowed=lambda: True)
    assert [c["title"] for c in result["courses"]] == ["物理"]
    for invalid in (
        dict(anchor, term="spring"),
        dict(anchor, date="2026-12-07"),
        dict(anchor, text="上课周次 1-16 · 星期 一 · 节次 1-2"),
    ):
        schedule.return_value = {"rows": [invalid, weekly]}
        result = await personal_hub.today(agent, q("我今天什么课"), allowed=lambda: True)
        assert result["status"] == "unknown"


async def test_only_requested_day_and_sanitized_fields(agent, schedule):
    schedule.return_value = {
        "rows": [
            course(date="2026-12-18", title="不在查询日"),
            course(title="物理", key="opaque", credit="2", score="98", teacher="教师姓名"),
            course(title="成绩 99"),
            course(text="教室 西五 · 学 分 3"),
            course(text="地点 学号 U12345678"),
            course(text="教室 A · GPA 3.90"),
        ]
    }
    result = await personal_hub.today(agent, q("我今天什么课"), allowed=lambda: True)
    assert result["courses"] == [{"title": "物理", "text": TEXT}]
    assert not result["complete"] and "其他安排" in result["message"]
    schedule.return_value = {"rows": [course(column="grade", title="未授权")]}
    result = await personal_hub.today(agent, q("我今天什么课"), allowed=lambda: True)
    assert result["status"] == "unknown" and "未授权" not in str(result)


@pytest.mark.parametrize(
    "changes,status",
    [
        ({}, "empty"),
        ({"date": ""}, "unknown"),
        ({"date": "2026-12-20"}, "unknown"),
        ({"complete": False}, "unknown"),
        ({"empty": False}, "unknown"),
    ],
)
async def test_empty_requires_verified_daily_coverage(agent, schedule, changes, status):
    row = course(empty=True, title="当前列表为空", text="")
    schedule.return_value = {"rows": [{**row, **changes}]}
    result = await personal_hub.today(agent, q("我今天什么课"), allowed=lambda: True)
    assert result["status"] == status and not result["courses"]


async def test_restricted_or_ambiguous_access_never_reads(agent, schedule):
    for req in (q("查课表", user=901), q("查课表", kind="group"), q("查课表，不要联网")):
        assert (await personal_hub.today(agent, req, allowed=lambda: True))["status"] == "unavailable"
    req = q("我今天什么课")
    assert (await personal_hub.today(agent, req, allowed=lambda: False))["status"] == "unavailable"
    for grants in (
        {},
        {ACCOUNT: dict(GRANT, targets=["grade", "credit"])},
        {ACCOUNT: GRANT, "b" * 32: dict(GRANT, account="b" * 32)},
        {ACCOUNT: dict(GRANT, status="expired")},
    ):
        agent.db.set_state(site_reader.NS, agent.memory.scope, grants)
        result = await personal_hub.today(agent, req, allowed=lambda: True)
        assert result["status"] == "unavailable"
    assert "个人课表登录已失效" in result["message"] and "重新扫码" in result["message"]
    schedule.assert_not_called()


async def test_revoked_during_read_and_expiry(agent, schedule):
    req = q("我今天什么课")
    schedule.side_effect = site_reader.SiteExpired("sensitive service detail")
    result = await personal_hub.today(agent, req, allowed=lambda: True)
    assert "重新扫码" in result["message"] and "sensitive" not in str(result)
    assert not hasattr(req, "_site_grant")

    async def revoke(*args):
        agent.db.set_state(site_reader.NS, agent.memory.scope, {})
        return {"rows": [course()]}

    agent.db.set_state(site_reader.NS, agent.memory.scope, {ACCOUNT: GRANT})
    schedule.side_effect = revoke
    result = await personal_hub.today(agent, req, allowed=lambda: True)
    assert result["status"] == "unavailable" and not result["courses"]
    assert "授权已变更" in result["message"]
    assert not hasattr(req, "_site_grant")


async def test_date_from_observed_schedule_read_only(monkeypatch):
    pw = pytest.importorskip("playwright.async_api")
    origin = "https://" + academic.PORTAL
    view = origin + academic.TIMETABLE
    url = origin + "/schedule/getStudentScheduleByDate?DATE=2026-12-19"
    week = origin + "/schedule/selectZzc?dateTime=2026-12-19"
    other = url.replace("12-19", "12-18")
    monkeypatch.setattr(hub, "resolve", AsyncMock(return_value={academic.PORTAL: "192.0.2.1"}))

    async def send(client, request, **kwargs):
        assert request.method == "GET" and request.url.host == "192.0.2.1"
        markup = f"""<body><script>
        Promise.all({_urls!r}.map(u=>fetch(u).then(r=>r.text()))).then(()=>{{
            document.body.innerHTML='2026-2027学年第一学期 共 1 条'+
                '<table><tr><th>课程名称</th><th>节次</th></tr><tr><td>高等数学</td><td>1-2</td></tr></table>';
        }})</script></body>"""
        body = markup if request.url.path == academic.TIMETABLE else "{}"
        return httpx.Response(
            200, headers={"content-type": "text/html;charset=UTF-8"}, stream=httpx.ByteStream(body.encode())
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    async with pw.async_playwright() as runtime:
        if not Path(runtime.chromium.executable_path).is_file():
            pytest.skip("Chromium not installed")
        for _urls, include_day, expected in [
            ([url, week], True, "2026-12-19"),
            ([week], True, ""),
            ([url, other], True, ""),
            ([url, week], False, ""),
        ]:
            saved = dict(
                url=view,
                host=academic.PORTAL,
                target="timetable",
                salt=b"test".hex(),
                allowed=[view, url, week, other],
                state=dict(cookies=[], origins=[]),
            )
            rows = await hub.replay(runtime, saved, include_day=include_day)
            assert rows[0]["date"] == expected
            if include_day and expected:
                daily = rows[0]
            if not include_day:
                assert daily == dict(rows[0], date=DAY.isoformat())
