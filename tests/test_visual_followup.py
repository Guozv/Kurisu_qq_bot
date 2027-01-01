from test_group_images import GROUP, ask, context, get, images, photo, setup, url
from test_gpt_chat_backend import _completed_sse
from packages.core.media import MediaRef
from test_image_context_chat import RecordingResolver, read_history
import time


async def test_quoted_bot_answer_reuses_its_image_without_picture_keywords(tmp_path):
    caption = "图中有个卡通人物。"
    e = setup(tmp_path, replies=[_completed_sse(caption), get("P1"), _completed_sse("第二轮")])
    await e.router.handle(ask("", mid=7, attachments=(MediaRef("image", "7"),)))
    assert images(e.gpt_requests[-1]) == [url(7)]
    assert read_history(e.db, GROUP)[0]["image_ids"]
    e.router.group_history.fetch.return_value = context(
        photo(7),
        dict(
            message_id="8",
            role="assistant",
            speaker_id=800,
            text=caption,
            reply_to_message_id="7",
            reply_to_speaker_id=201,
            time=time.time() - 0.1,
        ),
        photo(9, author=202),
    )
    e.router.message_images = RecordingResolver(context=caption)
    import json

    resolved = e.router.message_images.result
    quote = json.loads(resolved.context)
    quote["shared_message_context"][0].update(speaker_id=800, speaker_name="机器人")
    resolved.context = json.dumps(quote, ensure_ascii=False)
    resolved.plain_quote = caption
    await e.router.handle(ask("认得出来这是谁吗", mid=10, reply_message_id=8))
    assert [images(p) for p in e.gpt_requests] == [[url(7)], [], [url(7)]]
    assert "当前引用关联 P1" in str(e.gpt_requests[1]["input"])


async def test_exact_previous_choice_survives_followup_with_two_images_in_same_message(tmp_path):
    e = setup(
        tmp_path,
        photo(1, count=2),
        replies=[get("P1"), _completed_sse("回答了第一张"), get("P1"), _completed_sse("第二轮")],
    )
    await e.router.handle(ask("看第一张", mid=3))
    original = e.router.group_history.fetch.return_value.recent_images[0]
    e.router.group_history.fetch.return_value = context(
        original,
        dict(message_id="3", role="user", speaker_id=201, text="看第一张", time=time.time() - 0.2),
        dict(message_id="4", role="assistant", speaker_id=800, text="回答了第一张", time=time.time() - 0.1),
    )
    await e.router.handle(ask("还是刚才那张图，右上角是什么", mid=5))
    assert [images(p) for p in e.gpt_requests] == [[], [url(1)], [], [url(1)]]
    assert "当前提问者上次查看 P1" in str(e.gpt_requests[2]["input"])


async def test_no_substitution_when_previous_original_is_missing(tmp_path):
    e = setup(
        tmp_path,
        photo(1, count=2),
        replies=[get("P2"), _completed_sse("看过第二张了"), _completed_sse("先前那张不在目录里")],
    )
    await e.router.handle(ask("看第二张", mid=3))
    assert not images(e.gpt_requests[0]) and images(e.gpt_requests[1]) == [url(2)]
    e.router.group_history.fetch.return_value = context(
        photo(1),
        dict(message_id="3", role="user", speaker_id=201, text="看第二张", time=time.time() - 0.2),
    )
    answer = await e.router.handle(ask("还是刚才那张图", mid=5))
    assert "不在目录" in answer and len(e.gpt_requests) == 3
    assert not images(e.gpt_requests[-1]) and len(e.router.chat.media.calls) == 1
    assert "当前提问者上次查看 P1" not in str(e.gpt_requests[-1]["input"])


def test_quoted_answer_does_not_force_its_photo_into_an_unrelated_turn():
    from packages.core.group_context import GroupLine
    from packages.core.group_focus import group_focus

    history = [
        dict(role="user", message_id="7", content=GroupLine(201, "甲", "").envelope(), image_ids=["x"]),
        dict(role="assistant", message_id="8", content="之前说过。"),
    ]
    for q in (
        "CS2决胜图谁赢了",
        "今天周几",
        "今天是什么日子",
        "明天的天气怎么样",
        "不用再识别图片了，说说天气",
        "不要看图",
        "请不要看图片，直接说说天气",
    ):
        selected = group_focus(history, [], q, "8", "", current_images=False, user_id=201, bot_id=800)
        assert not selected.pictures, q
