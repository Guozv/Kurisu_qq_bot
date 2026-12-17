"""Offline tests for HLTV Big Events parsing, CS subscriber groups, and batch #cs commands."""

from types import SimpleNamespace

import httpx
import pytest

from apps.qqbot.router import Request, Router
from packages.core.config import Settings
from packages.core.cs_hltv import HltvClient, HltvError, parse_hltv_big_events
from packages.core.cs_results import BIG_EVENTS_CACHE_SECONDS, CsResults
from packages.core.db import Database

SAMPLE_EVENTS_HTML = b"""
<html><body>
<div class="events-page">
  <div class="tab-content-holder">
    <div id="FEATURED" class="tab-content">
      <div class="ongoing-events-holder">
        <a class="a-reset ongoing-event" href="/events/8100/iem-katowice-2027">
          <div class="content standard-box">
            <div class="event-name-small"><div class="text-ellipsis">IEM Katowice 2027</div></div>
            <span data-unix="1801500000000">Jan 27th</span>
            <span data-unix="1802000000000">Feb 2nd</span>
          </div>
        </a>
        <a class="a-reset ongoing-event" href="/events/9990/hltv-awards-featured">
          <div class="content standard-box">
            <div class="event-name-small"><div class="text-ellipsis">HLTV Awards 2026</div></div>
          </div>
        </a>
      </div>
    </div>
    <div id="TODAY" class="tab-content">
      <div class="ongoing-events-holder">
        <a class="a-reset ongoing-event" href="/events/7777/tier3-regional-cup">
          <div class="content standard-box">
            <div class="event-name-small"><div class="text-ellipsis">Tier3 Regional Cup</div></div>
          </div>
        </a>
      </div>
    </div>
  </div>
  <div class="events-holder">
    <div class="events-month">
      <div class="big-events">
        <a class="a-reset standard-box big-event" href="/events/9231/hltv-awards-2026">
          <div class="big-event-name">HLTV Awards 2026</div>
          <span class="big-event-location">Belgrade, Serbia</span>
          <td class="col-value"><span data-unix="1799492400000">Jan 9th</span></td><td class="col-desc">Date</td>
          <td class="col-value">Other</td><td class="col-desc">Prize</td>
          <td class="col-value">-</td><td class="col-desc">Teams</td>
        </a>
        <a class="a-reset standard-box big-event" href="/events/8100/iem-katowice-2027">
          <div class="big-event-name">IEM Katowice 2027</div>
          <span class="big-event-location">Katowice, Poland</span>
          <td class="col-value"><span data-unix="1801500000000">Jan 27th</span> - <span data-unix="1802000000000">Feb 2nd</span></td><td class="col-desc">Date</td>
          <td class="col-value">$1,000,000</td><td class="col-desc">Prize</td>
          <td class="col-value">16</td><td class="col-desc">Teams</td>
        </a>
        <a class="a-reset standard-box big-event" href="/events/8295/blast-bounty-2027-season-1">
          <div class="big-event-name">BLAST Bounty 2027 Season 1</div>
          <span class="big-event-location">Malta</span>
          <td class="col-value"><span data-unix="1799924400000">Jan 14th</span> - <span data-unix="1800788400000">Jan 24th</span></td><td class="col-desc">Date</td>
          <td class="col-value">$1,250,000</td><td class="col-desc">Prize</td>
          <td class="col-value">16</td><td class="col-desc">Teams</td>
        </a>
        <a class="a-reset standard-box big-event" href="/events/8293/pgl-bucharest-2027">
          <div class="big-event-name">PGL Bucharest 2027</div>
          <span class="big-event-location">TBA</span>
          <td class="col-value"><span data-unix="1800183600000">Jan 17th</span> - <span data-unix="1800788400000">Jan 24th</span></td><td class="col-desc">Date</td>
          <td class="col-value">Other</td><td class="col-desc">Prize</td>
          <td class="col-value">16</td><td class="col-desc">Teams</td>
        </a>
      </div>
    </div>
  </div>
</div>
</body></html>
"""


