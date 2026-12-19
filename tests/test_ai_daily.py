"""Daily news goes through real QQ request, outbox and receipt boundaries, with offline providers."""
import asyncio
import json
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest

from apps.qqbot.router import Request, Router
from packages.core.ai_daily import InvalidIssue, NoImportantNews, NUMBERS, generate
from packages.core.ai_daily_delivery import DailyDigest, allowed
from packages.core.ai_daily_sources import (
    CHANNELS, MAX_BYTES, ORIGIN, Edition, FeedUnavailable, Story, collect,
)
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.llm import LLMUnavailable
from packages.core.napcat import NapCatClient
from packages.core.notifications import Dispatcher

DAY = date(2031, 1, 5)  # Sunday
YESTERDAY = DAY - timedelta(days=1)
ZONE = ZoneInfo("Asia/Hong_Kong")
DETAIL = "新版增加了并发任务的隔离机制。开发者可以在不同项目中分别验证升级效果，发布前也要注意模型兼容性。"


def xml(day, channels=CHANNELS):
    links = [f"{ORIGIN}/{ch}/{day}" for ch in channels]
    links += [f"{ORIGIN}/other/{day}", f"{ORIGIN}/news/{day}?token=bad", "https://example.com/fake"]
    return "<rss><channel>" + "".join(f"<item><link>{link}</link></item>" for link in links) + "</channel></rss>"


def page(ch, day=DAY):
    return f"""<html><head><meta charset="utf-8"><link rel="canonical" href="{ORIGIN}/{ch}/{day}"></head>
    <body><aside>导航和广告</aside><article><section>
    <div id="it-t-intro"><h3><a href="https://example.org/top">重复摘要</a></h3><p>重复内容</p></div>
    <div id="it-i-1"><h3><a href="https://example.org/{ch}">项目更新 ↗</a></h3>
    <p>已发布功能。</p><script>不要执行</script><button>收藏</button>
    <a href="https://example.org/{ch}">来源</a><a href="https://ref.org/{ch}">另一篇</a></div>
    <div id="it-i-2"><h3><a href="https://example.org/common?utm_source={ch}">同一个事件</a></h3>
    <p>测试进行中。</p></div>
    <div id="it-i-3"><h3><a href="http://127.0.0.1/test">危险链接</a></h3><p>丢弃</p></div>
    </section></article></body></html>"""


def paper(pid, day):
    return {"publishedAt": str(DAY), "paper": {"title": "A research paper", "summary": "Results here.",
            "id": pid, "publishedAt": f"{day}T00:00:00Z"}}


def news_server(*, day=DAY, channels=CHANNELS, bad="", feed=None, no_papers=False):
    log = []

    def respond(req):
        log.append(req.url)
        assert "authorization" not in req.headers
        if req.url.host == "huggingface.co":
            if no_papers:
                return httpx.Response(503)
            if req.url.params["date"] == str(day):
                return httpx.Response(200, json=[])
            return httpx.Response(200, json=[
                paper("3101.00001", day - timedelta(days=1)), paper("3101.00001", day - timedelta(days=1)),
                paper("3101.11223", day + timedelta(days=1)), paper("3012.22222", day - timedelta(days=7)),
                paper("not-an-arxiv-id", day), None,
            ])
        assert req.url.host == "zizb.ai"
        if req.url.path == "/zh/rss.xml":
            return httpx.Response(200, text=xml(day, channels) if feed is None else feed)
        channel = req.url.path.split("/")[2]
        assert channel in CHANNELS
        if channel == bad:
            return httpx.Response(302, headers={"Location": "https://bad.invalid/"})
        return httpx.Response(200, text=page(channel, day))

    return httpx.MockTransport(respond), log


async def test_real_feed_shape_skips_duplicates_and_uses_actual_paper_date():
    transport, log = news_server()
    result = await collect(DAY, ["https://example.org/news"], transport=transport)
    assert result.day == DAY and set(result.channels) == set(CHANNELS)
    assert len(result.stories) == 6
    rows = [s for s in result.stories if not s.paper_date]
    assert sum("common" in s.url for s in rows) == 1
    assert all(s.title in ("项目更新", "同一个事件") for s in rows)
    assert all(s.text in ("已发布功能。", "测试进行中。") for s in rows)
    assert rows[1].related == "https://ref.org/coding-tips"
    assert result.stories[-1].paper_date == str(YESTERDAY)
    assert result.stories[-1].url == "https://arxiv.org/abs/3101.00001"
    assert [u.host for u in log].count("huggingface.co") <= 7
    assert all(u.scheme == "https" for u in log)


