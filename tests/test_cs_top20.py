"""Offline tests for HLTV Top 20 Players release tracking, notifications, and board queries."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from apps.qqbot.router import Request, Router
from packages.core.config import Settings
from packages.core.cs_hltv import HltvClient, HltvError
from packages.core.cs_top20 import (
    parse_top20_archive,
    parse_top20_article,
    parse_top20_rss,
    parse_top20_title,
)
from packages.core.db import Database
from packages.core.llm import LLMUnavailable
from packages.core.napcat import NapCatClient
from packages.core.notifications import Dispatcher


def _rss_bytes(items: list[tuple[str, str, float]]) -> bytes:
    rows = []
    for title, url, ts in items:
        pub = format_datetime(datetime.fromtimestamp(ts, tz=timezone.utc))
        rows.append(f"<item><title>{title}</title><link>{url}</link><pubDate>{pub}</pubDate></item>")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0"><channel><title>HLTV.org News</title>'
        + "".join(rows)
        + "</channel></rss>"
    ).encode("utf-8")


ARCHIVE_HTML = b"""
<html><body>
  <a href="/news/43616/video-hltvs-top-20-players-of-2025-fragmovie">
    <div class="newstext">Video: HLTV's Top 20 players of 2025 fragmovie</div>
    <div class="newsrecent">2026-01-11</div>
  </a>
  <a href="/news/43492/top-20-players-of-2025-final-list">
    <div class="newstext">Top 20 players of 2025: Final list</div>
    <div class="newsrecent">2026-01-10</div>
  </a>
  <a href="/news/43610/top-20-players-of-2025-zywoo-1">
    <div class="newstext">Top 20 players of 2025: ZywOo (1)</div>
    <div class="newsrecent">2026-01-10</div>
  </a>
  <a href="/news/43609/top-20-players-of-2025-donk-2">
    <div class="newstext">Top 20 players of 2025: donk (2)</div>
    <div class="newsrecent">2026-01-10</div>
  </a>
  <a href="/news/43585/top-20-players-of-2025-m0nesy-4">
    Top 20 players of 2025: m0NESY (4) 2026-01-09 246 comments
  </a>
</body></html>
"""

ARTICLE_HTML = b"""
<html><body>
  <h1 class="headline">Top 20 players of 2025: ZywOo (1)</h1>
  <div class="headertext">ZywOo claims a record-breaking fourth Player of the Year award after eight MVPs in 2025.</div>
  <div class="newstext-con">
    <h2>Top 20 players of 2025: Introduction</h2>
    <p>Mathieu "ZywOo" Herbaut started fast in 2025.</p>
    <h2>Why was ZywOo the best player of 2025?</h2>
    <p>He earned eight MVPs including Austin Major and Budapest Major, tying s1mple's calendar record.</p>
    <p>His 1.38 Major rating and 1.34 playoff rating topped all elite contenders.</p>
    <h3>Bold prediction by 1xBet</h3>
    <p>Ulysse "Katkame" Thiebault, a French 16-year-old AWPer with huge potential.</p>
  </div>
  <div class="newsdsl-tournament-stat-widget">ZywOo 2025 stats | IEM Katowice 1.37 MVP | Austin Major MVP</div>
