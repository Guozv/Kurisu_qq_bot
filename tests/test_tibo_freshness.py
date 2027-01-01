"""Feed regressions using only synthetic public pages, mock transports and temporary databases."""

import asyncio
import json
import socket
from contextlib import closing
from datetime import datetime, timezone


import httpx
import pytest

from packages.core.tibo import TiboService
from packages.core.tibo_feed import TiboSourceUnavailable, Timeline
from test_tibo import NOW, decision, initialize, make, post, queue
from test_tibo_feed import rss
from test_tibo_editor import monitor as editor_monitor  # noqa: F401 (pytest fixture)


def stamp(item):
    return datetime.fromtimestamp(item.published_at, timezone.utc).isoformat()


def mirror(item, *, body=None, byline="@thsottiaux", parent=None):
    earlier = (
        f'<p class="xp-replying">Replying to <a href="https://x.com/i/status/{parent.id}">@thsottiaux</a></p>'
        if parent
        else ""
    )
    return (
        f'<article class="log-item xp-row" data-id="{item.id}">'
        f'<span class="xp-who"><strong>Tibo</strong> {byline}</span>'
        f'<time datetime="{stamp(item)}"></time>{earlier}'
        f'<span class="pill">Not part of the post</span>'
        f'<p class="xp-text">{body if body is not None else item.text}</p>'
        '<p class="xp-counts">999 comments</p>'
        f'<a href="{item.url}" class="log-item-link">View on X</a></article>'
    )


def api_item(item):
    return {
        "id": item.id,
        "url": item.url,
        "text": item.text,
        "published_at": stamp(item),
        "source": "https://x.com/thsottiaux",
        "source_channel": "x",
        "translations": {"zh": "Untrusted translation"},
        "kind": "reported_completed",
    }


def api(items, **fields):
    return dict(
        {"api_version": "v1", "available": True, "handle": "thsottiaux", "stale": False, "items": items},
        **fields,
    )


def archive(item):
    return (
        f'<article class="tibo-post"><time datetime="{stamp(item)}"></time>'
        f'<p>{item.text}</p><a class="tibo-source" href="{item.url}">Post</a></article>'
    )


@pytest.fixture
async def watch(tmp_path, monkeypatch):
    async def dns(host, port, **options):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.215.14", port))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
    settings, db, clock, _, llm, _ = make(tmp_path)
    svc = TiboService(settings, db, llm_getter=llm, clock=lambda: clock[0])
    seen = []
    feeds = {}

    def handler(req):
        name = req.headers["host"]
        assert req.url.host == "93.184.215.14" and req.url.scheme == "https"
        assert not {"authorization", "cookie", "proxy-authorization"} & set(req.headers)
        seen.append(name)
        obj = feeds.get(name, 403)
        if type(obj) is int:
            return httpx.Response(obj)
        if type(obj) is dict:
            return httpx.Response(200, json=obj)
        if type(obj) is bytes:
            return httpx.Response(200, content=obj, headers={"content-type": "application/rss+xml"})
        return httpx.Response(200, text=obj, headers={"content-type": "text/html; charset=utf-8"})

    svc.source.transport = httpx.MockTransport(handler)
    return svc, db, clock, llm, seen, feeds


async def test_http_200_behind_archive_cannot_rewind_a_healthy_cursor(watch):
    svc, db, clock, llm, _, feeds = watch
    item = post(NOW - 200)
    feeds["nitter.cf"] = rss(stamp=item.published_at, post_id=item.id)
    await initialize(svc)
    before = svc.status()
    feeds["nitter.cf"] = 403
    feeds["codexreset.live"] = archive(post(NOW - 13 * 86400))
    clock[0] += 310
    assert await svc.tick() == "source_stale"
    after = svc.status()
    assert after["last_success_at"] == before["last_success_at"]
    assert after["latest_post_at"] == item.published_at
    assert after["source_latest_at"] == NOW - 13 * 86400
    assert "滞后" in svc.status_text()
    assert not queue(db)
    llm.complete.assert_not_awaited()


