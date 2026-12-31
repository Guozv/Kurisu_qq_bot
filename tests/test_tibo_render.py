from datetime import datetime

import pytest

from packages.core.tibo_feed import TiboPost
from packages.core.tibo_render import (
    BEIJING,
    beijing_stamp,
    event_time_beijing,
    format_notice,
    has_time_expression,
    timing_text,
)


def posted(day, hour, minute=0):
    return datetime(2026, 12, day, hour, minute, tzinfo=BEIJING).timestamp()


POST = TiboPost("2000000000000000001", "Reset by 4pm PST", posted(29, 7, 3))


def event(**fields):
    return {"phase": "scheduled", "event_type": "usage_reset", "headline": "Plus 使用额度将重置", **fields}


def timing(quote, **fields):
    return {"source": "target", "quote": quote, "label": "重置时间", "future": True, **fields}


def notice(*events):
    return format_notice(POST, {"version": 2, "notify": True, "events": events})


@pytest.mark.parametrize(
    ("stamp", "phrase", "expected"),
    [
        (posted(29, 7, 3), "by 4pm PST", "不晚于 2026-12-29 08:00"),
        (posted(30, 9, 37), "by 6pm PST", "不晚于 2026-12-30 10:00"),
        (posted(30, 15, 57), "around 11:59 p.m. Pacific Time", "约 2026-12-30 15:59"),
        (posted(30, 16, 1), "by 00:05 PT", "不晚于 2026-12-30 16:05"),
    ],
)
def test_undated_future_clock_uses_posting_zone_same_day_only(stamp, phrase, expected):
    assert event_time_beijing(phrase, stamp) == ""
    assert event_time_beijing(phrase, stamp, future=True) == expected + "（北京时间）（日期按发帖当地推算）"


@pytest.mark.parametrize(
    "phrase",
    [
        "by 12am PST",
        "by 7:59am PT",
        "11:59 PM",
        "by 4pm CST",
        "by 4pm IST",
        "4pm PST / 7pm EST",
        "by 4pm PT or CST",
        "from 4-6pm PT",
        "by Friday 4pm PT",
        "today and tomorrow 4pm PT",
        "tomorrow 1pm and 16:00 PT",
        "tomorrow 16:77 PT",
        "tomorrow 00pm PST",
        "tomorrow 24:00 PT",
        "2030-03-10 02:30 PT",
        "2030-11-03 01:30 PT",
        "tomorrow 4pm UTC+14:01",
        "tomorrow 4pm GMT+19",
        "4 to 6pm PT",
        "between 4 and 6pm PT",
        "4pm PT in 2 days",
        "4pm PT on the 31st",
        "4pm PST or CET",
        "4pm GMT+08:3",
        "day after tomorrow 4pm PST",
        "tomorrow 4pm",
        "2027-02-29 16:00 PT",
        "01/02 4pm PT",
        "See you tomorrow.",
        "tomorrow by EOD",
    ],
)
def test_ambiguous_invalid_or_elapsed_times_are_not_rolled_to_tomorrow(phrase):
    assert not event_time_beijing(phrase, posted(29, 15, 58), future=True)


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("明日 16:00 北京时间", "2026-12-30 16:00"),
        ("tomorrow by 4pm PST", "不晚于 2026-12-30 08:00"),
        ("December 31st, 2026 4pm PST", "2027-01-01 08:00"),
        ("31 Dec 2026 4:30 PM PT", "2027-01-01 08:30"),
        ("12/31/2026 16:00 PST", "2027-01-01 08:00"),
        ("2026/12/31 16:00 GMT+08:00", "2026-12-31 16:00"),
        ("2026-12-31T16:00Z", "2027-01-01 00:00"),
        ("2026年12月31日 16:00 北京时间", "2026-12-31 16:00"),
        ("2026-07-03 16:00 PT", "2026-07-04 07:00"),
        ("2026-07-03 16:00 Eastern Time", "2026-07-04 04:00"),
        ("2026-07-03 16:00 UTC+05:30", "2026-07-03 18:30"),
    ],
)
def test_explicit_times_preserve_precision_and_dst(phrase, expected):
    assert event_time_beijing(phrase, POST.published_at) == expected + "（北京时间）"


@pytest.mark.parametrize(
    ("phrase", "expected"),
    [
        ("until January 2", "截至 1月2日（原文未注明时区）"),
        ("through Dec. 31, 2026", "截至 2026年12月31日（原文未注明时区）"),
        ("expires on 2027-01-02 PST", "2027年1月2日（太平洋标准时间）"),
        ("10 to 15 minutes", "10–15分钟"),
        ("10-15 minutes", "10-15分钟"),
        ("within 24 hours", "24小时内"),
        ("up to 2 weeks", "最长 2周"),
        ("for 30 days", "30天"),
        ("See you tomorrow.", ""),
        ("February 30", ""),
        ("12/31 4pm", ""),
    ],
)
def test_only_as_precise_as_the_source(phrase, expected):
    assert timing_text(phrase, POST.published_at) == expected
    assert event_time_beijing(phrase, POST.published_at) == ""


