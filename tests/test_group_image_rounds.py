"""The selected originals, their ownership and the actual Responses transcript all matter."""

import json
import time
from dataclasses import replace
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from test_gpt_chat_backend import _completed_sse
from test_group_images import GROUP, ask, context, images, offered, photo, setup, url
from test_image_context_chat import RecordingResolver, read_history

from packages.core.group_images import GroupImageTool
from packages.core.group_view import GroupView
from packages.core.media import MediaRef, MediaUnavailable


def call(n, name, **args):
    return _completed_sse(tool_calls=[(f"step{n}", name, args)])


def get(n, *numbers):
    return call(n, "view_images", image_ids=[f"P{i}" for i in numbers])


def output(request, n):
    result = next(
        m for m in request["input"] if m.get("type") == "function_call_output" and m["call_id"] == f"step{n}"
    )
    return json.loads(result["output"])


def reply(mid, parent, *, author=202, text="刚才讨论的内容"):
    return dict(
        message_id=str(mid),
        role="assistant" if author == 800 else "user",
        speaker_id=author,
        text=text,
        reply_to_message_id=str(parent),
        time=time.time() - 0.1,
    )


def quote(e, *, uid=800, text="上次说的内容", refs=()):
    resolver = RecordingResolver(context=text, refs=refs)
    q = json.loads(resolver.result.context)
    q["shared_message_context"][0]["speaker_id"] = uid
    resolver.result.context = json.dumps(q, ensure_ascii=False)
    resolver.result.plain_quote = text if not refs else ""
    e.router.message_images = resolver


@pytest.mark.parametrize("auto", [False, True])
async def test_multi_round_tool_switch_after_judgement(tmp_path, auto):
    replies = ([_completed_sse("REPLY")] if auto else []) + [
        call(1, "list_images", keyword="晚饭"),
        get(2, 2),
        get(3, 1),
        _completed_sse("重新看了，第一张才是。"),
    ]
    e = setup(tmp_path, photo(1), dict(photo(2, 202), text="晚饭 [图片]"), replies=replies)
    e.router.autoreply.set_enabled(101, auto)
    answer = await e.router.handle(ask("仔细认一下，真是这样吗", addressed=not auto))
    assert answer == "重新看了，第一张才是。"
    if auto:
        judge = e.gpt_requests[0]
        assert not images(judge) and "list_images" not in offered(judge)
    a, b, c, d = e.gpt_requests[int(auto) :]
    assert not images(a) and not images(b)
    assert next(t for t in a["tools"] if t.get("name") == "list_images")["strict"] is False
    assert [row["image_id"] for row in output(b, 1)["images"]] == ["P2"]
    assert images(c) == [url(2)]
    assert "view_images" in offered(c)
    assert images(d) == [url(2), url(1)]
    assert "view_images" not in offered(d)
    assert [s["message_id"] for s in read_history(e.db, GROUP)[0]["image_sources"]] == ["2", "1"]


async def test_slide_payload_and_history_over_eight_originals_in_three_reads(tmp_path):
    e = setup(
        tmp_path,
        photo(1, count=10),
        replies=[get(1, 4, 2, 1, 3), get(2, 5, 6), get(3, 8, 7), _completed_sse("已经看完")],
    )
    draft = await e.router._chat_turn(ask("你觉得呢"), text="你觉得呢", defer_commit=True)
    assert [images(p) for p in e.gpt_requests] == [
        [],
        [url(i) for i in range(1, 5)],
        [url(i) for i in range(3, 7)],
        [url(i) for i in range(5, 9)],
    ]
    assert "view_images" not in offered(e.gpt_requests[-1])
    metrics = draft.metrics["group_images"]
    assert (metrics["calls"], metrics["sent"], metrics["extra_calls"]) == (3, 8, 3)
    assert [s["index"] for s in draft.user["image_sources"]] == [4, 5, 6, 7]
    assert [p["image_url"]["url"] for p in draft.images] == images(e.gpt_requests[-1])
    assert "gchat.qpic.cn" not in str(e.gpt_requests)