@pytest.mark.parametrize("feed", ["wrong xml", "<rss/>", "<!DOCTYPE html><rss/>", xml(YESTERDAY),
                                    xml(DAY + timedelta(days=1)), xml(DAY, ["news"]), "." * (MAX_BYTES + 1)])
async def test_morning_waits_for_valid_complete_current_feed(feed):
    transport, log = news_server(feed=feed)
    with pytest.raises(FeedUnavailable):
        await collect(DAY, transport=transport)
    assert len(log) == 1


async def test_latest_is_only_for_initial_edition_and_cannot_relabel_yesterday():
    transport, _ = news_server(day=YESTERDAY, no_papers=True)
    result = await collect(DAY, latest=True, transport=transport)
    assert result.day == YESTERDAY and all(not s.paper_date for s in result.stories)
    with pytest.raises(FeedUnavailable):
        await collect(DAY, latest=True, transport=news_server(day=DAY - timedelta(days=2))[0])


async def test_partial_edition_does_not_follow_redirects():
    transport, log = news_server(bad="news", no_papers=True)
    with pytest.raises(FeedUnavailable):
        await collect(DAY, transport=transport)
    result = await collect(DAY, partial=True, transport=transport)
    assert "news" not in result.channels and len(result.stories) == 5
    assert all(u.host in {"zizb.ai", "huggingface.co"} for u in log)


def edition(n=12, *, day=DAY):
    stories = tuple(Story("论文" if i >= 11 else "技术", f"项目{i}", f"公开材料{i}",
                          f"https://example.org/{day}/{i}", str(day) if i >= 11 else "",
                          f"https://second.org/{i}") for i in range(1, n + 1))
    return Edition(day, stories, tuple(CHANNELS))


def completion(n=12):
    return {"items": [{"id": i, "category": "开发", "title": f"项目{i}更新", "brief": f"第{i}个变化。",
                        "detail": DETAIL} for i in range(1, n + 1)], "pick": min(3, n), "comment": "我更想知道实际能省多少时间。"}


def model(n=12):
    return SimpleNamespace(complete=AsyncMock(return_value=json.dumps(completion(n))))


async def test_one_generation_preserves_source_ids_and_numbering():
    m = model()
    doc = completion()
    doc["items"][0]["id"], doc["items"][2]["id"] = "3", 1
    doc["items"][0]["url"] = "https://fabricated.example.org/"
    m.complete.return_value = "```json\n" + json.dumps(doc) + "\n```"
    issue = await generate(m, edition(), ["昨日话题"])
    m.complete.assert_awaited_once()
    messages, = m.complete.await_args.args
    assert [msg["role"] for msg in messages] == ["system", "user"]
    assert "昨日话题" in messages[-1]["content"] and "公开材料1" in messages[-1]["content"]
    brief, forward = issue.render()
    assert len(forward["nodes"]) == 12 and len(brief) < 3500 and all(len(n) < 3500 for n in forward["nodes"])
    assert brief.count("红莉栖划重点") == 1 and "划重点 · ①" in brief and "⑥" not in brief
    for i, item in enumerate(issue.items):
        node = forward["nodes"][i]
        assert node.startswith(NUMBERS[i]) and item.brief in node and item.url in node
        assert (item.brief in brief) == (i < 5)
    assert "fabricated" not in str(forward)
    assert "/3" in forward["nodes"][0] and "https://second.org/3" in forward["nodes"][0]
    assert str(DAY) in forward["nodes"][-1] and "论文" in forward["nodes"][-1]