async def test_primary_blocked_new_mirror_one_delivery_only_after_restart(watch):
    svc, db, clock, llm, seen, feeds = watch
    base = post(NOW - 100)
    item = post(NOW + 120)
    feeds["tiboreset.com"] = mirror(base)
    feeds["codexreset.live"] = archive(post(NOW - 13 * 86400))
    await initialize(svc)
    assert svc.status()["latest_post_at"] == base.published_at
    assert not queue(db)
    clock[0] += 330
    feeds["tiboreset.com"] = mirror(item) + mirror(base)
    feeds["www.codexreset-news.com"] = api([api_item(item)])
    llm.complete.return_value = json.dumps({"items": [decision(item)]}, ensure_ascii=False)
    assert await svc.tick() == "queued"
    again = TiboService(svc.settings, db, source=svc.source, llm_getter=llm, clock=lambda: clock[0])
    await again.tick(force=True)
    assert len(queue(db)) == 1 and item.id in queue(db)[0]["dedupe_key"]
    assert llm.complete.await_count == 1
    assert "tiboreset.com" in seen
    assert {s["name"]: s["status"] for s in svc.status()["sources"]}["nitter.cf"] == "blocked"


async def test_only_archive_old_or_explicitly_stale_cannot_initialize(watch):
    svc, db, _, llm, _, feeds = watch
    svc.subscribe([101])
    feeds["codexreset.live"] = archive(post(NOW - 13 * 86400))
    assert await svc.tick() == "source_stale"
    feeds["www.codexreset-news.com"] = api([api_item(post(NOW - 60))], stale=True)
    assert await svc.tick(force=True) == "source_stale"
    assert svc.status()["groups"][0]["baseline_id"] is None
    feeds["tiboreset.com"] = mirror(post(NOW - 60))
    assert await svc.tick(force=True) == "ok"
    assert not queue(db)
    llm.complete.assert_not_awaited()


async def test_archived_post_is_not_a_manual_or_automatic_backfill(tmp_path):
    _, db, clock, source, llm, svc = make(tmp_path)
    await initialize(svc)
    item = post(NOW + 10)
    with db.transaction() as c:
        c.execute(
            "insert into tibo_posts(post_id,published_at,text,observed_at) values(?,?,?,?)",
            (item.id, item.published_at, item.text, NOW),
        )
        c.execute(
            "insert into tibo_reviews(post_id,status,reason) values(?,?,?)",
            (item.id, "archived", "read only"),
        )
    clock[0] += 330
    source.fetch.return_value = Timeline((item,), "tiboreset.com")
    llm.complete.return_value = json.dumps({"items": [decision(item)]}, ensure_ascii=False)
    assert await svc.tick() == "ok"
    result = await svc.backfill_today()
    assert result["state"] == "ok" and result["queued"] == 0
    assert not queue(db)
    llm.complete.assert_not_awaited()
    with closing(db.connect()) as c:
        assert (
            c.execute("select status from tibo_reviews where post_id=?", (item.id,)).fetchone()[0]
            == "archived"
        )


async def test_monitor_merges_even_complete_older_primary_and_independent_reply(watch):
    svc, db, _, llm, seen, feeds = watch
    base = post(NOW - 200)
    reply = post(NOW - 100, "Update from the account.")
    more = post(NOW - 30, "Full coverage.")
    feeds["nitter.cf"] = rss(stamp=base.published_at, post_id=base.id)
    feeds["tiboreset.com"] = mirror(base) + mirror(reply, parent=base)
    feeds["www.codexreset-news.com"] = api([api_item(more), api_item(reply)])
    await initialize(svc)
    assert svc.status()["source"] == "www.codexreset-news.com"
    assert svc.status()["latest_post_at"] == more.published_at
    assert svc.status()["groups"][0]["baseline_id"] == more.id
    assert "api.fxtwitter.com" not in seen
    assert llm.complete.await_count == 0 and not queue(db)
    with closing(db.connect()) as c:
        assert c.execute("select count(*) from tibo_posts").fetchone()[0] == 3
        meta = c.execute("select metadata from tibo_reviews where post_id=?", (reply.id,)).fetchone()[0]
        assert json.loads(meta)["reply_url"] == base.url
    # No new posts is a successful check when the independently current feed agrees.
    assert await svc.tick(force=True) == "ok"
    assert "api.fxtwitter.com" not in seen
    assert len(svc.status()["sources"]) == 4