@pytest.mark.parametrize("depth", [2, 5, 6])
async def test_only_verified_reply_chain_within_five_messages_can_link(tmp_path, depth):
    rows = [photo(1), *(reply(i, i - 1) for i in range(2, depth + 1)), photo(30)]
    reads = [get(2, 1)] if depth <= 5 else []
    e = setup(
        tmp_path, *rows, replies=[call(1, "get_reply_context", depth=5), *reads, _completed_sse("答复")]
    )
    quote(e, uid=202)
    await e.router.handle(ask("认得出来这是谁吗", reply_message_id=depth))
    first, second = e.gpt_requests[:2]
    expected = [url(1)] if depth <= 5 else []
    assert not images(first) and not images(second)
    assert images(e.gpt_requests[-1]) == expected
    messages = output(second, 1)["messages"]
    assert len(messages) == min(depth, 5)
    assert messages[-1]["image_ids"] == (["P1"] if depth <= 5 else [])
    assert len(e.router.chat.media.calls) == len(expected)


@pytest.mark.parametrize("receipt", [True, False])
async def test_missing_original_page_with_confirmed_bot_reply(tmp_path, receipt):
    e = setup(tmp_path, replies=[_completed_sse("上次说的内容"), get(1, 1), _completed_sse("认得出来")])
    draft = await e.router._chat_turn(
        ask("", 7, attachments=(MediaRef("image", "7"),)), text="", defer_commit=True
    )
    if receipt:
        draft.assistant["message_ids"] = [8, 9]
    await e.router.chat._save(draft)
    rows = [] if receipt else [reply(9, 7, author=800)]
    e.router.group_history.fetch.return_value = context(*rows)
    quote(e)
    await e.router.handle(ask("认得出来这是谁吗", reply_message_id=9))
    assert [images(p) for p in e.gpt_requests] == [[url(7)], [], [url(7)]]
    assert len(e.router.chat.media.calls) == 1


async def test_quoted_original_keeps_real_owner_on_followup_and_member_reset(tmp_path):
    origin = photo(7, author=202)
    e = setup(
        tmp_path, origin, replies=[_completed_sse("上次说的内容"), get(1, 1), _completed_sse("还是那张")]
    )
    quote(e, uid=202, refs=origin["refs"])
    await e.router.handle(ask("评价一下", 8, reply_message_id=7))
    e.router.group_history.fetch.return_value = context(
        origin, reply(8, 7, author=201), reply(9, 8, author=800)
    )
    quote(e)
    await e.router.handle(ask("认得出来这是谁吗", 10, reply_message_id=9))
    assert [images(p) for p in e.gpt_requests] == [[url(7)], [], [url(7)]]
    assert len(e.router.chat.media.calls) == 1
    assert [m["image_sources"][0]["speaker_id"] for m in read_history(e.db, GROUP)[::2]] == [202, 202]
    await e.router.chat.clear_member(GROUP, 202)
    assert not any(m.get("image_ids") or m.get("image_sources") for m in read_history(e.db, GROUP))


async def test_per_member_last_selection_and_global_latest(tmp_path):
    e = setup(
        tmp_path,
        photo(1, count=2),
        photo(3, author=202, count=2),
        replies=[r for i in (1, 4, 1, 4, 4) for r in (get(1, i), _completed_sse("答复"))],
    )
    for n, (uid, text) in enumerate(
        (
            (201, "看第一张"),
            (202, "看第二张"),
            (201, "还是刚才那张图"),
            (202, "还是刚才那张图"),
            (201, "最新群图是什么"),
        ),
        90,
    ):
        await e.router.handle(replace(ask(text, n), user_id=uid))
    assert not any(images(p) for p in e.gpt_requests[::2])
    assert [images(p) for p in e.gpt_requests[1::2]] == [[url(i)] for i in (1, 4, 1, 4, 4)]
    for n, previous in [(4, 1), (6, 4), (8, 1)]:
        assert f"当前提问者上次查看 P{previous}" in str(e.gpt_requests[n]["input"])
    assert len(e.router.chat.media.calls) == 2