@pytest.mark.parametrize("invalid", [
    {"id": True}, {"id": 0}, {"id": 2}, {"id": 55}, {"title": "项目2更新"}, {"category": "造假"},
    {"brief": "https://example.net/伪造"}, {"detail": "无依据"}, {"title": "[CQ:at,qq=all]"},
])
async def test_invalid_model_output_has_only_one_retry(invalid):
    m = model()
    doc = completion()
    doc["items"][0].update(invalid)
    m.complete.side_effect = [json.dumps(doc), LLMUnavailable("failed")]
    with pytest.raises(InvalidIssue):
        await generate(m, edition())
    assert m.complete.await_count == 2


async def test_a_short_valid_edition_is_accepted_without_filling_slots_or_paper_quota():
    m = model()
    m.complete.side_effect = [json.dumps(completion(9)), json.dumps(completion())]
    assert len((await generate(m, edition())).items) == 9 and m.complete.await_count == 1
    m = model(2)
    issue = await generate(m, edition(2))
    assert "速览" in issue.render()[0] and "③" not in issue.render()[0]
    assert len(issue.items) == 2 and "2 条" in issue.render()[1]["title"]
    m.complete.assert_awaited_once()


async def test_duplicate_events_require_merging_even_with_different_urls():
    current = edition(2)
    current = replace(current,stories=tuple(replace(story,event_key="same-release") for story in current.stories))
    m = model()
    m.complete.side_effect = [json.dumps(completion(2)),json.dumps(completion(1))]
    issue = await generate(m,current)
    assert len(issue.items) == 1 and m.complete.await_count == 2


async def test_no_important_news_stops_generation_without_padding():
    m = model()
    m.complete.return_value = '{"items":[],"pick":null,"comment":""}'
    with pytest.raises(NoImportantNews):
        await generate(m,edition())
    m.complete.assert_awaited_once()


@pytest.fixture
def app(tmp_path):
    settings = Settings(_env_file=None, bot_qq=8, owner_qq=9, data_dir=tmp_path, allowed_groups="10",
                        napcat_http_url="https://onebot.example.org", onebot_access_token="test",
                        qq_protocol_backend="neronet", notification_interval=.5)
    db = Database(settings.database_path)
    db.set_state("features", "aidaily", True)
    llm = model()
    source = AsyncMock(return_value=edition())
    clock = SimpleNamespace(now=datetime(2031, 1, 5, 8, 47, tzinfo=ZONE))
    digest = DailyDigest(settings, db, llm, source=source, clock=lambda: clock.now.timestamp())
    return SimpleNamespace(s=settings, db=db, llm=llm, source=source, clock=clock, d=digest)


def rows(app):
    with app.db.transaction() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM outbox ORDER BY id")]


@pytest.mark.parametrize("hour,minute,expected", [(1, 1, False), (7, 2, True), (8, 21, True), (9, 59, True),
                                                  (11, 59, True), (12, 0, False), (17, 5, False)])
async def test_flexible_morning_uses_hong_kong_even_when_configured_elsewhere(app, hour, minute, expected):
    app.s.timezone = "America/New_York"
    app.clock.now = app.clock.now.replace(hour=hour, minute=minute)
    assert (await app.d.tick() == "queued") is expected
    assert app.source.await_count == int(expected)
    if expected:
        assert datetime.fromtimestamp(rows(app)[0]["expires_at"], ZONE).hour == 12


async def test_waits_on_source_failure_but_publishes_a_short_valid_morning_edition(app):
    app.source.side_effect = [FeedUnavailable(), edition(3), edition(3)]
    app.llm.complete.return_value = json.dumps(completion(3))
    assert await app.d.tick() == "waiting"
    restarted = DailyDigest(app.s, Database(app.db.path), app.llm, clock=app.d.clock, source=app.source)
    assert await restarted.tick() == "waiting" and app.source.await_count == 1
    app.clock.now += timedelta(minutes=18)
    assert await restarted.tick() == "queued"
    app.llm.complete.assert_awaited_once()
    assert "3 条" in rows(app)[0]["body"] and len(rows(app)) == 1


async def test_first_issue_immediately_even_after_midnight_once_per_delivery_date(app):
    app.clock.now = app.clock.now.replace(hour=0)
    issue = await generate(app.llm, edition(day=YESTERDAY))
    assert app.d.publish(issue, initial=True)
    assert not app.d.publish(issue, initial=True)
    assert str(YESTERDAY) in rows(app)[0]["body"]
    app.clock.now = app.clock.now.replace(hour=9)
    assert await app.d.tick() == "done"
    assert len(rows(app)) == 1
    app.source.assert_not_awaited()


