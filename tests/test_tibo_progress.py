"""Cross-post identity, binding of evidence and the final user-facing text."""

from datetime import datetime

import pytest

from packages.core.tibo_facts import InvalidFacts, fallback_allowed, primary, prior_events, validate
from packages.core.tibo_feed import TiboPost
from packages.core.tibo_render import BEIJING, format_notice


STAMP = datetime(2026, 12, 27, 9, 21, tzinfo=BEIJING).timestamp()


def post(text, offset=0, **fields):
    stamp = STAMP + offset
    return TiboPost(str((int(stamp * 1000) - 1288834974657) << 22), text, stamp, **fields)


def event(quote, headline, phase="completed", kind="usage_reset", source="target", **fields):
    return dict(
        headline=headline, phase=phase, event_type=kind, evidence=[dict(source=source, quote=quote)], **fields
    )


def decide(item, *events, previous=(), **kw):
    result = validate(
        item,
        dict(id=item.id, notify=True, events=list(events), **kw),
        primary(item),
        prior_events(previous),
        "test",
    )
    return dict(result, id=item.id, published_at=item.published_at)


def test_completed_reset_and_the_next_days_deadline_do_not_share_a_date_or_a_plan():
    first = "Plus reset was delayed but is done now."
    second = "Tomorrow a new reset arrives. Lands by 4pm PST."
    item = post(first + " " + second)
    result = decide(
        item,
        event(first, "Plus 额度重置已完成"),
        event(
            second,
            "另一次重置已安排",
            "scheduled",
            timing=[dict(source="target", label="预计完成", quote="by 4pm PST", future=True)],
        ),
    )
    body = format_notice(item, result)
    assert len(result["events"]) == 2 and body.count("Plus") == 1
    assert "2026-12-28 08:00" in body and "推算" not in body and "2026-12-27 08:00" not in body
    assert body.index("已完成") < body.index("预告") < body.index("08:00")


def test_followups_mention_the_previous_change_but_do_not_repeat_unchanged_phases():
    a = post("A reset is scheduled.")
    first = decide(a, event(a.text, "即将重置使用额度", "scheduled"))
    b = post("Reset has started.", 100)
    second = decide(b, event(b.text, "额度重置开始生效", "started", continues=a.id + ":0"), previous=[first])
    c = post("Reset in progress.", 200)
    dup = decide(c, event(c.text, "已开始重置", "started", continues=a.id + ":0"), previous=[first, second])
    assert not dup["notify"]
    d = post("Reset is complete.", 300)
    third = decide(d, event(d.text, "重置已完成", continues=a.id + ":0"), previous=[first, second])
    assert "此前：额度重置开始生效" in format_notice(d, third)
    assert third["events"][0]["event_key"] == a.id + ":0"
    e = post("Reset is complete.", 350)
    assert not decide(e, event(e.text, "使用额度已重置"), previous=[first, second, third])["notify"]
    later = post("Reset is complete.", 90000)
    assert decide(later, event(later.text, "新一轮额度重置完成"), previous=[first, second, third])["notify"]


def test_repeated_quote_keeps_new_platform_without_reannouncing_old_news():
    original = post("Available on Windows.", -300)
    kwargs = dict(
        quoted_author="OpenAI",
        quote_url="https://x.com/OpenAI/status/" + original.id,
        quoted_text=original.text,
    )
    item = post("It's out!", **kwargs)
    first = decide(item, event(original.text, "Windows 版上线", "live", "feature_release", "quote"))
    again = post("In case you missed this.", 100, **kwargs)
    assert not decide(
        again, event(original.text, "已在 Windows 上线", "live", "feature_release", "quote"), previous=[first]
    )["notify"]
    update = post("Now available on Linux too.", 200, **kwargs)
    second = decide(
        update,
        event(
            update.text,
            "Linux 版也已上线",
            "live",
            "feature_release",
            material_change=True,
            products=["Linux"],
        ),
        previous=[first],
    )
    assert "此前：Windows 版上线" in format_notice(update, second)


def test_numbers_require_the_right_source_and_no_cross_event_borrowing():
    item = post("Plus gets 3x usage. Pro gets 2x usage.")
    with pytest.raises(InvalidFacts):
        decide(
            item,
            event("Plus gets 3x usage.", "Plus 额度提高到 2 倍", "live", "quota_change"),
            event("Pro gets 2x usage.", "Pro 额度提高到 3 倍", "live", "quota_change"),
        )