async def test_description_and_prior_answer_filter_across_topic_change(tmp_path):
    original = photo(1, count=2)
    now = datetime.fromtimestamp(original["time"], ZoneInfo("Asia/Shanghai"))
    e = setup(
        tmp_path,
        original,
        replies=[
            get(1, 2),
            _completed_sse("系统蓝屏了。"),
            _completed_sse("晚饭吃面"),
            call(
                1,
                "list_images",
                author="成员1",
                ordinal=2,
                keyword="蓝屏",
                last_viewed=True,
                start_time=now.isoformat(),
                end_time=now.isoformat(),
            ),
            get(2, 2),
            _completed_sse("可以先检查驱动"),
        ],
    )
    await e.router.handle(ask("看第二张", 85))
    e.router.group_history.fetch.return_value = context(original, dict(photo(3), text="晚饭 [图片]"))
    await e.router.handle(ask("晚饭吃什么", 86))
    await e.router.handle(ask("回到蓝屏的那张图，怎么办", 87))
    assert [images(p) for p in e.gpt_requests] == [[], [url(2)], [], [], [], [url(2)]]
    (record,) = output(e.gpt_requests[-2], 1)["images"]
    assert record["ordinal"] == 2 and record["image_id"] == "P2" and record["old_answer"] == "系统蓝屏了。"
    assert len(e.router.chat.media.calls) == 1


async def test_cache_error_recovers_from_same_source(tmp_path, monkeypatch):
    e = setup(
        tmp_path, photo(1), replies=[get(1, 1), _completed_sse("答复"), get(1, 1), _completed_sse("再次核对")]
    )
    await e.router.handle(ask("看这张图", 80))

    def fail(*args):
        raise OSError("error")

    monkeypatch.setattr(e.router.chat.image_history, "load", fail)
    await e.router.handle(ask("还是刚才那张图", 81))
    assert [images(p) for p in e.gpt_requests] == [[], [url(1)], [], [url(1)]]
    assert len(e.router.chat.media.calls) == 2


async def test_revoke_between_rounds_even_for_metadata(tmp_path):
    page = context(photo(1), photo(2, 202))
    e = setup(tmp_path)
    tool = GroupImageTool(e.router.chat, GROUP, 201, page, GroupView(800, 201), [], None)
    await tool.select("看看", (), ())
    assert (await tool.call({"image_ids": ["P1"]}, "view_images"))["ok"]
    tool.begin_round()
    e.db.set_state("group_context_reset", GROUP.key, {"at": time.time()})
    with pytest.raises(MediaUnavailable):
        await tool.call({}, "list_images")
    with pytest.raises(MediaUnavailable):
        await tool.call({"image_ids": ["P2"]}, "view_images")
    assert len(e.router.chat.media.calls) == 1


@pytest.mark.parametrize("question", ["今天周几", "不用再识别图片了，说说天气", "CS2决胜图谁赢了"])
async def test_quoted_bot_other_subject_still_offers_tools_without_attaching(tmp_path, question):
    e = setup(tmp_path, photo(1), reply(2, 1, author=800))
    quote(e)
    await e.router.handle(ask(question, reply_message_id=2))
    (request,) = e.gpt_requests
    assert not images(request) and not e.router.chat.media.calls
    assert "view_images" in offered(request)


async def test_anaphora_keeps_first_of_two_images(tmp_path):
    e = setup(
        tmp_path,
        photo(1, count=2),
        replies=[get(1, 1), _completed_sse("第一张"), get(1, 1), _completed_sse("右上角")],
    )
    await e.router.handle(ask("看第一张", 70))
    await e.router.handle(ask("这张图右上角是什么", 71))
    assert [images(p) for p in e.gpt_requests] == [[], [url(1)], [], [url(1)]]
    assert len(e.router.chat.media.calls) == 1


