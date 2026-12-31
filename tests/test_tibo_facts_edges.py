"""Small adversarial model outputs, evaluated entirely against synthetic posts."""

from datetime import datetime

import pytest

from packages.core.tibo_facts import InvalidFacts, fallback_allowed, primary, validate
from packages.core.tibo_feed import TiboPost
from packages.core.tibo_render import BEIJING, format_notice, validate_timing_quote

POSTED = datetime(2026, 12, 29, 7, 3, tzinfo=BEIJING).timestamp()


def _post(text, old_quote=""):
    def snowflake(stamp):
        return str((int(stamp * 1000) - 1288834974657) << 22)

    return TiboPost(
        snowflake(POSTED),
        text,
        POSTED,
        quoted_text=old_quote,
        quoted_author="thsottiaux" if old_quote else "",
        quote_url=f"https://x.com/thsottiaux/status/{snowflake(POSTED - 86400)}" if old_quote else "",
    )


def _check(post, headline="使用额度已重置", *, kind="usage_reset", phase="completed", **fields):
    event = {
        "event_type": kind,
        "phase": phase,
        "headline": headline,
        "evidence": [{"source": "target", "quote": post.text}],
        **fields,
    }
    return validate(post, {"notify": True, "id": post.id, "events": [event]}, primary(post), [], "offline")


def _scheduled(post, quote, source="target"):
    return _check(
        post,
        "使用额度将重置",
        phase="scheduled",
        timing=[
            {"source": source, "quote": quote, "label": "预计完成", "future": True},
        ],
    )


@pytest.mark.parametrize(
    ("original", "partial", "expected"),
    [
        ("tomorrow by 4pm PST", "by 4pm PST", "不晚于 2026-12-30 08:00"),
        ("tomorrow by 4pm PST", "4pm PST", "不晚于 2026-12-30 08:00"),
        ("by 4pm PST", "4pm PST", "不晚于 2026-12-29 08:00"),
        ("around 4pm PST", "4pm PST", "约 2026-12-29 08:00"),
        ("by 4pm PST tomorrow", "by 4pm PST", "不晚于 2026-12-30 08:00"),
        ("2026-12-30 by 4pm UTC+08:00", "2026-12-30 by 4pm UTC", "不晚于 2026-12-30 16:00"),
    ],
)
def test_time_snippets_cannot_change_calendar_day_offset_or_qualifier(original, partial, expected):
    post = _post(f"Reset landing {original}.")
    with pytest.raises(InvalidFacts):
        _scheduled(post, partial)
    assert expected in format_notice(post, _scheduled(post, original))


def test_old_self_quote_cannot_supply_a_fresh_reset_deadline():
    post = _post("Another reset coming!", "A reset by 4pm PST.")
    with pytest.raises(InvalidFacts):
        _scheduled(post, "by 4pm PST", "quote")


@pytest.mark.parametrize("text", ["No reset today.", "Could you reset my limits?"])
def test_negative_or_requested_reset_never_authorizes_fallback(text):
    try:
        decision = _check(_post(text))
    except InvalidFacts:
        return
    assert not fallback_allowed(decision)


def test_old_self_quote_alone_is_not_evidence_of_a_new_reset():
    post = _post("Thanks!", "A reset by 4pm PST.")
    with pytest.raises(InvalidFacts):
        _check(post, evidence=[{"source": "quote", "quote": post.quoted_text}])


def test_goodbye_does_not_authorize_another_scheduled_reset():
    with pytest.raises(InvalidFacts):
        _check(_post("See you tomorrow."), "使用额度将重置", phase="scheduled")


def test_manual_reset_grant_needs_correct_kind_and_quantity():
    post = _post("Plus users get 3 manual resets.")
    with pytest.raises(InvalidFacts):
        _check(post, "Plus 使用额度已重置")
    with pytest.raises(InvalidFacts):
        _check(post, "Plus 用户获手动重置机会", kind="banked_reset")
    decision = _check(post, "Plus 用户获 3 次手动重置机会", kind="banked_reset")
    assert "3 次手动重置" in format_notice(post, decision)