def test_earlier_multiplier_and_model_list_cannot_specify_scope_of_next_reset():
    a = "Previously we shipped GPT-5.2 and gave users 3x usage."
    b = "Another reset is scheduled. See you tomorrow."
    item = post(a + " " + b)
    change = event(
        b,
        "GPT-5.2 使用额度将再次重置",
        "scheduled",
        products=["GPT-5.2"],
        background=["此前发布 GPT-5.2，使用额度提高到3倍"],
        time_hint="尚未确认具体时间。",
    )
    change["evidence"].append(dict(source="target", field="products,background", quote=a))
    decision = decide(item, change)
    body = format_notice(item, decision)
    assert "GPT-5.2" not in body.split("背景")[0] and "GPT-5.2" in body.split("背景")[1]
    assert "3倍" in body and "尚未确认" in body and "12-28" not in body


@pytest.mark.parametrize("headline", ["ChatGPT 上线新语音", "ChatGPT 上线 15 种新语音，支持 Windows"])
def test_launch_must_keep_new_voice_count_and_both_desktop_platforms(headline):
    item = post("ChatGPT now has 15 new voices on Windows and Mac.")
    with pytest.raises(InvalidFacts):
        decide(item, event(item.text, headline, "live", "feature_release"))
    assert decide(
        item, event(item.text, "ChatGPT 在 Windows 和 Mac 上新增 15 种语音", "live", "feature_release")
    )["notify"]


def test_one_reset_expressed_in_chinese_is_not_a_missing_quantity():
    item = post("Plus users get one manual reset.")
    e = event(item.text, "Plus 用户获得一次手动重置机会", kind="banked_reset")
    assert decide(item, e)["notify"]


@pytest.mark.parametrize("mention", ["One more reset is scheduled.", "There will be a reset."])
def test_reject_invalid_image_evidence_container_instead_of_throwing_a_programming_error(mention):
    item = post(mention)
    with pytest.raises(InvalidFacts):
        decide(item, event(item.text, "一次额度重置已安排", "scheduled"), image_text=123)


@pytest.mark.parametrize(
    "text", ["Usage limits are a topic I like.", "Is there a reset?", "No reset today. It is time."]
)
def test_unclear_or_negative_claims_cannot_authorize_urgent_fallback(text):
    item = post(text)
    try:
        result = decide(item, event(text, "新一轮额度重置已安排", "scheduled"))
    except InvalidFacts:
        return
    assert not fallback_allowed(result)


def test_duplicate_duration_is_not_echoed_as_a_second_deadline():
    item = post("Reset started. Give it 10-15 minutes.")
    e = event(
        item.text,
        "重置已开始，预计10至15分钟后生效",
        "started",
        timing=[dict(source="target", quote="10-15 minutes", label="预计生效耗时")],
    )
    notice = format_notice(item, decide(item, e))
    assert notice.count("分钟") == 1


def test_indirect_progress_requires_context_and_labels_the_inference():
    stamp = datetime(2026, 12, 28, 8, 2, tzinfo=BEIJING).timestamp() - STAMP
    a = post("Next reset tomorrow by 4pm PST.")
    preview = decide(
        a,
        event(
            a.text,
            "下一轮额度重置已安排",
            "scheduled",
            timing=[dict(source="target", quote="tomorrow by 4pm PST", future=True)],
        ),
    )
    b = post("At 4pm PST today something was pressed.", stamp)
    weak = event(
        b.text, "使用额度重置已开始", "started", timing=[dict(source="target", quote="At 4pm PST today")]
    )
    with pytest.raises(InvalidFacts):
        decide(b, weak)
    result = decide(b, weak, previous=[preview])
    body = format_notice(b, result)
    assert "据前文判断" in body and "此前：下一轮额度重置已安排" in body
    assert not fallback_allowed(result)
    # A passing mention of time alone is not permission to invent progress.
    vague = post("It is time.", stamp + 60)
    with pytest.raises(InvalidFacts):
        decide(vague, event(vague.text, "使用额度重置已开始", "started"), previous=[preview])


def test_material_change_needs_more_than_a_reworded_title():
    a = post("The reset has started.")
    b = post("We have started resetting.")
    first = decide(a, event(a.text, "已开始重置使用额度", "started"))
    dup = event(b.text, "使用额度已开始重置", "started", continues=a.id + ":0", material_change=True)
    assert not decide(b, dup, previous=[first])["notify"]
    c = post("Reset now rolling out to Plus.")
    progress = event(c.text, "Plus 也开始重置", "started", continues=a.id + ":0", material_change=True)
    assert decide(c, progress, previous=[first])["notify"]


def test_a_short_url_alone_does_not_prove_a_launch():
    item = post("https://t.co/Example1")
    with pytest.raises(InvalidFacts):
        decide(item, event(item.text, "新客户端已正式发布", "live", "feature_release"))
