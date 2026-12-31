"""One model decision, independent group projections. All providers are synthetic."""

from types import SimpleNamespace

import pytest

from apps.qqbot.plugins.tibo import handle
from packages.core.admin_workspace import validate_operation
from packages.core.profile_memory import ProfileError
from packages.core.tibo import delivery_allowed
from packages.core.tibo_sections import selected
from test_tibo_editor import deliveries, event, feed, monitor as monitor, post, response, service
from test_admin_workspace import directory, env as env, run


async def test_mixed_notice_filtered_for_each_group_and_once_per_post(monitor):
    e = monitor
    e.db.set_state("access", "groups", [101, 102, 103])
    e.now -= 120
    e.svc.subscribe([103])
    await e.svc.tick(force=True)
    e.now += 120
    e.svc.subscribe([101], section="reset")
    e.svc.subscribe([102], section="product")
    chat = post("Happy holidays!", -2)
    e.votes[chat.id] = "skip"
    item = post("Codex usage limits have been reset. Codex desktop is now available.")
    feed(e, chat, item)
    e.gpt.complete.return_value = response(
        item,
        event("Codex 使用额度已重置", "Codex usage limits have been reset.", section="reset"),
        event(
            "Codex 桌面版已上线",
            "Codex desktop is now available.",
            "feature_release",
            "live",
            section="product",
        ),
    )
    assert await e.svc.tick(force=True) == "queued"
    by_group = {r["target_id"]: r for r in deliveries(e)}
    assert set(by_group) == {101, 102, 103}
    for gid, row in by_group.items():
        assert ("使用额度" in row["body"]) == (gid != 102)
        assert ("桌面版" in row["body"]) == (gid != 101)
        assert row["body"].count(item.url) == 1
        assert delivery_allowed(e.settings, e.db, row)
    assert e.gpt.complete.await_count == 1
    e.svc.subscribe([103], section="reset")
    assert not delivery_allowed(e.settings, e.db, by_group[103])
    e.svc.subscribe([101], section="product")
    assert not delivery_allowed(e.settings, e.db, by_group[101])
    assert (await e.svc.backfill_today())["queued"] == 0
    assert len(deliveries(e)) == 3


async def test_backfill_obeys_group_sections_and_reuses_analysis(monitor):
    e = monitor
    e.svc.subscribe([101], section="product")
    e.svc.subscribe([102], section="reset")
    item = post("Codex usage limits have been reset.")
    feed(e, item)
    e.gpt.complete.return_value = response(item, event("Codex 使用额度已重置", item.text))
    assert (await e.svc.backfill_today())["queued"] == 1
    (row,) = deliveries(e)
    assert row["target_id"] == 102
    assert delivery_allowed(e.settings, e.db, row)
    assert (await e.svc.backfill_today())["queued"] == 0
    assert e.gpt.complete.await_count == 1


async def test_switch_while_model_running(monitor):
    e = monitor
    item = post("Codex usage limits have been reset.")
    feed(e, item)

    async def change(*args, **kw):
        e.svc.subscribe([101], section="product")
        return response(item, event("Codex 使用额度已重置", item.text, section="reset"))

    e.gpt.complete.side_effect = change
    await e.svc.tick(force=True)
    assert [r["target_id"] for r in deliveries(e)] == [102]


async def test_owner_selection_survives_restart_without_resetting_baseline(monitor):
    e = monitor
    ctx = SimpleNamespace(
        kind="private",
        user_id=900,
        settings=e.settings,
        request=SimpleNamespace(target_id=900),
        router=SimpleNamespace(tibo=e.svc),
    )
    old = e.svc.status()["groups"][0]
    assert old["section"] == "all"
    assert "重置相关" in await handle(ctx, "tibo", "订阅 101 重置")
    e.svc.subscribe([101])
    assert service(e).status()["groups"][0] == dict(old, section="reset")
    assert "GPT / Codex 动态" in await handle(ctx, "tibo", "订阅 101 动态")
    assert "全部公告" in await handle(ctx, "tibo", "订阅 101 全部")
    e.svc.subscribe([101], section="product")
    e.svc.unsubscribe_group(101)
    e.svc.subscribe([101])
    assert e.svc.status()["groups"][0]["section"] == "all"
    with pytest.raises(ValueError):
        e.svc.subscribe([101], section="other")


def test_legacy_and_editor_decisions():
    for kind in ("usage_reset", "banked_reset", "feature_release"):
        old = dict(notify=True, kind=kind)
        assert bool(selected(old, "reset")) == (kind != "feature_release")
        assert bool(selected(old, "product")) == (kind == "feature_release")
    for s in ("reset", "product", "all"):
        assert selected(dict(notify=False), s) is None
    decision = dict(
        version=2,
        notify=True,
        events=[dict(section=s, event_type="deadline_change") for s in ("reset", "product")],
    )
    assert selected(decision, "reset")["events"] == decision["events"][:1]
    assert selected(decision, "product")["events"] == decision["events"][1:]


async def test_tibo_console_validates_and_applies_to_one_group(env):
    st = directory(env)
    op = "ui.group.subscription"
    params = dict(group="101", service="tibo", enabled=True, section="reset")
    for bad in (dict(enabled=False), dict(service="steam"), dict(section=[]), dict(section="bad")):
        with pytest.raises(ProfileError):
            validate_operation(op, params | bad)
    assert (await run(env, op, params))["state"] == "done"
    assert st.subscriptions(101)["tibo_section"] == "reset"
    assert st.subscriptions(101)["tibo"] and not st.subscriptions(102)["tibo"]


async def test_backfill_does_not_expand_if_subscription_changed_during_fetch(monitor):
    e = monitor
    item = post("Codex usage limits have been reset.", -200)
    e.svc.subscribe([101], section="product")
    feed(e, item)
    timeline = e.feed.fetch.return_value

    async def fetch():
        e.svc.subscribe([101], section="all")
        return timeline

    e.feed.fetch.side_effect = fetch
    e.gpt.complete.return_value = response(item, event("Codex 已重置使用额度", item.text))
    await e.svc.backfill_today(groups=[101])
    assert not deliveries(e)


async def test_unrecognized_section_is_not_delivered(monitor):
    e = monitor
    item = post("Codex usage limits have been reset.")
    feed(e, item)
    e.gpt.complete.return_value = response(item, event("Codex 已重置使用额度", item.text, section="chat"))
    await e.svc.tick(force=True)
    assert not deliveries(e)