async def test_bad_sources_are_isolated_no_live_first_run_from_a_stale_copy(watch):
    svc, db, _, llm, seen, feeds = watch
    base = post(NOW - 400)
    feeds["tiboreset.com"] = mirror(post(NOW + 1800)) + mirror(base, byline="@other")
    feeds["www.codexreset-news.com"] = api([api_item(base)], handle="other")
    svc.subscribe([101])
    assert await svc.tick() == "source_error"
    assert not svc.status().get("last_success_at")
    assert not svc.status()["groups"][0]["baseline_id"]
    assert {"blocked", "empty", "invalid"} <= set(row["status"] for row in svc.status()["sources"])
    feeds["www.codexreset-news.com"] = api([api_item(base)])
    assert await svc.tick(force=True) == "ok"
    assert svc.status()["groups"][0]["baseline_id"] == base.id
    assert not queue(db) and not llm.complete.await_count


def test_public_mirror_keeps_only_verified_text_and_links():
    from packages.core.tibo_mirrors import parse_tibo_reset

    p = post(NOW - 10)
    raw = mirror(
        p,
        body='Actual<br>update. <a href="https://openai.com/">site</a><span hidden>bot</span><blockquote>reply</blockquote>',
    )
    (item,) = parse_tibo_reset(raw.encode())
    assert item.id == p.id and item.text == "Actual\nupdate. site"
    assert not item.images and not item.quoted_author
    for other in (
        mirror(p, byline="@other"),
        raw.replace(p.url, "https://example.com/thsottiaux/status/" + p.id),
        raw.replace(p.url, post(NOW - 20).url),
        raw.replace(stamp(p), stamp(post(NOW - 999))),
        raw.replace("data-id=", "data-not-id="),
        raw.replace("xp-text", "xp-count"),
    ):
        assert not parse_tibo_reset(other.encode())
    bad = mirror(p, parent=post(NOW - 40))
    assert not parse_tibo_reset(bad.encode())[0].reply_url


def test_public_history_filters_unattributed_rows_and_forecasts():
    from packages.core.tibo_mirrors import parse_news_history

    p = post(NOW - 30, "Actual announcement.")
    row = api_item(p)
    for override in (
        dict(id="1"),
        dict(id=post(NOW - 1).id),
        dict(url="https://x.com/untrusted/status/" + p.id),
        dict(source_channel="other"),
        dict(source="https://x.com/other"),
        dict(text=None),
        dict(published_at="2025-05-02"),
    ):
        assert not parse_news_history(json.dumps(api([{**row, **override}])).encode())[0]
    items, cached = parse_news_history(json.dumps(api([row, dict(row, stale=True), None])).encode())
    assert [i.text for i in items] == [p.text] and not cached
    assert parse_news_history(json.dumps(api([row], stale=True)).encode())[1]
    for packet in (api([row], available=False), api([row], handle="other"), api([row], stale="false")):
        with pytest.raises(TiboSourceUnavailable):
            parse_news_history(json.dumps(packet).encode())


def status_json(item, author="thsottiaux"):
    return {
        "id": item.id,
        "text": item.text,
        "url": f"https://x.com/{author}/status/{item.id}",
        "author": {"screen_name": author},
        "created_timestamp": int(item.published_at),
    }


