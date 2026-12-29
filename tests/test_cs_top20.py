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


async def test_top20_tick_anti_spam_freshness_delivery_and_fallback(tmp_path, monkeypatch):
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

    # Use the same simulated release clock for both the feed and its six-hour delivery window.
    import time
    from packages.core import notifications
    monkeypatch.setattr(notifications, "time", SimpleNamespace(time=env.router.cs.top20.clock, monotonic=time.monotonic))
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


async def test_poster_order_shared_cache_and_revocation(tmp_path,monkeypatch):
    from packages.core import top20_posters as cards
    import time
    now=time.time()
    env=_make_env(tmp_path,clock_now=now,rss_items=[('Top 20 players of 2026: foo (19)','https://www.hltv.org/news/47000/top-20-players-of-2026-foo-19',now)])
    svc=env.router.cs.top20
    svc.subscribe(101)
    svc.subscribe(102)
    assert await svc.tick()=='delivered'
    fetch=AsyncMock(return_value=(b'official','url',{'comment':'test'}))
    monkeypatch.setattr(cards.art,'official',fetch)
    await cards.tick(svc,None)
    with env.db.connect() as c:
        assert c.execute('SELECT count(*) FROM top20_sends').fetchone()[0]==0
    for _ in range(2):await env.dispatcher.tick()
    await cards.tick(svc,None)
    await cards.tick(svc,None)
    with env.db.connect() as c:
        assert c.execute('SELECT count(*) FROM top20_sends').fetchone()[0]==2
    svc.unsubscribe(102)
    await env.dispatcher.tick()
    await env.dispatcher.media_task
    assert len(env.sent)==3
    assert env.sent[-1][1]['group_id']==101
    assert env.sent[-1][1]['message'][0]['type']=='image'
    env.db.set_state('top20_cards','auto',True)
    with env.db.transaction() as c:
        c.execute("UPDATE top20_cards SET fan=?,state='ready'",(b'parody',))
    await cards.tick(svc,None)
    await env.dispatcher.tick()
    await env.dispatcher.media_task
    assert env.sent[-1][1]['message'][1]['data']['text'].endswith('test')
    assert fetch.await_count==1
    with env.db.connect() as c:
        assert c.execute("SELECT count(*) FROM outbox WHERE status='sent'").fetchone()[0]==4
        assert c.execute('SELECT count(*) FROM outbox').fetchone()[0]==5


async def test_poster_archive_and_sample(tmp_path):
    from services.admin_web.server import create_app,AdminConfig
    from services.admin_web.auth import password_hash
    from packages.core import top20_posters as cards
    from PIL import Image
    import time,io
    env=_make_env(tmp_path,clock_now=time.time())
    env.router.cs.top20.subscribe(101)
    buf=io.BytesIO()
    Image.new('RGB',(1200,1350)).save(buf,'PNG')
    raw=buf.getvalue()
    with env.db.transaction() as c:
        cards.schedule(c,2026,20,101,time.time())
        assert not c.execute('SELECT * FROM top20_targets').fetchall()
        c.execute("INSERT INTO cs_top20_entries VALUES(2026,20,1,'foo','','',0,'',0)")
        c.execute("INSERT INTO top20_cards(year,rank,state,original,art,fan,info) VALUES(2026,20,'ready',?,?,?,?)",
            (raw,raw,raw,json.dumps(dict(year=2026,rank=20,player='foo',team='test',layout='left65'))))
    origin='https://admin.example'
    app=create_app(tmp_path,AdminConfig(origin,password_hash('synthetic-admin-password')),settings=env.settings)
    path='/api/workspace/top20-posters'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url=origin) as client:
        assert (await client.get(path+'/2026/20/fan')).status_code==401
        session=await client.post('/api/login',json={'password':'synthetic-admin-password'},headers={'Origin':origin})
        auth={'Origin':origin,'X-CSRF-Token':session.json()['csrf_token']}
        edit=dict(group=101,action='edit',alias='测试',comment='测试短评')
        assert (await client.post(path,json=edit)).status_code==403
        assert (await client.post(path,json=edit,headers=auth)).status_code==200
        assert (await client.post(path,json=edit,headers=auth)).status_code==409
        assert (await client.get(path+'/2026/20/fan')).content.startswith(b'\x89PNG')
        assert (await client.get(path+'?group=101')).json()['entries'][0]['info']['alias']=='测试'
        assert (await client.post(path,json=dict(action='send',group=102,kind='fan',version=1),headers=auth)).status_code==409