async def test_receipt_links_selected_image_while_incoming_message_keeps_original(tmp_path):
    old, current = photo(1, author=202), photo(7)
    e = setup(
        tmp_path,
        old,
        replies=[
            get(1, 1),
            _completed_sse("换到旧图了"),
            call(2, "get_reply_context"),
            get(3, 1),
            _completed_sse("这是旧图"),
            _completed_sse("这是原来的附图"),
        ],
    )
    draft = await e.router._chat_turn(
        ask("改看之前的内容", 7, attachments=current["refs"]), text="改看之前的内容", defer_commit=True
    )
    draft.assistant.update(message_id="8", message_ids=["8"])
    await e.router.chat._save(draft)
    assert [p.get("selected", True) for p in draft.user["image_sources"]] == [False, True]
    e.router.group_history.fetch.return_value = context(old, current, reply(8, 7, author=800))
    quote(e, text="换到旧图了")
    await e.router.handle(ask("这张图里是谁", 9, reply_message_id=8))
    assert images(e.gpt_requests[2]) == images(e.gpt_requests[3]) == []
    assert images(e.gpt_requests[4]) == [url(1)]
    bot, original = output(e.gpt_requests[3], 2)["messages"]
    assert bot["image_ids"] == ["P1"] and original["image_ids"] == ["P2"]
    quote(e, uid=201, refs=current["refs"])
    await e.router.handle(ask("这张图里是谁", 10, reply_message_id=7))
    assert images(e.gpt_requests[-1]) == [url(7)]


@pytest.mark.parametrize("revocation", ["group", "access", "blacklist"])
async def test_no_recreated_cache_after_late_revocation(tmp_path, revocation):
    e = setup(tmp_path, photo(1, author=202), replies=[get(1, 1), _completed_sse("看到了")])
    draft = await e.router._chat_turn(ask("看看这张图"), text="看看这张图", defer_commit=True)
    assert draft.images and draft.user["image_sources"][0]["speaker_id"] == 202
    if revocation == "group":
        e.db.set_state("group_context_reset", GROUP.key, {"at": time.time()})
    elif revocation == "access":
        e.db.set_state("access", "groups", [102])
    else:
        e.router.blacklist.add(202, 101)
    await e.router.chat._save(draft)
    assert not any(row.get("image_ids") or row.get("image_sources") for row in read_history(e.db, GROUP))


async def test_current_quote_retains_qq_time_without_a_recent_page_and_rechecks_access(tmp_path):
    e = setup(tmp_path)
    quote(e, uid=202, refs=photo(7)["refs"])
    r = e.router.message_images.result
    data = json.loads(r.context)
    stamp = int(time.time()) - 1800
    data["shared_message_context"][0]["quoted_at"] = stamp
    r.context = json.dumps(data, ensure_ascii=False)
    draft = await e.router._chat_turn(ask("看引用", 9, reply_message_id=7), text="看引用", defer_commit=True)
    assert draft.user["image_sources"] == [{"message_id": "7", "speaker_id": 202, "index": 0, "time": stamp}]
    assert draft.metrics["group_images"]["quote"] == 1
    e.router.blacklist.add(202, 101)
    await e.router.handle(ask("再看看", 10, reply_message_id=7))
    assert len(e.gpt_requests) == 1


@pytest.mark.parametrize(
    "limit, count, batches, expected",
    [
        (4, 7, [[1, 2, 3, 4], [5, 6], [1, 7]], [5, 6, 1, 7]),
        (1, 2, [[1], [2], [1]], [1]),
        (4, 5, [[1, 2, 3, 4], [1, 2, 5]], [4, 1, 2, 5]),
    ],
)
async def test_evicted_picture_reenters_window_without_redownload(tmp_path, limit, count, batches, expected):
    responses = [get(n, *batch) for n, batch in enumerate(batches, 1)]
    e = setup(tmp_path, photo(1, count=count), replies=[*responses, _completed_sse("确认了")])
    e.settings.media_max_images = limit
    draft = await e.router._chat_turn(ask("帮忙分析"), text="帮忙分析", defer_commit=True)
    last = e.gpt_requests[-1]
    assert images(last) == [url(i) for i in expected]
    assert output(last, len(batches))["visible"] == [f"P{i}" for i in expected]
    assert output(last, len(batches))["loaded"] == [f"P{i}" for i in batches[-1]]
    assert len(e.router.chat.media.calls) == count
    assert draft.metrics["group_images"]["sent"] == sum(map(len, batches))
    assert [r["index"] + 1 for r in draft.user["image_sources"]] == expected