def test_details_recheck_source_author_identity_and_only_trusted_earlier_quotes():
    from packages.core.tibo_mirrors import parse_status

    p = post(NOW)
    q = post(NOW - 10, "Feature update.")
    target = status_json(p)
    quoted = status_json(q, "OpenAI")

    def read(t=target, quote=quoted):
        return parse_status(json.dumps(dict(code=200, tweet=dict(t, quote=quote))).encode(), p.url)

    assert read().quoted_text == q.text and read().quoted_author == "OpenAI"
    for override in (
        dict(author={"screen_name": "other"}),
        dict(url=post(NOW - 20).url),
        dict(created_timestamp=NOW - 601),
        dict(reposted_by={"id": 5}),
        dict(id="x"),
    ):
        assert read(t={**target, **override}) is None
    for quote in (
        status_json(q, "outsider"),
        dict(quoted, author={"screen_name": "ChatGPT"}),
        status_json(post(NOW + 10), "OpenAI"),
        dict(quoted, url="https://example.org/"),
    ):
        assert not read(quote=quote).quoted_text
    t = dict(
        target,
        media={
            "photos": [{"url": "http://localhost/image.jpg"}, {"url": "https://pbs.twimg.com/media/x.jpg"}]
        },
    )
    assert read(t).images == ("https://pbs.twimg.com/media/x.jpg",)


async def test_new_text_only_item_verified_once_but_archive_is_never_sent(watch):
    svc, db, clock, llm, seen, feeds = watch
    base = post(NOW - 250)
    feeds["tiboreset.com"] = mirror(base)
    await initialize(svc)
    item = post(NOW + 10)
    clock[0] += 310
    feeds["tiboreset.com"] = mirror(item)
    feeds["api.fxtwitter.com"] = {"code": 200, "tweet": dict(status_json(item), quote=status_json(base))}
    llm.complete.return_value = json.dumps({"items": [decision(item)]}, ensure_ascii=False)
    assert await svc.tick() == "queued"
    assert await svc.tick(force=True) == "ok"
    assert seen.count("api.fxtwitter.com") == 1 and len(queue(db)) == 1
    with closing(db.connect()) as c:
        row = c.execute(
            "select quoted_text,metadata from tibo_posts join tibo_reviews using(post_id) where post_id=?",
            (item.id,),
        ).fetchone()
        assert row[0] == base.text and json.loads(row[1])["quote_url"] == base.url


@pytest.mark.parametrize("variant", ["timeout", "over_batch", "mention", "missing_from_next_page"])
async def test_official_quote_can_arrive_after_first_skip(editor_monitor, variant):
    """An unresolved mirror-only record survives a restart and slow detail provider."""
    from urllib.parse import urlsplit
    import test_tibo_editor as editor
    from packages.core.tibo_feed import TiboFeed

    env = editor_monitor
    item = editor.post("Windows!")
    items = [item]
    if variant == "over_batch":
        items.extend(editor.post("Hello " + str(i), i) for i in range(1, 9))
    quote = editor.post("Codex now supports Windows.", -1000)
    env.votes = {i.id: "skip" for i in items}
    seen = []

    async def request(url, *args):
        if urlsplit(url).hostname == "tiboreset.com":
            return "".join(map(mirror, items)).encode()
        if urlsplit(url).hostname == "api.fxtwitter.com":
            seen.append(url.split("/")[-1])
            if not url.endswith(item.id):
                matched = next(p for p in items if p.id == seen[-1])
                return json.dumps(dict(code=200, tweet=status_json(matched))).encode()
            if variant in ("timeout", "missing_from_next_page") and seen.count(item.id) == 1:
                raise TimeoutError
            raw = dict(status_json(item), quote=status_json(quote, "OpenAI"))
            if variant == "mention":
                raw["text"] = "@reader " + item.text
            return json.dumps(dict(code=200, tweet=raw)).encode()
        raise TiboSourceUnavailable("offline")

    def start():
        env.feed = TiboFeed(env.settings, known_posts=env.svc._known_posts, clock=lambda: env.now)
        env.feed._request = request
        env.svc = editor.service(env)

    start()
    env.gpt.complete.return_value = editor.response(
        item, editor.event("Codex 新增 Windows 支持", quote.text, "feature_release", "live", "quote")
    )
    await env.svc.tick(force=True)
    if variant == "missing_from_next_page":
        items[:] = [editor.post("Follow up", 1)]
        env.votes[items[0].id] = "skip"
    start()
    if variant in ("timeout", "missing_from_next_page"):
        assert editor.status(env, item)["status"] == "skipped"
        assert not editor.deliveries(env)
        await env.svc.tick(force=True)
        assert seen.count(item.id) == 1
    for _ in range(3):
        env.now += 330
        await env.svc.tick(force=True)
    assert editor.status(env, item)["status"] == "ready"
    assert env.gpt.complete.await_count == 1
    assert len(editor.deliveries(env)) == 2
    assert seen.count(item.id) == (2 if variant in ("timeout", "missing_from_next_page") else 1)
    assert {p["author"] for p in editor.data(env.gpt.complete.await_args.args[0])["sources"]} >= {"OpenAI"}


