"""The production two-stage path with a fake public feed and fake providers."""

import json
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.core import agent_metrics
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.tibo import TiboService
from packages.core.tibo_editor import screen
from packages.core.tibo_feed import TiboPost, Timeline
from packages.core.tibo_render import BEIJING


STAMP = datetime(2026, 12, 27, 9, 21, tzinfo=BEIJING).timestamp()


def post(text, offset=0, **kw):
    stamp = STAMP + offset
    return TiboPost(str((int(stamp * 1000) - 1288834974657) << 22), text, stamp, **kw)


def event(headline, evidence, kind="usage_reset", phase="completed", source="target", **fields):
    return dict(
        headline=headline,
        evidence=[dict(source=source, quote=evidence)],
        event_type=kind,
        phase=phase,
        **fields,
    )


def response(item, *events, **fields):
    return json.dumps(dict(id=item.id, notify=bool(events), events=list(events), **fields))


def data(messages):
    body = messages[-1]["content"]
    return json.loads(body if isinstance(body, str) else body[0]["text"])


def query(env, sql, *args):
    with closing(env.db.connect()) as c:
        return [dict(r) for r in c.execute(sql, args)]


def deliveries(env):
    return query(env, "SELECT * FROM outbox WHERE dedupe_key LIKE 'tibo:%' ORDER BY id")


def status(env, item):
    return query(env, "SELECT * FROM tibo_reviews WHERE post_id=?", item.id)[0]


def service(env):
    return TiboService(
        env.settings,
        env.db,
        source=env.feed,
        llm_getter=lambda: env.ds,
        gpt_getter=lambda: env.gpt,
        metrics_getter=lambda: env.metrics,
        clock=lambda: env.now,
    )


@pytest.fixture
async def monitor(tmp_path):
    async def triage(messages, **kwargs):
        return json.dumps(
            {
                "items": [
                    dict(
                        id=t["id"], verdict=env.votes.get(t["id"], "review"), reason="初筛测试", urgent=False
                    )
                    for t in data(messages)["targets"]
                ]
            }
        )

    settings = Settings(_env_file=None, data_dir=tmp_path, owner_qq=900, bot_qq=800, allowed_groups="101,102")
    db = Database(settings.database_path)
    env = SimpleNamespace(
        settings=settings,
        db=db,
        metrics=agent_metrics.Metrics(settings, db),
        now=STAMP - 120,
        votes={},
        feed=SimpleNamespace(
            fetch=AsyncMock(return_value=Timeline((post("baseline", -180),), "offline")),
            enrich=AsyncMock(return_value=[]),
        ),
        ds=SimpleNamespace(complete=AsyncMock(side_effect=triage), model="test-ds"),
        gpt=SimpleNamespace(complete=AsyncMock(), model="test-gpt"),
    )
    env.svc = service(env)
    env.svc.subscribe([101, 102])
    assert await env.svc.tick() == "ok"
    env.now = STAMP + 60
    return env


def feed(env, *items):
    env.feed.fetch.return_value = Timeline(items, "offline")