def test_team_plan_is_representable():
    post = _post("Team users' limits were reset.")
    assert _check(post, "Team 用户的使用额度已重置")["notify"]


def test_codex_model_suffix_is_part_of_the_release_name():
    post = _post("ChatGPT users now have GPT-5.4-Codex.")
    with pytest.raises(InvalidFacts):
        _check(post, "ChatGPT 已推出 GPT-5.4", kind="feature_release", phase="live")
    assert _check(post, "ChatGPT 已推出 GPT-5.4-Codex", kind="feature_release", phase="live")["notify"]


@pytest.mark.parametrize(
    ("quote", "source"),
    [
        ("4pm PST", "Reset by 4pm PST."),
        ("by 4pm PST", "Tomorrow, reset by 4pm PST."),
        ("by 4pm PST", "Reset by 4pm PST on Dec. 31."),
        ("by 4pm PST", "Reset by 4pm PST on Friday."),
        ("by 4pm PST", "Reset by 4pm PST tomorrow."),
        ("4pm UTC", "Reset at 4pm UTC+08:00."),
        ("15 minutes", "Give it 10-15 minutes."),
        ("until January 2", "Valid until January 2, 2027."),
        ("tomorrow", "See you tomorrow."),
        ("10-15 minutes, by 4pm PST", "Give it 10-15 minutes, by 4pm PST."),
    ],
)
def test_timing_context_refuses_clipped_calendar_clock_and_duration(quote, source):
    assert not validate_timing_quote(quote, source, POSTED, future=True)


@pytest.mark.parametrize(
    ("quote", "source"),
    [
        ("by 4pm PST", "Reset by 4pm PST. See you tomorrow!"),
        ("by 4pm PST.", "Reset by 4pm PST. See you tomorrow!"),
        ("by 4pm PST", "The next reset lands by 4pm PST.\nSee you tomorrow!"),
        ("by 4pm PST", "Reset by 4pm PST\nSee you tomorrow!"),
        ("by 4pm PST", "Reset by 4pm PST and again tomorrow by 6pm PST."),
        ("tomorrow by 6pm PST", "Reset by 4pm PST and again tomorrow by 6pm PST."),
        ("tomorrow by 4 p.m. PST", "Reset tomorrow by 4 p.m. PST."),
        ("by 4pm", "Reset by 4pm."),
        ("by 4pm CST", "Reset by 4pm CST."),
        ("until January 2", "Free until January 2."),
        ("10-15 minutes", "Give it 10-15 minutes."),
        ("10-15 minutes", "Give it 10-15 minutes, by 4pm PST."),
        ("by 4pm PST", "Give it 10-15 minutes, by 4pm PST."),
    ],
)
def test_timing_context_accepts_complete_snippets_without_borrowing_other_dates(quote, source):
    assert validate_timing_quote(quote, source, POSTED, future=True)


def test_notice_preserves_calendar_day_if_clock_zone_is_missing():
    post = _post("Reset landing on December 30 by 4pm.")
    body = format_notice(post, _scheduled(post, "December 30 by 4pm"))
    assert "12月30日（原文未注明时区）" in body and "无法确定北京时间" in body
    assert "16:00" not in body and "4pm" not in body


def test_current_reset_and_a_goodbye_are_two_different_claims():
    post = _post("Plus usage limits have been reset. See you tomorrow.")
    decision = _check(post, "Plus 使用额度已重置", time_hint="结尾提到次日再见，未确认下一次重置。")
    body = format_notice(post, decision)
    assert "已完成" in body and "未确认下一次重置" in body and "预告" not in body


def test_an_evidence_snippet_must_not_erase_the_negation():
    with pytest.raises(InvalidFacts):
        _check(_post("No reset today."), evidence=[{"source": "target", "quote": "reset today"}])