async def test_restart_concurrent_tick_and_week_history(app):
    another = DailyDigest(app.s, Database(app.db.path), app.llm, source=app.source, clock=app.d.clock)
    results = await asyncio.gather(app.d.tick(), another.tick())
    assert results.count("queued") == 1 and len(rows(app)) == 1
    assert app.source.await_count == app.llm.complete.await_count == 1
    assert await another.tick() == "done"
    for advance in (1, 7):
        app.clock.now += timedelta(days=advance)
        app.source.return_value = edition(day=app.clock.now.date())
        assert await another.tick() == "queued"
        sent = app.source.await_args.args[1]
        if advance == 1:
            assert f"https://example.org/{DAY}/11" in sent
            assert "项目11更新" in app.llm.complete.await_args.args[0][1]["content"]
        else:
            assert not sent
    assert len(rows(app)) == 3


async def test_abort_on_disable_during_generation_or_crossing_noon(app):
    async def disable(*args, **kwargs):
        app.db.set_state("features", "aidaily", False)
        return json.dumps(completion())
    app.llm.complete.side_effect = disable
    assert await app.d.tick() == "skipped" and not rows(app)
    assert await app.d.tick() == "disabled"

    async def delay(*args, **kwargs):
        app.clock.now = app.clock.now.replace(hour=12)
        return json.dumps(completion())
    app.db.set_state("features", "aidaily", True)
    app.llm.complete.side_effect = delay
    app.clock.now = app.clock.now.replace(hour=11, minute=55)
    assert await app.d.tick() == "skipped" and not rows(app)


async def test_generation_failure_is_bounded_for_the_day(app):
    app.llm.complete.side_effect = LLMUnavailable("fixture only")
    assert await app.d.tick() == "waiting"
    app.clock.now += timedelta(hours=1)
    assert await app.d.tick() == "waiting"
    assert app.llm.complete.await_count == 2 and not rows(app)
    assert "未通过检查" in app.d.status()


async def test_quiet_morning_retries_later_without_sending_filler(app):
    app.llm.complete.return_value = '{"items":[],"pick":null,"comment":""}'
    assert await app.d.tick() == "waiting" and not rows(app)
    assert "不凑数" in app.d.status()
    app.clock.now += timedelta(minutes=18)
    app.llm.complete.return_value = json.dumps(completion(3))
    assert await app.d.tick() == "queued"


async def test_daily_research_budget_survives_restart_without_blocking_fallback(app):
    app.source.research_ready = True
    app.source.side_effect = [NoImportantNews(),NoImportantNews(),edition(3)]
    app.llm.complete.return_value = json.dumps(completion(3))
    assert await app.d.tick() == "waiting"
    app.clock.now += timedelta(minutes=18)
    restarted = DailyDigest(app.s,Database(app.db.path),app.llm,clock=app.d.clock,source=app.source)
    assert await restarted.tick() == "waiting"
    app.clock.now += timedelta(minutes=18)
    assert await restarted.tick() == "queued"
    assert [call.kwargs["allow_research"] for call in app.source.await_args_list] == [True,True,False]
    assert "2/2" in restarted.status()


async def test_writer_fallback_preserves_verified_material_and_receipt_pipeline(app):
    app.llm.complete.side_effect = LLMUnavailable("gpt quota")
    fallback = model(3)
    app.d.fallback_llm = fallback
    assert await app.d.tick() == "queued"
    fallback.complete.assert_awaited_once()
    assert len(rows(app)) == 1 and rows(app)[0]["message_format"] == "text"


async def test_unconfigured_fallback_does_not_replace_available_primary_writer(app):
    fallback = SimpleNamespace(configured=False,complete=AsyncMock(side_effect=AssertionError("disabled fallback")))
    app.d.fallback_llm = fallback
    app.source.stats = {"fallback":True}
    assert await app.d.tick() == "queued"
    fallback.complete.assert_not_awaited()
    app.llm.complete.assert_awaited_once()