async def test_trivial_replies_skip_but_official_quote_overrides_skip_and_keeps_terms(monitor):
    env = monitor
    chat = post("Happy holidays!", -1)
    quote = "Skydive is free on Windows and Mac for Plus and Business Standard users up to an hour a week until January 2."
    item = post(
        "Windows!",
        quoted_text=quote,
        quoted_author="ChatGPT",
        quote_url=f"https://x.com/ChatGPT/status/{post('earlier', -2000).id}",
    )
    feed(env, chat, item)
    env.votes = {p.id: "skip" for p in [chat, item]}

    async def read(messages, **kwargs):
        assert data(messages)["sources"][1]["can_cite"]
        await agent_metrics.before_gpt()
        e = event(
            "Skydive 已在 Windows 和 Mac 限时免费开放",
            quote,
            "plan_change",
            "live",
            "quote",
            audience=["Plus", "Business Standard"],
            changes=["每周最多 1 小时"],
            timing=[dict(source="quote", quote="until January 2", label="免费截止")],
        )
        return response(item, e)

    env.gpt.complete.side_effect = read
    assert await env.svc.tick(force=True) == "queued"
    assert status(env, chat)["status"] == "skipped"
    assert env.ds.complete.await_count == env.gpt.complete.await_count == env.feed.enrich.await_count == 1
    assert query(env, "SELECT requests FROM agent_usage") == [{"requests": 1}]
    messages = deliveries(env)
    assert len(messages) == 2 and messages[0]["body"] == messages[1]["body"]
    assert all(
        t in messages[0]["body"]
        for t in ("Windows", "Mac", "Plus", "Business Standard", "每周最多 1 小时", "1月2日", item.url)
    )
    assert "test-gpt" in status(env, item)["model"]


@pytest.mark.parametrize("bad", ["123", "{}", "not-json", "[]"])
async def test_bad_screen_does_not_discard_candidates(bad):
    model = SimpleNamespace(complete=AsyncMock(return_value=bad))
    item = post("A change.")
    result = await screen(model, [item], [], [])
    assert result[item.id]["verdict"] == "uncertain"


async def test_repair_once_or_retry_without_blocking_following_posts(monitor):
    env = monitor
    first = post("New option is live.")
    second = post("Plus quota was reset.", 5)
    feed(env, first, second)

    async def read(messages, **kwargs):
        d = data(messages)
        if d["id"] == first.id:
            if "previous_validation_error" in d:
                raise TimeoutError
            return "not-json"
        return response(second, event("Plus 使用额度已重置", second.text))

    env.gpt.complete.side_effect = read
    assert await env.svc.tick(force=True) == "queued"
    assert env.gpt.complete.await_count == 3
    assert data(env.gpt.complete.await_args_list[1].args[0])["previous_validation_error"]
    assert status(env, first)["next_attempt"] == env.now + 120
    assert status(env, second)["status"] == "ready"
    assert [r["target_id"] for r in deliveries(env)] == [101, 102]
    env.svc = service(env)
    env.now += 119
    assert await env.svc.tick() == "waiting"
    env.now += 1
    env.gpt.complete.side_effect = None
    env.gpt.complete.return_value = response(
        first, event("新选项已上线", first.text, "feature_release", "live")
    )
    assert await env.svc.tick() == "queued"
    assert env.feed.fetch.await_count == 2  # baseline + original poll, no early feed fetch
    assert env.ds.complete.await_count == 1
    assert len(deliveries(env)) == 4
    assert await env.svc.tick(force=True) == "ok"
    assert env.gpt.complete.await_count == 4
    assert data(env.gpt.complete.await_args.args[0])["previous_validation_error"]


async def test_retries_never_extend_a_posts_24h_lifetime(monitor):
    env = monitor
    item = post("A new tool is now available.")
    feed(env, item)
    env.gpt.complete.side_effect = TimeoutError
    for index, delay in enumerate([120, 300, 900, 1800, 1800]):
        assert await service(env).tick(force=index == 0) == "model_error"
        row = status(env, item)
        assert row["next_attempt"] == env.now + delay
        assert row["attempts"] == index + 1
        env.now += delay
    env.now = item.published_at + 86401
    assert await service(env).tick() == "ok"
    assert status(env, item)["status"] == "expired"
    assert env.gpt.complete.await_count == 5
    assert env.ds.complete.await_count == 1
    assert not deliveries(env)