async def test_sticker_filter_does_not_renumber_originals(tmp_path):
    original = photo(1, count=2)
    first, second = original["refs"]
    original["refs"] = (replace(first, sticker_hint=True), second)
    e = setup(tmp_path, original, replies=[_completed_sse("请引用原图"), get(1, 1), _completed_sse("已看到")])
    assert "引用" in await e.router.handle(ask("看第一张", 3))
    assert "view_images" in offered(e.gpt_requests[0])
    assert not e.router.chat.media.calls
    await e.router.handle(ask("看第二张", 4))
    assert not images(e.gpt_requests[-2]) and images(e.gpt_requests[-1]) == [url(2)]
    assert read_history(e.db, GROUP)[-2]["image_sources"][0]["index"] == 1


async def test_compare_new_attachment_and_receipted_picture_after_model_read(tmp_path):
    original = photo(7)
    e = setup(tmp_path, replies=[_completed_sse("上次说的内容"), get(1, 1), _completed_sse("一起看了")])
    draft = await e.router._chat_turn(ask("", 7, attachments=original["refs"]), text="", defer_commit=True)
    draft.assistant.update(message_id="8", message_ids=["8"])
    await e.router.chat._save(draft)
    e.router.group_history.fetch.return_value = context(original, reply(8, 7, author=800))
    quote(e)
    await e.router.handle(
        ask("这张和上面那张图对比一下", 9, reply_message_id=8, attachments=photo(9)["refs"])
    )
    assert [images(r) for r in e.gpt_requests] == [[url(7)], [url(9)], [url(9), url(7)]]
    assert len(e.router.chat.media.calls) == 2
    saved = read_history(e.db, GROUP)[-2]
    assert [s["message_id"] for s in saved["image_sources"]] == ["9", "7"]
    assert [s.get("selected", True) for s in saved["image_sources"]] == [False, True]


@pytest.mark.parametrize("question", ["前面一组的第二张右下角是什么", "看第二张", "前面一组的第一张"])
async def test_earlier_group_or_ambiguous_ordinal_delegates_to_model(tmp_path, question):
    selected = 1 if "第一张" in question else 2
    e = setup(
        tmp_path,
        photo(1, count=2),
        reply(20, 1, author=201),
        photo(3),
        replies=[get(1, selected), _completed_sse("已查看前面一组")],
    )
    await e.router.handle(ask(question))
    first, second = e.gpt_requests
    assert not images(first) and "view_images" in offered(first)
    assert images(second) == [url(selected)]
    assert len(e.router.chat.media.calls) == 1


async def test_complete_directory_and_edges_use_one_numbering_without_reading(tmp_path):
    page = context(photo(1, count=2), reply(3, 1), dict(photo(4, count=40), reply_to_message_id="3"))
    # The ordinary text budget can drop the original. QQ's verified page still has the edges.
    page = replace(
        page,
        image_messages=page.messages,
        messages=page.messages[-1:],
        recent_images=tuple(dict(row, offset=i) for row, i in zip(page.recent_images, (-3, -1), strict=True)),
    )
    e = setup(tmp_path)
    tool = GroupImageTool(e.router.chat, GROUP, 201, page, GroupView(800, 201), [], None)
    await tool.select("上一张", (), (), reply_id=4)
    directory = tool.prompt()[1]["content"]
    assert "P1 M1 第1张" in directory and "P2 M1 第2张" in directory
    assert "P42 M3 第40张" in directory and "M3 引用 M2" in directory and "M2 引用 M1" in directory
    assert {t["function"]["name"] for t in tool.tools} == {"view_images", "list_images", "get_reply_context"}
    listed = await tool.call({"message_id": "M3", "ordinal": 40}, name="list_images")
    assert listed["images"][0]["reply_to"] == "M2"
    chain = await tool.call({}, name="get_reply_context")
    assert [m["message_id"] for m in chain["messages"]] == ["M3", "M2", "M1"]
    assert not e.router.chat.media.calls and not tool.images
    assert (await tool.call({"image_ids": ["P1"]}, name="view_images"))["ok"]
    assert [img["image_url"]["url"] for img in tool.images] == [url(1)]