def test_summary_date_filter_ignores_versions_durations_and_qualified_source_dates():
    for text in (
        "GPT-5.4",
        "GPT-5.4-2026-12-31",
        "Codex 2.0",
        "15分钟",
        "4小时",
        "1月2日截止（原文未注明时区）",
    ):
        assert not has_time_expression(text)
    for text in ("today", "明天", "今天下午4点", "16:30", "4pm", "12月31日", "UTC+8", "by 4pm PST"):
        assert has_time_expression(text)


def test_completed_reset_and_soft_hint_remain_distinct():
    post = TiboPost(POST.id, "Plus limits have been reset. See you tomorrow.", posted(27, 6))
    decision = {
        "notify": True,
        "version": 2,
        "events": [
            event(
                phase="completed",
                headline="Plus 使用额度已重置",
                audience=["Plus"],
                timing=[timing("See you tomorrow.")],
                time_hint="原帖提到次日再见，未确认下一次重置。",
            )
        ],
    }
    body = format_notice(post, decision)
    assert "已完成" in body.splitlines()[0] and body.count("Plus") == 1
    assert "未确认下一次重置" in body and "2026-12-28" not in body and "预告" not in body
    assert body.count("北京时间") == 1 and body.count(post.url) == 1


def test_quote_times_use_their_own_posting_timestamp_only():
    body = notice(
        event(
            timing=[
                timing("by 4pm PST", published_at=POST.published_at),
                timing("by 4pm PST", source="quote", published_at=posted(27, 7), label="原定时间"),
                timing("tomorrow 4pm PST", source="ref1", published_at=None, label="另帖时间"),
            ]
        )
    )
    assert "重置时间：不晚于 2026-12-29 08:00" in body
    assert "原定时间：不晚于 2026-12-27 08:00" in body
    assert "另帖时间：原文" in body and "2026-12-30" not in body
    assert body.count("日期按发帖当地推算") == 2 and "PST" not in body


def test_dynamic_sections_keep_model_numbers_conditions_and_safe_plain_text():
    body = notice(
        event(
            phase="rolling_out",
            event_type="feature_release",
            headline="**GPT-5.4** 开始开放",
            products=["GPT-5.4", "Codex"],
            audience=["Pro 用户"],
            changes=["限额提高 2 倍", "限额提高 2 倍"],
            actions=["需更新到 0.115.1 以上"],
            background=["无", "此前仅限受邀用户", "将在指定时间前完成传播"],
        ),
        event(
            event_type="banked_reset",
            headline="Plus 将获 2 次手动重置",
            changes=["仅可自行触发"],
            timing=[timing("until January 2", label="有效期"), timing("10-15 minutes", label="生效耗时")],
            actions=["[CQ:at,qq=all] 进入设置领取 https://example.invalid/"],
            previous="上次发放 1 次",
        ),
    )
    assert "逐步开放" in body.splitlines()[0] and "GPT-5.4" in body.splitlines()[0]
    assert body.count("GPT-5.4") == body.count("限额提高 2 倍") == body.count("推文时间") == 1
    assert body.count("https://") == 1 and body.endswith(POST.url)
    for detail in (
        "Codex",
        "Pro 用户",
        "0.115.1",
        "此前仅限受邀用户",
        "2 次手动重置",
        "仅可自行触发",
        "1月2日（原文未注明时区）",
        "10-15分钟",
        "进入设置领取",
        "上次发放 1 次",
    ):
        assert detail in body
    for bad in ("[CQ:", "example.invalid", "**", "传播", "未能", "January", "minutes", "背景：无"):
        assert bad not in body


def test_long_optional_context_never_crowds_out_other_events_or_deadlines():
    body = notice(
        event(background=["冗长说明" * 200, "仅限付费用户", "之前使用 GPT-5.2"]),
        event(
            headline="Codex CLI 更新到 v0.121.23",
            actions=["请升级到 0.121.23"],
            timing=[timing("by 4pm PST")],
        ),
    )
    assert len(body) <= 800 and "冗长" not in body and "仅限付费用户" in body
    assert "之前使用 GPT-5.2" in body
    assert "Codex CLI 更新到 v0.121.23" in body and "请升级到 0.121.23" in body
    assert "2026-12-29 08:00" in body and body.endswith(POST.url)


def test_legacy_notice_is_unchanged():
    decision = {
        "notify": True,
        "kind": "usage_reset",
        "phase": "scheduled",
        "summary": "使用额度将重置。",
        "timing_quote": "tomorrow by 4pm PST",
    }
    assert format_notice(POST, decision) == (
        "Tibo · 额度重置预告\n\n使用额度将重置。\n\n推文时间："
        + beijing_stamp(POST.published_at)
        + "\n\n公告所述时间：不晚于 2026-12-30 08:00（北京时间）\n\n原推文："
        + POST.url
    )


def test_even_malformed_summary_fragments_cannot_copy_english_clocks_or_cq():
    body = notice(
        event(
            headline="Plus 将重置使用额度（by 4pm PST）",
            timing=[timing("by 4pm PST")],
            changes=["[CQ:at,qq=all]"],
            actions=["升级到 GPT-5.4"],
            products=["GPT-5", "GPT-5.4"],
        )
    )
    assert "Plus 将重置使用额度" in body and "GPT-5、GPT-5.4" in body
    assert "08:00" in body and all(part not in body for part in ("[CQ:", "by", "4pm", "PST", "（）"))