</body></html>
"""


def test_parse_top20_title_rss_archive_and_article():
    assert parse_top20_title("Top 20 players of 2025: ZywOo (1)") == (2025, "ZywOo", 1)
    assert parse_top20_title("Top 20 players of 2026: m0NESY (#3)") == (2026, "m0NESY", 3)
    assert parse_top20_title("Top 20 players of 2025: Introduction") is None
    assert parse_top20_title("Top 20 players of 2025: Final list") is None
    assert parse_top20_title("Video: HLTV's Top 20 players of 2025 fragmovie") is None
    assert parse_top20_title("Top 20 players of 2025: someone (21)") is None

    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc).timestamp()
    rss = _rss_bytes([
        ("Top 20 players of 2026: sh1ro (12)", "https://www.hltv.org/news/47001/top-20-players-of-2026-sh1ro-12", now),
        ("Top 20 players of 2026: Introduction", "https://www.hltv.org/news/47000/top-20-players-of-2026-introduction", now),
        ("Top 20 players of 2026: evil (11)", "https://evil.example/news/47002/x", now),
    ])
    entries = parse_top20_rss(rss)
    assert len(entries) == 1
    assert (entries[0].year, entries[0].rank, entries[0].player, entries[0].article_id) == (2026, 12, "sh1ro", 47001)

    with pytest.raises(HltvError):
        parse_top20_rss(b'<!DOCTYPE foo><rss><channel><title>HLTV</title></channel></rss>')

    archive_entries = parse_top20_archive(ARCHIVE_HTML)
    assert [(e.year, e.rank, e.player) for e in archive_entries] == [
        (2025, 1, "ZywOo"),
        (2025, 2, "donk"),
        (2025, 4, "m0NESY"),
    ]

    detail = parse_top20_article(ARTICLE_HTML)
    assert "fourth Player of the Year" in detail.lead
    assert len(detail.reasons) == 2 and "eight MVPs" in detail.reasons[0]
    assert "Katkame" in detail.bold_prediction
    assert "Katowice" in detail.highlights


def _make_env(tmp_path, *, clock_now, rss_items=(), archive_html=b"", article_html=ARTICLE_HTML, gpt_reply=None):
    settings = Settings(
        _env_file=None,
        bot_qq=800,
        owner_qq=201,
        data_dir=tmp_path,
        allowed_groups="101,102",
        cs_enabled=True,
        chatgpt_chat_enabled=True,
        napcat_http_url="https://onebot.example.org",
        onebot_access_token="tok",
    )
    db = Database(settings.database_path)
    state = {"now": clock_now, "rss": list(rss_items)}

    def rss_handler(req):
        assert str(req.url) == "https://www.hltv.org/rss/news"
        return httpx.Response(
            200,
            headers={"content-type": "application/rss+xml; charset=UTF-8"},
            content=_rss_bytes(state["rss"]),
        )

    def hltv_handler(req):
        if "/news/archive/" in req.url.path:
            return httpx.Response(200, headers={"content-type": "text/html"}, content=archive_html)
        if req.url.path.startswith("/news/"):
            if isinstance(article_html, Exception):
                raise article_html
            return httpx.Response(200, headers={"content-type": "text/html"}, content=article_html)
        return httpx.Response(404)

    router = Router(settings, db, llm=SimpleNamespace(complete=AsyncMock(return_value="DeepSeek 摘要：表现稳定。")))
    gpt_stub = SimpleNamespace(
        configured=True,
        complete=AsyncMock(
            return_value=gpt_reply
            or "**ZywOo** 2025年斩获8座MVP（含两次Major），评分领跑全球，并推荐法国16岁新星 Katkame。"
        ),
    )
    router.chat.gpt_llm = gpt_stub

    src = HltvClient(settings, transport=httpx.MockTransport(hltv_handler))
    router.cs.source = src
    router.cs.top20.source = src
    router.cs.top20.rss_transport = httpx.MockTransport(rss_handler)
    router.cs.top20.clock = lambda: state["now"]

    sent = []

    def onebot_handler(req):
        sent.append((req.url.path, json.loads(req.content)))
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"message_id": 99}})

    qq = NapCatClient(settings, httpx.MockTransport(onebot_handler))
    qq.ready = AsyncMock(return_value=True)
    dispatcher = Dispatcher(settings, db, qq, cs_results=router.cs)
    return SimpleNamespace(settings=settings, db=db, router=router, state=state, gpt=gpt_stub, dispatcher=dispatcher, sent=sent)


async def test_top20_tick_anti_spam_freshness_delivery_and_fallback(tmp_path):
    base_now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc).timestamp()
    stale_ts = base_now - 3 * 86400  # older than 24h freshness window & before sub
    fresh_ts = base_now - 60

    env = _make_env(
        tmp_path,
        clock_now=base_now,
        rss_items=[
            ("Top 20 players of 2026: oldplayer (20)", "https://www.hltv.org/news/47000/top-20-players-of-2026-oldplayer-20", stale_ts),
            ("Top 20 players of 2026: ZywOo (1)", "https://www.hltv.org/news/47020/top-20-players-of-2026-zywoo-1", fresh_ts),
        ],
    )
    assert env.router.cs.top20.subscribe(101) is True
    assert env.router.cs.top20.subscribe(101) is False

    res = await env.router.cs.top20.tick()
    assert res == "delivered"

    # Only the fresh entry is enqueued; Markdown ** is cleaned; GPT was preferred over DeepSeek.
    with env.db.connect() as conn:
        rows = conn.execute("SELECT * FROM outbox ORDER BY id").fetchall()
    assert len(rows) == 1
    assert rows[0]["dedupe_key"] == "cs:top20:2026:1:group:101"
    assert "**" not in rows[0]["body"]
    assert "第 1 名：ZywOo" in rows[0]["body"]
    assert "https://www.hltv.org/news/47020/top-20-players-of-2026-zywoo-1" in rows[0]["body"]
    env.gpt.complete.assert_awaited_once()

    # Dispatcher verifies through CsResults.delivery_allowed and sends to group 101.
    assert await env.dispatcher.tick() == "ok"
    assert len(env.sent) == 1
    assert env.sent[0][0] == "/send_group_msg"
    assert env.sent[0][1]["group_id"] == 101

    # Second poll does not duplicate delivery; subscribing group 102 after another item fails falls back gracefully.
    env.state["now"] += 200
    assert await env.router.cs.top20.tick() == "ok"
    assert len(env.sent) == 1

    # Subscribing group 102 well after #1 (>1h grace) must NOT backfill #1 to group 102.
    # Test graceful fallback when LLM raises LLMUnavailable on #2.
    env.gpt.complete.side_effect = LLMUnavailable("offline")
    env.state["now"] += 3800
    env.router.cs.top20.subscribe(102)
    env.state["now"] += 300
    env.state["rss"].append(
        ("Top 20 players of 2026: donk (2)", "https://www.hltv.org/news/47019/top-20-players-of-2026-donk-2", env.state["now"] - 10)
    )
    assert await env.router.cs.top20.tick() == "delivered"
    with env.db.connect() as conn:
        out_rows = conn.execute("SELECT dedupe_key, body, status FROM outbox WHERE status='pending' ORDER BY id").fetchall()
    assert {r["dedupe_key"] for r in out_rows} == {"cs:top20:2026:2:group:101", "cs:top20:2026:2:group:102"}
    assert "明日之星推荐" in out_rows[0]["body"]

    # Removing group 102 cancels its pending cs:top20 notification and clears subscription.
    await env.router.handle(Request(800, 201, "private", 201, "#group remove 102"))
    assert env.router.cs.top20.subscriptions(102) == []
    with env.db.connect() as conn:
        cancelled = conn.execute(
            "SELECT status FROM outbox WHERE dedupe_key='cs:top20:2026:2:group:102'"
        ).fetchone()
    assert cancelled["status"] == "cancelled"


async def test_cs_plugin_top20_commands_permissions_and_board(tmp_path):
    now = datetime(2026, 12, 17, 9, 30, tzinfo=timezone.utc).timestamp()
    env = _make_env(tmp_path, clock_now=now, archive_html=ARCHIVE_HTML)

    # Group member CANNOT manage subscriptions
    denied = await env.router.handle(Request(800, 202, "group", 101, "#cs 关注 101 top20", addressed=False))
    assert "仅供主人" in denied

    # Owner subscribes group 101, views list and status
    assert "已开启" in await env.router.handle(Request(800, 201, "private", 201, "#cs 关注 101 top20"))
    listing = await env.router.handle(Request(800, 201, "private", 201, "#cs 列表"))
    assert "群 101 · HLTV Top 20" in listing
    status = await env.router.handle(Request(800, 201, "private", 201, "#cs 状态"))
    assert "Top 20 追踪" in status

    # Allowed group member can query #cs top20 2025 (loads archive without broadcasting)
    board_2025 = await env.router.handle(Request(800, 202, "group", 101, "#cs top20 2025", addressed=False))
    assert "HLTV 2025 年度 TOP 20（已公布 3/20）" in board_2025
    assert "#1  ZywOo" in board_2025 and "#2  donk" in board_2025 and "#4  m0NESY" in board_2025
    assert not env.sent  # Board lookup never sends broadcasts

    # Default #cs top20 resolves to 2026 in Dec 2026; before announcement shows empty notice cleanly
    board_default = await env.router.handle(Request(800, 202, "group", 101, "#cs top20", addressed=False))
    assert "2026 年度 TOP 20 暂未开始公布" in board_default

    # Unsubscribe works cleanly
    assert "已取消 Top 20 追踪" in await env.router.handle(Request(800, 201, "private", 201, "#cs 取消 101 top20"))
    assert "没有开启" in await env.router.handle(Request(800, 201, "private", 201, "#cs 取消 101 top20"))