@pytest.mark.parametrize("failure", ["budget", "timeout", "not_configured"])
async def test_emergency_text_only_fallback_uses_same_checks_and_never_sends_again(monitor, failure):
    env = monitor
    item = post("Plus users' limits have been reset.", images=("https://pbs.twimg.com/media/test.jpg",))
    feed(env, item)

    async def ds(messages, **kwargs):
        if "targets" in data(messages):
            return json.dumps({"items": [dict(id=item.id, verdict="review", reason="重置", urgent=True)]})
        assert isinstance(messages[-1]["content"], str)
        assert all(s["kind"] != "image" for s in data(messages)["sources"])
        return response(item, event("Plus 使用额度已重置", item.text))

    env.ds.complete.side_effect = ds
    env.feed.enrich.return_value = [
        dict(
            kind="image",
            id="ref1",
            author="thsottiaux",
            text="",
            url=item.images[0],
            image_url="data:image/jpeg;base64,AA",
        )
    ]

    async def read(*args, **kw):
        await agent_metrics.before_gpt()
        raise TimeoutError

    env.gpt.complete.side_effect = read
    if failure == "budget":
        env.db.set_state("agent_limits", env.metrics.key, dict(limit=1))
        env.metrics.reserve()
    if failure == "not_configured":
        env.gpt.configured = False
    assert await env.svc.tick(force=True) == "queued"
    assert "DeepSeek 兜底" in status(env, item)["model"]
    reason = status(env, item)["reason"]
    assert {"budget": "上限", "timeout": "超时", "not_configured": "未连接"}[failure] in reason
    env.gpt.configured = True
    await service(env).tick(force=True)
    assert env.ds.complete.await_count == 2 and len(deliveries(env)) == 2
    assert env.gpt.complete.await_count == int(failure != "not_configured")


async def test_deepseek_may_not_announce_unverified_feature_when_gpt_unavailable(monitor):
    env = monitor
    item = post("New feature available now until January 2.")
    feed(env, item)
    env.gpt.configured = False
    env.ds.complete.side_effect = [
        json.dumps({"items": [dict(id=item.id, verdict="review", urgent=True, reason="限时开放")]}),
        response(
            item,
            event(
                "新功能限时开放",
                item.text,
                "feature_release",
                "live",
                timing=[dict(source="target", quote="until January 2")],
            ),
        ),
    ]
    assert await env.svc.tick(force=True) == "model_error"
    assert status(env, item)["status"] == "waiting"
    assert not deliveries(env)


async def test_foreground_and_background_concurrency_preempt_expensive_review(monitor):
    env = monitor
    item = post("Usage limits reset.")
    feed(env, item)
    with env.metrics.track("direct"):
        assert await env.svc.tick(force=True) == "model_error"
    async with env.metrics.bg_slots, env.metrics.bg_slots:
        assert await env.svc.tick(force=True) == "model_error"
    env.feed.enrich.assert_not_awaited()
    env.gpt.complete.assert_not_awaited()
    assert env.ds.complete.await_count == 1
    assert not deliveries(env)


async def test_preview_bills_actual_attempt_without_quota_message_or_mutating_decisions(monitor):
    env = monitor
    item = post("Quota reset.")
    feed(env, item)
    env.gpt.complete.return_value = response(item, reason="未找到足够信息")
    assert await env.svc.tick(force=True) == "ok"

    def snapshot():
        return {
            t: query(env, f"SELECT * FROM {t}")
            for t in [
                "outbox",
                "tibo_subscriptions",
                "tibo_reviews",
                "tibo_posts",
                "tibo_deliveries",
                "tibo_backfills",
            ]
        }

    original = snapshot()
    env.db.set_state("agent_limits", env.metrics.key, dict(warn=1))

    async def read(*args, **kw):
        await agent_metrics.before_gpt()
        return response(item, event("使用额度已重置", item.text))

    env.gpt.complete.side_effect = read
    result = await env.svc.preview(item.id)
    assert result["state"] == "ok" and "已重置" in result["body"]
    assert snapshot() == original
    assert query(env, "SELECT requests FROM agent_usage") == [{"requests": 1}]
    assert not agent_metrics.PREVIEW.get() and agent_metrics.TRACE.get() is None