def dispatcher(app, responses):
    sent = []

    def onebot(req):
        sent.append((req.url.path, json.loads(req.content)))
        result = responses.pop(0)
        if isinstance(result, httpx.HTTPError):
            raise result
        return httpx.Response(200, json=result)

    qq = NapCatClient(app.s, httpx.MockTransport(onebot))
    qq.ready = AsyncMock(return_value=True)
    d = Dispatcher(app.s, app.db, qq)
    return d, sent


def receipt(mid):
    return {"status": "ok", "retcode": 0, "data": {"message_id": mid}}


async def test_real_onebot_payload_private_in_order_restart_and_manual_detail(app):
    assert await app.d.tick() == "queued"
    d, sent = dispatcher(app, [receipt(-5)])
    assert len(rows(app)) == 1 and not app.d.latest()["receipts"]
    await d.tick()
    assert sent[0][0] == "/send_private_msg"
    assert sent[0][1]["user_id"] == 9 and "group_id" not in sent[0][1]
    assert [r["status"] for r in rows(app)] == ["sent", "pending"]
    assert app.d.latest()["receipts"] == {"brief": -5}
    d, other = dispatcher(app, [receipt(12), receipt(13)])
    assert await d.tick() == "media_uploading"
    await d.media_task
    assert await d.tick() == "ok"
    action, data = other[0]
    assert action == "/send_private_forward_msg" and data["user_id"] == 9 and "group_id" not in data
    assert len(data["messages"]) == 13
    for i, node in enumerate(data["messages"]):
        assert node["data"]["name"] == "Kurisu · AI 日报" and node["data"]["uin"] == "8"
        if i:
            assert node["data"]["content"][0]["data"]["text"].startswith(NUMBERS[i-1])
    assert app.d.latest()["receipts"] == {"brief": -5, "detail": 12}
    assert app.d.status().count("已确认") == 2
    assert app.d.request_detail(560) and app.d.request_detail(560)
    assert len(rows(app)) == 3
    await d.tick()
    await d.media_task
    assert len(other) == 2 and d.cs_results is None
    assert app.d.latest()["receipts"]["detail"] == 12


@pytest.mark.parametrize("on_detail", [False, True])
@pytest.mark.parametrize("response", [receipt(None), receipt(0), receipt(""), receipt(True),
                                      httpx.ReadTimeout("uncertain")])
async def test_ambiguous_receipts_never_replay_or_unlock_wrong_phase(app, on_detail, response):
    await app.d.tick()
    if on_detail:
        before, _ = dispatcher(app, [receipt(12)])
        await before.tick()
    d, sent = dispatcher(app, [response])
    await d.tick()
    if d.media_task:
        await d.media_task
    assert rows(app)[-1]["status"] == "uncertain"
    reset, outbound = dispatcher(app, [])
    await reset.tick()
    assert len(sent) == 1 and not outbound
    assert len(rows(app)) == 1 + int(on_detail)


async def test_reject_retargeted_tampered_or_disabled_notification(app):
    await app.d.tick()
    row, = rows(app)
    assert allowed(app.s, app.db, row)
    for change in (dict(target_kind="group", target_id=10), dict(target_id=10), dict(body="changed"),
                   dict(message_format="forward"), dict(dedupe_key=row["dedupe_key"].replace("brief", "detail"))):
        assert not allowed(app.s, app.db, {**row, **change})
    app.db.set_state("features", "aidaily", False)
    d, sent = dispatcher(app, [])
    await d.tick()
    assert not sent and rows(app)[0]["status"] == "cancelled"


async def test_owner_private_command_permissions_and_cache_only_reads(app):
    bot = Router(app.s, app.db, llm=app.llm)
    command = Request(8, 9, "private", 9, "#AI日报", message_id=333)
    assert "没有" in await bot.handle(command)
    assert await bot.handle(replace(command, user_id=55, target_id=55)) is None
    assert await bot.handle(replace(command, target_id=55)) is None
    assert "仅供主人" in await bot.handle(replace(command, kind="group", target_id=10))
    assert "#AI日报" in await bot.handle(replace(command, text="#help AI日报"))
    assert "#AI日报" not in await bot.handle(replace(command, kind="group", target_id=10, text="#help"))
    await app.d.tick()
    assert await bot.handle(command) == app.d.latest()["brief"]
    assert "速览" in await bot.handle(replace(command, text="#AI日报 状态"))
    assert await bot.handle(replace(command, text="#AI日报 详细")) is None
    assert len(rows(app)) == 2
    assert "已关闭" in await bot.handle(replace(command, text="#feature aidaily off"))
    assert "已关闭" in await bot.handle(replace(command, text="#AI日报 详细"))
    assert "已开启" in await bot.handle(replace(command, text="#feature aidaily on"))
    app.llm.complete.assert_awaited_once()


