"""Exercise the public-post triage and editor using only synthetic providers."""

import json

import pytest

from packages.core.tibo_facts import InvalidFacts, primary, validate
from test_tibo_editor import (
    data,
    deliveries,
    event,
    feed,
    monitor as monitor,
    post,
    response,
    service,
    status,
)


async def test_text_only_chatter_does_not_override_the_screen_or_spend_gpt(monitor):
    items = [
        post("I am impressed by this painting.", -4),
        post("I am impressed too.", -3, reply_url=f"https://x.com/reader/status/{post('old', -60).id}"),
        post("My cat ate 50% of my lunch.", -2),
        post("We increased our training compute by 3x.", -1),
        post("Can we reset the scoreboard?"),
    ]
    monitor.votes = {item.id: "skip" for item in items}
    feed(monitor, *items)
    assert await monitor.svc.tick(force=True) == "ok"
    monitor.ds.complete.assert_awaited_once()
    targets = data(monitor.ds.complete.await_args.args[0])["targets"]
    assert [t["sources"][0]["text"] for t in targets] == [item.text for item in items]
    assert all(status(monitor, item)["status"] == "skipped" for item in items)
    monitor.gpt.complete.assert_not_awaited()
    monitor.feed.enrich.assert_not_awaited()
    assert not deliveries(monitor)


async def test_verified_reply_and_unseen_media_keep_second_look_without_claiming_urgency(monitor):
    items = [
        post("Thanks!", -1, reply_url=f"https://x.com/OpenAI/status/{post('old', -60).id}"),
        post("Interesting.", images=("https://pbs.twimg.com/media/example.jpg",)),
    ]
    monitor.votes = {item.id: "skip" for item in items}
    feed(monitor, *items)
    monitor.gpt.complete.side_effect = [response(item) for item in items]
    assert await monitor.svc.tick(force=True) == "ok"
    assert monitor.gpt.complete.await_count == monitor.feed.enrich.await_count == len(items)
    assert not deliveries(monitor)


@pytest.mark.parametrize(
    "text,headline,kind",
    [
        ("ChatGPT is back up after infrastructure issues.", "ChatGPT 已恢复可用", "service_update"),
        ("Codex works again after a compute failure.", "Codex 已恢复可用", "service_update"),
        ("Team, thanks! Codex now supports folders.", "Codex 现已支持文件夹", "feature_release"),
        ("Plus, Codex now supports folders.", "Codex 现已支持文件夹", "feature_release"),
    ],
)
async def test_verified_changes_survive_wording_and_are_queued_once(monitor, text, headline, kind):
    item = post(text)
    monitor.svc.subscribe([101], section="product")
    monitor.svc.subscribe([102], section="reset")
    feed(monitor, item)
    monitor.gpt.complete.return_value = response(item, event(headline, text, kind, "live"))
    assert await monitor.svc.tick(force=True) == "queued"
    assert await service(monitor).tick(force=True) == "ok"
    monitor.gpt.complete.assert_awaited_once()
    payload = data(monitor.gpt.complete.await_args.args[0])
    assert payload["sources"][0]["text"] == text and "previous_validation_error" not in payload
    assert status(monitor, item)["status"] == "ready"
    (row,) = deliveries(monitor)
    assert row["target_id"] == 101 and headline in row["body"]


async def test_confirmed_urgent_quota_still_reaches_checked_fallback(monitor):
    item = post("Team users receive 50% more Codex usage.")
    feed(monitor, item)
    monitor.gpt.configured = False
    monitor.ds.complete.side_effect = [
        json.dumps({"items": [dict(id=item.id, verdict="review", urgent=True, reason="额度变化")]}),
        response(item, event("Team 用户的 Codex 额度提高 50%", item.text, "quota_change", "live")),
    ]
    assert await monitor.svc.tick(force=True) == "queued"
    assert monitor.ds.complete.await_count == 2
    monitor.gpt.complete.assert_not_awaited()
    assert len(deliveries(monitor)) == 2
    assert all("Team" in row["body"] and "50%" in row["body"] for row in deliveries(monitor))


@pytest.mark.parametrize(
    "headline,quote",
    [
        ("Pro 用户的 Codex 额度提高 50%", None),
        ("Team 用户的 Codex 额度提高 60%", None),
        ("Team 用户的 Codex 额度提高", None),
        ("Team 用户的 Codex 额度提高 50%", "Team users now receive 50% more Codex usage."),
    ],
)
def test_editor_still_must_ground_plan_numbers_and_quotes(headline, quote):
    item = post("Team users receive 50% more Codex usage.")
    raw = response(item, event(headline, quote or item.text, "quota_change", "live"))
    with pytest.raises(InvalidFacts):
        validate(item, json.loads(raw), primary(item), [], "offline")