async def test_card_filter_and_missing_key(tmp_path,monkeypatch):
    from packages.core import top20_art as art,top20_posters as cards
    import time
    first='https://img-cdn.hltv.org/gallerypicture/first.png'
    html=f'<div class="newstext-con"><img class="image" src="https://evil.example/a"><img class="image" data-image-overlay="{first}" src="{first}"></div>'
    assert art.candidates(html)==[first]
    now=time.time()
    env=_make_env(tmp_path,clock_now=now,rss_items=[('Top 20 players of 2026: foo (19)','https://www.hltv.org/news/47000/top-20-players-of-2026-foo-19',now)])
    svc=env.router.cs.top20
    svc.subscribe(101)
    svc.settings.chatgpt_search_dir=tmp_path
    await svc.tick()
    monkeypatch.setattr(art,'official',AsyncMock(return_value=(b'original',first,{'layout':'left65'})))
    env.db.set_state('top20_cards','auto',True)
    for _ in range(3):
        await cards.tick(svc,None)
    with env.db.connect() as c:
        assert c.execute('SELECT state FROM top20_cards').fetchone()[0]=='config'
        assert c.execute("SELECT count(*) FROM outbox WHERE target_kind='private'").fetchone()[0]==1
    (tmp_path/'top20-image.key').write_text('test')
    monkeypatch.setattr(art,'generate',AsyncMock(return_value=b'background'))
    monkeypatch.setattr(art,'compose',lambda *a:b'poster')
    await cards.tick(svc,None)
    with env.db.connect() as c:
        assert c.execute('SELECT fan FROM top20_cards').fetchone()[0]==b'poster'


def test_official_pixels_preserved_and_unknown_layout_rejected():
    from packages.core.top20_art import compose,decode
    from PIL import Image
    import io
    p=io.BytesIO()
    Image.new('RGB',(1200,1350),'gold').save(p,'PNG')
    bg=io.BytesIO()
    Image.new('RGB',(1024,1024),'green').save(bg,'PNG')
    info={'alias':'独吞魔','comment':'测试','layout':'left65','year':2026}
    result=decode(compose(bg.getvalue(),info,p.getvalue()))
    original=decode(p.getvalue())
    assert result.crop((50,85,767,1260)).tobytes()==original.crop((50,85,767,1260)).tobytes()
    assert result.crop((858,1020,1275,1165)).tobytes()==original.crop((783,1020,1200,1165)).tobytes()
    assert result.getpixel((950,230))==(0,128,0)
    with pytest.raises(ValueError):
        compose(bg.getvalue(),dict(info,layout='other'),p.getvalue())