async def test_malformed_detail_retry_is_bounded_without_reclassifying_the_same_text(watch):
    svc, db, clock, llm, seen, feeds = watch
    base = post(NOW - 50)
    feeds["tiboreset.com"] = mirror(base)
    await initialize(svc)
    p = post(NOW + 20)
    feeds["tiboreset.com"] = mirror(p)
    feeds["api.fxtwitter.com"] = {"code": 200, "tweet": dict(status_json(p), created_timestamp=10**400)}
    llm.complete.return_value = json.dumps(
        {"items": [{"id": p.id, "notify": False, "reason": "普通互动"}]}, ensure_ascii=False
    )
    for interval in (330, 330, 930, 1900, 1900, 1900, 1900, 1900):
        clock[0] += interval
        await svc.tick(force=True)
    assert 1 < seen.count("api.fxtwitter.com") <= 4
    assert not queue(db) and llm.complete.await_count == 1


async def test_lagging_rss_can_complete_matching_text_with_no_cursor_regression(watch):
    svc, db, clock, llm, seen, feeds = watch
    base = post(NOW - 50)
    item = post(NOW + 20)
    newest = post(NOW + 80)
    feeds["tiboreset.com"] = mirror(base)
    await initialize(svc)
    clock[0] += 310
    feeds["tiboreset.com"] = mirror(newest)
    llm.complete.return_value = json.dumps({"items": [decision(newest, notify=False)]})
    assert await svc.tick() == "ok"

    # The primary feed lacks the intervening post until the next poll.
    feeds["tiboreset.com"] = mirror(newest) + mirror(item)
    feeds["nitter.cf"] = rss(stamp=item.published_at, post_id=item.id, body=item.text)
    llm.complete.return_value = json.dumps({"items": [decision(item)]})
    clock[0] += 310
    assert await svc.tick() == "queued"
    assert {s["name"]: s["status"] for s in svc.status()["sources"]}["nitter.cf"] == "stale"
    assert svc.status()["latest_post_at"] == newest.published_at
    with closing(db.connect()) as conn:
        assert (
            "Other user"
            in conn.execute("SELECT quoted_text FROM tibo_posts WHERE post_id=?", (item.id,)).fetchone()[0]
        )
    assert len(queue(db)) == 1
    await svc.tick(force=True)
    assert llm.complete.await_count == 2
    assert len(queue(db)) == 1


async def test_detail_retry_stops_after_archival_or_subscription_withdrawal(watch):
    svc, db, clock, llm, seen, feeds = watch
    feeds["tiboreset.com"] = mirror(post(NOW - 10))
    await initialize(svc)
    item = post(NOW + 1)
    clock[0] += 310
    feeds["tiboreset.com"] = mirror(item)
    llm.complete.return_value = json.dumps({"items": [decision(item, notify=False)]})
    assert await svc.tick() == "ok"
    assert seen.count("api.fxtwitter.com") == 1
    assert item.id in db.get_state("tibo", "detail_retry", {})
    with db.transaction() as conn:
        conn.execute("UPDATE tibo_reviews SET status='archived' WHERE post_id=?", (item.id,))
    clock[0] += 330
    assert await svc.tick() == "ok"
    assert item.id not in db.get_state("tibo", "detail_retry", {})
    assert seen.count("api.fxtwitter.com") == 1 and llm.complete.await_count == 1
    assert not queue(db)
    svc.unsubscribe_group(101)
    seen.clear()
    assert await svc.tick(force=True) == "idle"
    assert not seen