class Clock:
    def __init__(self, now=1799000000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_parse_hltv_big_events_filters_deduplicates_and_sorts():
    events = parse_hltv_big_events(SAMPLE_EVENTS_HTML)
    ids = [ev.event_id for ev in events]
    assert ids == [8100, 8295, 8293]
    assert events[0].ongoing is True
    assert events[0].name == "IEM Katowice 2027"
    assert events[1].ongoing is False
    assert events[1].location == "Malta"
    assert events[1].prize == "$1,250,000"
    assert events[2].location == ""
    assert events[2].prize == ""


def test_parse_hltv_big_events_rejects_corrupt_html():
    with pytest.raises(HltvError) as exc:
        parse_hltv_big_events(b"<html><body><div>not events</div></body></html>")
    assert exc.value.code == "invalid"


async def test_subscriber_groups_lifecycle_and_atomic_batch(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, allowed_groups="1001,1002,1003", owner_qq=900, bot_qq=800)
    db = Database(settings.database_path)
    clock = Clock()
    calls = []

    def handler(req):
        calls.append(str(req.url))
        if req.url.path == "/events":
            return httpx.Response(200, headers={"content-type": "text/html"}, content=SAMPLE_EVENTS_HTML)
        return httpx.Response(404)

    source = HltvClient(settings, transport=httpx.MockTransport(handler))
    cs = CsResults(settings, db, source=source, clock=clock)

    assert cs.subscribe(1001, "event", 5555) is True
    assert cs.top20.subscribe(1002) is True
    assert cs.subscriber_groups() == [1001, 1002]

    assert cs.add_subscriber_group(1003) is True
    assert cs.add_subscriber_group(1003) is False
    assert cs.subscriber_groups() == [1001, 1002, 1003]

    with pytest.raises(ValueError):
        cs.add_subscriber_group(9999)

    assert cs.remove_subscriber_group(1001) is True
    assert cs.remove_subscriber_group(1002) is True
    assert cs.remove_subscriber_group(1003) is True
    assert cs.remove_subscriber_group(1003) is False
    # Empty persisted list must NOT re-seed from remaining cs_subscriptions.
    assert cs.subscriber_groups() == []

    # Re-add and verify unsubscribe_group removes from persisted subscriber_groups too.
    assert cs.add_subscriber_group(1001) is True
    assert cs.add_subscriber_group(1002) is True
    cs.unsubscribe_group(1001)
    assert cs.subscriber_groups() == [1002]

    # Atomic check: invalid group leaves allowed group untouched.
    with pytest.raises(ValueError):
        cs.subscribe_groups([1001, 9999], "event", [8295])
    assert cs.subscriptions(1001) == []

    with pytest.raises(ValueError):
        cs.top20.subscribe_groups([1001, 9999])
    assert cs.top20.subscriptions(1001) == []

    res = cs.subscribe_groups([1001, 1002], "event", [8295, 8293])
    assert res == {"added": 4, "existing": 0, "groups": [1001, 1002], "sources": [8295, 8293]}
    res2 = cs.subscribe_groups([1001, 1002], "event", [8295, 8293])
    assert res2["added"] == 0 and res2["existing"] == 4

    del_res = cs.unsubscribe_groups([1001, 1002], "event", [8295])
    assert del_res["removed"] == 2 and del_res["missing"] == 0

    t20_res = cs.top20.subscribe_groups([1001, 1002])
    assert t20_res == {"added": 1, "existing": 1, "groups": [1001, 1002]}
    t20_del = cs.top20.unsubscribe_groups([1001, 1003])
    assert t20_del == {"removed": 1, "missing": 1, "groups": [1001, 1003]}

    # Big Events caching test
    first = await cs.big_events()
    assert len(first) == 3 and len(calls) == 1
    second = await cs.big_events()
    assert second == first and len(calls) == 1
    clock.advance(BIG_EVENTS_CACHE_SECONDS + 1)
    await cs.big_events()
    assert len(calls) == 2
    await cs.big_events(refresh=True)
    assert len(calls) == 3


def _router_env(tmp_path, *, html=SAMPLE_EVENTS_HTML, status_code=200):
    settings = Settings(
        _env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
        allowed_groups="301,302,303", onebot_access_token="synthetic",
        notification_interval=0.5, websearch_enabled=False, group_context_enabled=False,
    )
    db = Database(settings.database_path)
    calls = []

    def handler(req):
        calls.append(str(req.url))
        if req.url.path == "/events":
            return httpx.Response(status_code, headers={"content-type": "text/html"}, content=html)
        return httpx.Response(404)

    bot = Router(settings, db)
    bot.cs.source = HltvClient(settings, transport=httpx.MockTransport(handler))
    return SimpleNamespace(settings=settings, db=db, bot=bot, calls=calls)


async def test_cs_batch_commands_end_to_end(tmp_path):
    env = _router_env(tmp_path)
    bot = env.bot

    async def ask(text):
        return await bot.handle(Request(800, 900, "private", 900, text))

    # Non-owner & group chat rejection
    assert await bot.handle(Request(800, 901, "private", 901, "#cs 订阅群")) is None
    assert "私聊" in await bot.handle(Request(800, 900, "group", 301, "#cs 大赛"))
    assert "私聊" in await bot.handle(Request(800, 900, "group", 301, "#cs 一键关注 1"))

    # Empty subscriber groups guidance
    assert "名单为空" in await ask("#cs 订阅群")
    empty_err = await ask("#cs 一键关注 1")
    assert "还没有配置 CS 订阅群" in empty_err

    # Add/remove CS subscriber groups
    add_msg = await ask("#cs 订阅群 加 301 302 999")
    assert "301" in add_msg and "302" in add_msg and "999" in add_msg and "允许名单" in add_msg
    assert bot.cs.subscriber_groups() == [301, 302]

    list_msg = await ask("#cs 订阅群")
    assert "301" in list_msg and "302" in list_msg and "303" not in list_msg

    # Add a subscription then remove group from subscriber list: existing subscription must stay
    assert "已添加" in await ask("#cs 关注 302 赛事 https://www.hltv.org/events/8295/blast-bounty-2027-season-1")
    rm_msg = await ask("#cs 订阅群 删 302 303")
    assert "不取消该群已有订阅" in rm_msg
    assert bot.cs.subscriber_groups() == [301]
    assert len(bot.cs.subscriptions(302)) == 1

    # Re-add 302 to subscriber groups and inspect #cs 大赛
    await ask("#cs 订阅群 加 302")
    events_msg = await ask("#cs 大赛")
    assert "[进行中]" in events_msg
    assert "IEM Katowice 2027" in events_msg
    assert "[已订 1/2 群]" in events_msg
    assert "HLTV Awards" not in events_msg
    assert "**" not in events_msg and "###" not in events_msg

    # Refresh triggers fresh fetch
    assert len(env.calls) == 1
    await ask("#cs 大赛 刷新 2")
    assert len(env.calls) == 2

    # One-click subscribe indices & ranges (plain text check)
    ok_range = await ask("#cs 一键关注 1-2")
    assert "已为 2 个 CS 订阅群 一键订阅 2 场" in ok_range
    assert "IEM Katowice 2027" in ok_range and "BLAST Bounty 2027 Season 1" in ok_range
    assert "**" not in ok_range

    # Re-inspect #cs 大赛 should show [已全群订阅] for #1 and #2
    events_after = await ask("#cs 大赛")
    assert "[已全群订阅]" in events_after

    # One-click default (top 5 -> 3 events here) on 全部 allowed groups
    ok_all = await ask("#cs 一键关注 全部")
    assert "已为 全部 3 个允许群 一键订阅 3 场" in ok_all
    assert len(bot.cs.subscriptions(303)) == 3

    # One-click with short target group ID (301) and unlisted group ID (999)
    assert "已取消" in await ask("#cs 取消 301 赛事 https://www.hltv.org/events/8293/pgl-bucharest-2027")
    ok_single = await ask("#cs 一键关注 301 3")
    assert "已为 群 301 一键订阅 1 场" in ok_single
    assert "允许名单" in await ask("#cs 一键关注 999 1")

    # One-click 近期 count and comma indices
    ok_recent = await ask("#cs 一键关注 订阅群 近期 2")
    assert "一键订阅 2 场" in ok_recent
    ok_comma = await ask("#cs 一键取消 订阅群 1,3")
    assert "一键取消 2 场" in ok_comma and "**" not in ok_comma

    # Bare #cs 一键取消 must prompt instead of mutating
    assert "请指定要取消的赛事编号" in await ask("#cs 一键取消")

    # Invalid index/range checks
    assert "超出范围" in await ask("#cs 一键关注 9")
    assert "范围格式不对" in await ask("#cs 一键关注 3-1")
    assert "格式不对" in await ask("#cs 一键关注 abc")

    # Batch #cs 关注/取消 with 订阅群 & 全部 for single URL & top20
    t20_add = await ask("#cs 关注 订阅群 top20")
    assert "开启 HLTV Top 20 追踪" in t20_add and "301" in t20_add and "302" in t20_add
    t20_del = await ask("#cs 取消 全部 top20")
    assert "取消 HLTV Top 20 追踪" in t20_del and "303" in t20_del

    url_add = await ask("#cs 一键关注 全部 战队 https://www.hltv.org/team/9565/vitality")
    assert "战队订阅（ID 9565，新增 3 群" in url_add
    url_del = await ask("#cs 取消 订阅群 战队 https://www.hltv.org/team/9565/vitality")
    assert "取消 2 群" in url_del

    # Status shows CS subscriber groups count
    st = await ask("#cs 状态")
    assert "CS 订阅群 2 个。" in st


async def test_cs_big_events_error_handling(tmp_path):
    env = _router_env(tmp_path, html=b"<html><title>Just a moment...</title></html>", status_code=403)
    env.bot.cs.add_subscriber_group(301)
    reply = await env.bot.handle(Request(800, 900, "private", 900, "#cs 大赛"))
    assert "验证页" in reply
    reply2 = await env.bot.handle(Request(800, 900, "private", 900, "#cs 一键关注"))
    assert "验证页" in reply2