async def test_manual_gemini_background_upload_preview_edit_and_explicit_send(tmp_path):
    from services.admin_web.server import create_app, AdminConfig
    from services.admin_web.auth import password_hash
    from packages.core import top20_art as art, top20_posters as cards
    from PIL import Image
    import io, time

    now = time.time()
    env = _make_env(
        tmp_path,
        clock_now=now,
        rss_items=[('Top 20 players of 2026: bar (19)', 'https://www.hltv.org/news/47001/top-20-players-of-2026-bar-19', now)],
    )
    env.settings.chatgpt_search_dir = tmp_path
    svc = env.router.cs.top20
    svc.subscribe(101)
    svc.subscribe(102)
    assert await svc.tick() == 'delivered'

    orig_buf = io.BytesIO()
    Image.new('RGB', (1200, 1350), 'gold').save(orig_buf, 'PNG')
    orig_raw = orig_buf.getvalue()

    # Create an EXIF-oriented JPEG (Orientation=6: 90 deg CW display) to verify exif_transpose
    exif_src = Image.new('RGB', (1024, 1024), (20, 20, 20))
    # Paint the stored top band green so 90 deg CW transpose moves it to the right half (x > 512)
    exif_src.paste((0, 128, 0), (0, 0, 1024, 512))
    exif = Image.Exif()
    exif[274] = 6  # Orientation = Rotate 90 CW
    bg_buf = io.BytesIO()
    exif_src.save(bg_buf, 'JPEG', quality=95, exif=exif.tobytes())
    bg_raw = bg_buf.getvalue()

    small_buf = io.BytesIO()
    Image.new('RGB', (100, 100), 'green').save(small_buf, 'PNG')

    info = {'year': 2026, 'rank': 19, 'player': 'bar', 'layout': 'left65', 'alias': '偷分王', 'comment': '测试短评'}
    env.db.set_state('top20_cards', 'auto', True)
    with env.db.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO top20_cards(year,rank,original,info,state,version) VALUES(2026,19,?,?,'config',1)",
            (orig_raw, json.dumps(info, ensure_ascii=False)),
        )
        # Mark announcements & originals as sent and create active 24h targets for BOTH groups.
        for gid in (101, 102):
            c.execute("UPDATE outbox SET status='sent' WHERE dedupe_key=?", (f'cs:top20:2026:19:group:{gid}',))
            env.db.enqueue(f'cs:top20:2026:19:group:{gid}:original', 'group', gid, f'cs:top20:2026:19:group:{gid}:original', now + 3600, c, message_format='image')
            c.execute("UPDATE outbox SET status='sent' WHERE dedupe_key=?", (f'cs:top20:2026:19:group:{gid}:original',))
            c.execute("INSERT OR IGNORE INTO top20_targets SELECT 2026,19,group_id,created_at,? FROM cs_top20_subscriptions WHERE group_id=?", (now + 3600, gid))

    origin = 'https://admin.example'
    app = create_app(tmp_path, AdminConfig(origin, password_hash('synthetic-admin-password')), settings=env.settings)
    base = '/api/workspace/top20-posters'
    upload_url = base + '/2026/19/background?group=101&version=1'

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
        assert (await client.post(upload_url, content=bg_raw, headers={'Origin': origin, 'Content-Type': 'image/jpeg'})).status_code == 401
        login = await client.post('/api/login', json={'password': 'synthetic-admin-password'}, headers={'Origin': origin})
        auth = {'Origin': origin, 'X-CSRF-Token': login.json()['csrf_token']}

        meta = (await client.get(base + '?group=101')).json()
        assert meta['prompt'] == art.PROMPT
        assert meta['prompt_version'] == art.VERSION
        assert meta['has_api_key'] is False
        assert meta['broadcast_groups'] == [101, 102]

        # Download endpoint returns matching extension via Content-Disposition
        dl = await client.get(base + '/2026/19/original?download=1')
        assert dl.status_code == 200
        assert 'filename="hltv-top20-2026-19-original.png"' in dl.headers.get('content-disposition', '')
        assert dl.content == orig_raw

        (tmp_path / 'top20-image.key').write_text('dummy-key')
        assert (await client.get(base + '?group=101')).json()['has_api_key'] is True
        (tmp_path / 'top20-image.key').unlink()

        assert (await client.post(upload_url, content=bg_raw, headers={'Origin': origin, 'Content-Type': 'image/jpeg'})).status_code == 403
        assert (await client.post(upload_url, content=bg_raw, headers={'Origin': 'https://evil.example', 'X-CSRF-Token': auth['X-CSRF-Token'], 'Content-Type': 'image/jpeg'})).status_code == 403
        assert (await client.post(base + '/2026/19/background?group=999&version=1', content=bg_raw, headers={**auth, 'Content-Type': 'image/jpeg'})).status_code == 403
        assert (await client.post(upload_url, content=b'not-an-image', headers={**auth, 'Content-Type': 'image/png'})).status_code == 422
        assert (await client.post(upload_url, content=small_buf.getvalue(), headers={**auth, 'Content-Type': 'image/png'})).status_code == 422
        assert (await client.post(base + '/2026/19/background?group=101&version=99', content=bg_raw, headers={**auth, 'Content-Type': 'image/jpeg'})).status_code == 409

        # Missing official card rejected
        with env.db.transaction() as c:
            c.execute("INSERT INTO cs_top20_entries VALUES(2026,18,2,'baz','','',0,'',0)")
        assert (await client.post(base + '/2026/18/background?group=101&version=0', content=bg_raw, headers={**auth, 'Content-Type': 'image/jpeg'})).status_code == 409

        # Unknown layout rejected
        with env.db.transaction() as c:
            c.execute("INSERT INTO top20_cards(year,rank,original,info,state,version) VALUES(2026,18,?,?,'config',0)",
                      (orig_raw, json.dumps({**info, 'rank': 18, 'player': 'baz', 'layout': 'other'})))
        assert (await client.post(base + '/2026/18/background?group=101&version=0', content=bg_raw, headers={**auth, 'Content-Type': 'image/jpeg'})).status_code == 422

        # Valid upload saves as preview and does NOT auto-dispatch even with auto=True and active targets
        ok = await client.post(upload_url, content=bg_raw, headers={**auth, 'Content-Type': 'image/jpeg'})
        assert ok.status_code == 200 and ok.json() == {'ok': True, 'version': 2, 'state': 'preview'}

        with env.db.connect() as c:
            card = c.execute("SELECT state,model,prompt_version,version,fan FROM top20_cards WHERE year=2026 AND rank=19").fetchone()
            assert (card['state'], card['model'], card['prompt_version'], card['version']) == ('preview', 'manual-upload', art.VERSION, 2)
            assert c.execute("SELECT count(*) FROM outbox WHERE dedupe_key LIKE '%:fan%'").fetchone()[0] == 0
            assert c.execute("SELECT count(*) FROM top20_sends WHERE kind='fan'").fetchone()[0] == 0

        # Background tick must NEVER auto-dispatch a preview card (with or without API key)
        await cards.tick(svc, None)
        (tmp_path / 'top20-image.key').write_text('dummy-key')
        await cards.tick(svc, None)
        (tmp_path / 'top20-image.key').unlink()
        with env.db.connect() as c:
            assert c.execute("SELECT state FROM top20_cards WHERE year=2026 AND rank=19").fetchone()[0] == 'preview'
            assert c.execute("SELECT count(*) FROM outbox WHERE dedupe_key LIKE '%:fan%'").fetchone()[0] == 0
            assert c.execute("SELECT count(*) FROM top20_sends WHERE kind='fan'").fetchone()[0] == 0

        # Verify EXIF orientation was applied (right side is green, left panel/rank preserve original pixels)
        composed = art.decode((await client.get(base + '/2026/19/fan')).content)
        original = art.decode(orig_raw)
        assert composed.crop((50, 85, 767, 1260)).tobytes() == original.crop((50, 85, 767, 1260)).tobytes()
        assert composed.crop((858, 1020, 1275, 1165)).tobytes() == original.crop((783, 1020, 1200, 1165)).tobytes()
        r, g, b = composed.getpixel((1050, 230))
        assert abs(r - 0) <= 10 and abs(g - 128) <= 10 and abs(b - 0) <= 10

        # Subsequent caption edit re-composes without re-uploading, stays preview, does not auto-broadcast
        edit = await client.post(base, json={'group': 101, 'year': 2026, 'rank': 19, 'version': 2, 'action': 'edit', 'alias': '新外号', 'comment': '新点评'}, headers=auth)
        assert edit.status_code == 200
        await cards.tick(svc, None)
        with env.db.connect() as c:
            assert c.execute("SELECT state,version FROM top20_cards WHERE year=2026 AND rank=19").fetchone()[:] == ('preview', 3)
            assert c.execute("SELECT count(*) FROM outbox WHERE dedupe_key LIKE '%:fan%'").fetchone()[0] == 0

        # Manual single-group send delivers ONLY to group 101 even when auto=False and state='preview'
        env.db.set_state('top20_cards', 'auto', False)
        send = await client.post(base, json={'group': 101, 'year': 2026, 'rank': 19, 'version': 3, 'action': 'send', 'kind': 'fan'}, headers=auth)
        assert send.status_code == 200
        with env.db.connect() as c:
            fan_rows = c.execute("SELECT target_id FROM outbox WHERE dedupe_key LIKE '%:fan%'").fetchall()
            assert [r[0] for r in fan_rows] == [101]
        await env.dispatcher.tick()
        if env.dispatcher.media_task:
            await env.dispatcher.media_task
        assert len(env.sent) == 1 and env.sent[0][1]['group_id'] == 101

        # Explicit broadcast queues both enabled subscribed groups
        bc = await client.post(base, json={'group': 101, 'year': 2026, 'rank': 19, 'version': 3, 'action': 'broadcast', 'kind': 'fan'}, headers=auth)
        assert bc.status_code == 200 and bc.json() == {'ok': True, 'queued': 2, 'groups': [101, 102]}
        for _ in range(2):
            await env.dispatcher.tick()
            if env.dispatcher.media_task:
                await env.dispatcher.media_task
        assert sorted(s[1]['group_id'] for s in env.sent) == [101, 101, 102]

        # Disabling group 102 posters restricts broadcast_groups and broadcast target list
        env.db.set_state('top20_cards', '102', False)
        assert (await client.get(base + '?group=101')).json()['broadcast_groups'] == [101]
        bc2 = await client.post(base, json={'group': 101, 'year': 2026, 'rank': 19, 'version': 3, 'action': 'broadcast', 'kind': 'fan'}, headers=auth)
        assert bc2.status_code == 200 and bc2.json() == {'ok': True, 'queued': 1, 'groups': [101]}