async def test_aidaily_plugin_uses_gpt_when_configured_and_allows_longer_summaries(app):
    from apps.qqbot.plugins.aidaily import _digest

    bot = Router(app.s, app.db, llm=app.llm)
    gpt_stub = SimpleNamespace(configured=True, complete=AsyncMock())
    bot.chat.gpt_llm = gpt_stub

    # Uses GPT when configured and features:gpt is enabled.
    app.db.set_state("features", "gpt", True)
    assert _digest(bot).llm is gpt_stub

    # Falls back to default DeepSeek llm when feature is disabled or GPT is unconfigured.
    app.db.set_state("features", "gpt", False)
    assert _digest(bot).llm is bot.llm
    app.db.set_state("features", "gpt", True)
    gpt_stub.configured = False
    assert _digest(bot).llm is bot.llm
    gpt_stub.configured = True

    # Longer brief (~60 chars), detail (~320 chars), comment (~160 chars) are accepted and render under QQ limits.
    long_brief = "OpenAI 今日正式向全量开发者开放新一代推理模型与实时调试工作流" * 1 + "，并将单次工具调用上下文窗口扩大至 128K。"
    long_detail = (
        "新版本在底层调度上把多步工具调用与结构化校验拆分到独立执行队列中，显著降低了长链路任务在高并发场景下的超时率。"
        "官方基准显示，典型代码重构与多文档摘要场景的端到端延迟下降约三成，同时在工具参数校验失败时支持就地局部重试而不丢失前序状态。"
        "此次更新还针对跨仓库检索和大规模上下文增量缓存做了内存隔离优化，避免了旧版在多线程协同生成时偶发的状态污染或重复拉取问题。"
        "不过当前免费层与低阶套餐仍限制并发任务数量，部分旧版 SDK 协议头也需要手动升级兼容，生产迁移前建议先压测配额消耗与账单上限。"
    )
    long_comment = (
        "把长链路校验拆成独立状态机确实比盲目堆上下文稳得多，尤其对工程落地最头疼的中途断链很有帮助；"
        "但免费层和低阶套餐的并发配额依旧收得很紧，真要放进团队生产流水线里，还得先把限流与兜底降级策略跑通再切流量。"
    )
    assert 40 <= len(long_brief) <= 180
    assert 200 <= len(long_detail) <= 900
    assert 100 <= len(long_comment) <= 320

    doc = {
        "items": [
            {
                "id": i,
                "category": "开发",
                "title": f"重点更新条目 {i}：推理调度器全面升级并扩展开发者上下文能力",
                "brief": long_brief if i == 1 else f"第 {i} 条摘要聚焦核心架构调整与近期发布的时间线细节说明。",
                "detail": long_detail,
            }
            for i in range(1, 13)
        ],
        "pick": 1,
        "comment": long_comment,
    }
    gpt_stub.complete.return_value = json.dumps(doc, ensure_ascii=False)
    issue = await generate(_digest(bot).llm, edition())
    brief_text, forward = issue.render()
    assert long_brief in brief_text
    assert long_comment in brief_text
    assert len(brief_text) < 3500
    assert all(len(node) < 3500 for node in forward["nodes"])

    # Outputs exceeding updated limits still fail validation.
    over_doc = {
        "items": [
            {
                "id": 1,
                "category": "开发",
                "title": "过长测试",
                "brief": "简" * 181,
                "detail": long_detail,
            }
        ],
        "pick": 1,
        "comment": long_comment,
    }
    gpt_stub.complete.side_effect = [json.dumps(over_doc, ensure_ascii=False), LLMUnavailable("stop")]
    with pytest.raises(InvalidIssue):
        await generate(_digest(bot).llm, edition(1))