@pytest.mark.parametrize("case", ["unavailable", "empty", "member_reset", "blocked", "disabled", "sticker"])
async def test_cached_directory_is_scoped_and_never_reads_before_selection(tmp_path, case, monkeypatch):
    from unittest.mock import Mock

    e = setup(tmp_path)
    await e.router.handle(ask("这张图", 7, attachments=(MediaRef("image", "7"),)))
    saved = read_history(e.db, GROUP)
    if case == "member_reset":
        e.db.set_state("group_member_reset", GROUP.key + ":201", {"at": time.time()})
    if case == "blocked":
        e.router.blacklist.add(201, 101)
    if case == "disabled":
        e.settings.group_context_enabled = False
    if case == "sticker":
        saved[0]["image_sources"][0]["sticker"] = True
    load = Mock(wraps=e.router.chat.image_history.load)
    monkeypatch.setattr(e.router.chat.image_history, "load", load)
    page = replace(context(), note="" if case == "empty" else "QQ 暂时不可用")
    tool = GroupImageTool(e.router.chat, GROUP, 202, page, GroupView(800, 202), saved, None)
    await tool.select("帮我看看上一张", (), ())
    load.assert_not_called()
    if case != "unavailable":
        assert not tool.tools and not tool.prompt()
        return
    assert "P1 M1 第1张" in str(tool.prompt())
    await tool.call({}, "list_images")
    load.assert_not_called()
    await tool.call({"image_ids": ["P1"]}, "view_images")
    load.assert_called_once()
    assert [img["image_url"]["url"] for img in tool.images] == [url(7)]
    assert len(e.router.chat.media.calls) == 1


@pytest.mark.parametrize("case", ["actual", "fake_text", "wrong_sender", "other_message", "reset"])
async def test_forward_images_are_listed_only_for_original_visible_qq_bundle(tmp_path, case, monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from packages.core.group_history import GroupHistoryClient
    from packages.core.message_images import ResolvedMessageImages
    from test_group_history import message

    e = setup(tmp_path)
    refs = (MediaRef("image", "3"), MediaRef("image", "4"))
    body = json.dumps({"shared_message_context": [
        {"source": "forward", "speaker_id": 202, "text": "第一页图注", "image_numbers": [1]},
        {"source": "forward", "speaker_id": 203, "text": "第二页图注", "image_numbers": [2]},
    ]}, ensure_ascii=False)
    e.router.message_images.resolve = AsyncMock(return_value=ResolvedMessageImages(refs, body))
    await e.router.handle(ask("这是打包材料", 7, forward_ids=("not-for-model",)))
    prior = read_history(e.db, GROUP)
    seq = 9 if case == "other_message" else 7
    actor = 202 if case == "wrong_sender" else 201
    raw = message(seq, "[合并转发]", group_id=101, user_id=actor, time=int(time.time())-1)
    if case != "fake_text":
        raw["message"] = [{"type": "forward", "data": {"id": "not-for-model"}}]
    if case == "reset":
        e.db.set_state("group_member_reset", GROUP.key + ":201", {"at": time.time(), "message_id": "7"})
    history = GroupHistoryClient(e.settings, e.db)
    rows, pictures = history._parse_with_images(GROUP, [raw], "40", time.time())
    page = replace(context(*rows), recent_images=pictures)
    view = GroupView(800, 206)
    view.bind(page)
    reader = GroupImageTool(e.router.chat, GROUP, 206, page, view, prior, None)
    load = Mock(wraps=e.router.chat.image_history.load)
    monkeypatch.setattr(e.router.chat.image_history, "load", load)
    await reader.select("上次那张海报呢", (), ())
    load.assert_not_called()
    if case != "actual":
        assert not reader.catalog
        return
    directory = reader.prompt()[1]["content"]
    assert "P1 M1 第1张" in directory and "P2 M1 第2张" in directory
    assert "第二页图注" in directory.split("P2 M1 第2张")[1] and "not-for-model" not in directory
    assert (await reader.call({"image_ids": ["P2"]}, name="view_images"))["ok"]
    load.assert_called_once()
    assert reader.images[0]["image_url"]["url"] == url(4)