async def test_missing_key_race_guard_and_pending_auto_send_edit_sync(tmp_path):
    from services.admin_web.server import create_app, AdminConfig
    from services.admin_web.auth import password_hash
    from packages.core import top20_posters as cards
    from PIL import Image
    import io, time

    now = time.time()
    env = _make_env(
        tmp_path,
        clock_now=now,
        rss_items=[('Top 20 players of 2026: baz (17)', 'https://www.hltv.org/news/47002/top-20-players-of-2026-baz-17', now)],
    )
    env.settings.chatgpt_search_dir = tmp_path
    svc = env.router.cs.top20
    svc.subscribe(101)
    assert await svc.tick() == 'delivered'

    orig_buf = io.BytesIO()
    Image.new('RGB', (1200, 1350), 'gold').save(orig_buf, 'PNG')
    orig_raw = orig_buf.getvalue()
    bg_buf = io.BytesIO()
    Image.new('RGB', (1024, 1024), 'green').save(bg_buf, 'PNG')
    bg_raw = bg_buf.getvalue()
    info = {'year': 2026, 'rank': 17, 'player': 'baz', 'layout': 'left65', 'alias': '初版', 'comment': '初版点评'}

    # 1. Missing-key tick must NOT overwrite a card whose version advanced concurrently.
    env.db.set_state('top20_cards', 'auto', True)
    with env.db.transaction() as c:
        c.execute(
            "INSERT OR REPLACE INTO top20_cards(year,rank,original,info,state,version,due) VALUES(2026,17,?,?,'generate',1,0)",
            (orig_raw, json.dumps(info, ensure_ascii=False)),
        )
        c.execute("UPDATE outbox SET status='sent' WHERE dedupe_key='cs:top20:2026:17:group:101'")
        env.db.enqueue('cs:top20:2026:17:group:101:original', 'group', 101, 'cs:top20:2026:17:group:101:original', now + 3600, c, message_format='image')
        c.execute("UPDATE outbox SET status='sent' WHERE dedupe_key='cs:top20:2026:17:group:101:original'")
        c.execute("INSERT OR IGNORE INTO top20_targets SELECT 2026,17,101,created_at,? FROM cs_top20_subscriptions WHERE group_id=101", (now + 3600,))

    # Wrap _allowed_groups inside tick? Easier: simulate concurrent upload via db.enqueue hook or state bump inside dispatch.
    orig_dispatch = cards.dispatch

    def racing_dispatch(service, c, ts):
        orig_dispatch(service, c, ts)
        # Simulate a manual upload committing before tick's missing-key UPDATE runs
        c.execute("UPDATE top20_cards SET state='preview',version=2,error='' WHERE year=2026 AND rank=17 AND version=1")

    cards.dispatch = racing_dispatch
    try:
        await cards.tick(svc, None)
    finally:
        cards.dispatch = orig_dispatch

    with env.db.connect() as c:
        row = c.execute("SELECT state,version FROM top20_cards WHERE year=2026 AND rank=17").fetchone()
        assert (row['state'], row['version']) == ('preview', 2)
        assert c.execute("SELECT count(*) FROM outbox WHERE dedupe_key='top20notice:missing-image-key'").fetchone()[0] == 0

    # 2. Quick edit on a ready card with a pending non-manual :fan outbox row updates top20_sends.version.
    with env.db.transaction() as c:
        c.execute(
            "UPDATE top20_cards SET art=?,fan=?,state='ready',version=3,due=0 WHERE year=2026 AND rank=17",
            (bg_raw, b'old-fan'),
        )
        assert cards.queue(svc, c, 2026, 17, 101, 'fan', manual=False) is True

    origin = 'https://admin.example'
    app = create_app(tmp_path, AdminConfig(origin, password_hash('synthetic-admin-password')), settings=env.settings)
    base = '/api/workspace/top20-posters'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=origin) as client:
        login = await client.post('/api/login', json={'password': 'synthetic-admin-password'}, headers={'Origin': origin})
        auth = {'Origin': origin, 'X-CSRF-Token': login.json()['csrf_token']}
        edit = await client.post(base, json={'group': 101, 'year': 2026, 'rank': 17, 'version': 3, 'action': 'edit', 'alias': '改版', 'comment': '新版点评'}, headers=auth)
        assert edit.status_code == 200

    with env.db.connect() as c:
        send_row = c.execute("SELECT version FROM top20_sends WHERE year=2026 AND rank=17 AND kind='fan' AND manual=0").fetchone()
        assert send_row['version'] == 4

    await env.dispatcher.tick()
    if env.dispatcher.media_task:
        await env.dispatcher.media_task
    assert len(env.sent) == 1
    assert env.sent[0][1]['group_id'] == 101
    assert env.sent[0][1]['message'][1]['data']['text'].endswith('新版点评')