async def test_media_only_reaches_vision_and_transcription_is_bound_to_provided_asset(monitor):
    env = monitor
    item = post("Available now.", images=("https://pbs.twimg.com/media/asset.jpg",))
    feed(env, item)
    env.feed.enrich.return_value = [
        dict(
            kind="image",
            id="ref1",
            author="thsottiaux",
            text="",
            url=item.images[0],
            image_url="data:image/jpeg;base64,TEST-ONLY",
        )
    ]
    quote = "3x usage on Plus."

    async def read(messages, **kw):
        assert "TEST-ONLY" in str(messages) and "TEST-ONLY" not in str(data(messages))
        return response(
            item,
            event("Plus 使用额度提高至 3 倍", quote, "quota_change", "live", "ref1"),
            image_text=[dict(source="ref1", text=quote)],
        )

    env.gpt.complete.side_effect = read
    assert await env.svc.tick(force=True) == "queued"
    assert "TEST-ONLY" not in str(env.ds.complete.await_args)
    saved = query(env, "SELECT decision FROM tibo_posts WHERE post_id=?", item.id)[0]["decision"]
    assert "TEST-ONLY" not in saved and quote in saved
    assert all("3 倍" in r["body"] for r in deliveries(env))


async def test_untrusted_comment_cannot_be_an_entitlement_or_unlock_emergency_delivery(monitor):
    env = monitor
    item = post(
        "Thank you.",
        quoted_text="3x quota for Plus?",
        quoted_author="reader",
        quote_url=f"https://x.com/reader/status/{post('earlier', -2000).id}",
    )
    feed(env, item)
    env.gpt.complete.return_value = response(
        item, event("Plus 额度提高至 3 倍", item.quoted_text, "quota_change", "live", "quote")
    )
    assert await env.svc.tick(force=True) == "model_error"
    assert env.gpt.complete.await_count == 2 and not deliveries(env)
    assert not data(env.gpt.complete.await_args.args[0])["sources"][1]["can_cite"]
    assert status(env, item)["status"] == "invalid"
    assert not status(env, item)["next_attempt"]
    env.now += 900
    assert await service(env).tick(force=True) == "ok"
    assert env.gpt.complete.await_count == 2 and not deliveries(env)


async def test_truncated_waits_then_full_text_restarts_immediately(monitor):
    env = monitor
    item = post("A reset landed.")
    feed(env, replace(item, text="A reset…", truncated=True))
    assert await env.svc.tick(force=True) == "model_error"
    env.ds.complete.assert_not_awaited()
    env.gpt.complete.assert_not_awaited()
    feed(env, item)
    env.gpt.complete.return_value = response(item, event("额度重置已完成", item.text))
    assert await env.svc.tick(force=True) == "queued"
    assert len(deliveries(env)) == 2


async def test_late_link_can_fill_a_skipped_post_without_replaying_ready_posts(monitor):
    env = monitor
    item = post("Something to try.")
    env.votes = {item.id: "skip"}
    feed(env, item)
    assert await env.svc.tick(force=True) == "ok"
    assert status(env, item)["status"] == "skipped"
    env.gpt.complete.assert_not_awaited()
    url = "https://openai.com/index/announcement/"
    feed(env, replace(item, links=(url,)))
    article = "ChatGPT now supports this tool on Mac."
    env.feed.enrich.return_value = [
        dict(kind="article", id="ref1", author="OpenAI", text=article, url=url, direct=True)
    ]
    env.gpt.complete.return_value = response(
        item, event("ChatGPT 的 Mac 版现已支持此工具", article, "feature_release", "live", "ref1")
    )
    assert await env.svc.tick(force=True) == "queued"
    assert status(env, item)["status"] == "ready"
    feed(env, replace(item, links=(url, url + "updates/")))
    assert await service(env).tick(force=True) == "ok"
    assert env.gpt.complete.await_count == 1 and len(deliveries(env)) == 2
