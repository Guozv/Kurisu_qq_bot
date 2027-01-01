"""Verify actual model payloads rather than accepting a textual [图片] placeholder."""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_gpt_chat_backend import _completed_sse, _setup_router
from test_group_history import SCOPE, make, message
from test_image_context_chat import ImageMedia, image_for, read_history

from apps.qqbot.router import Request
from packages.core.chat import ConversationScope
from packages.core.group_history import GroupContext
from packages.core.media import MediaRef, MediaUnavailable

GROUP = ConversationScope(800, "group", 101)
TOOL = "view_images"


def photo(number, author=201, *, age=1, name=None, count=1, sticker=False):
    return {
        "message_id": str(number),
        "speaker_id": author,
        "speaker_name": name or ("小明" if author == 201 else "小红"),
        "role": "user",
        "text": "[图片]",
        "time": int(time.time()) - age,
        "refs": tuple(
            MediaRef("image", str(i), "https://gchat.qpic.cn/private", sticker_hint=sticker)
            for i in range(number, number + count)
        ),
    }


def context(*rows):
    messages = tuple({k: v for k, v in row.items() if k != "refs"} for row in rows)
    return GroupContext(
        GROUP.key, messages, as_of=time.time(), recent_images=tuple(r for r in rows if r.get("refs"))
    )


def setup(tmp_path, *rows, replies=None, ds=None):
    e = _setup_router(tmp_path, gpt_sse=replies or [_completed_sse("已回答")], ds_replies=ds)
    e.settings.refine_enabled = False
    e.settings.websearch_auto = False
    e.router.chat.backends.set_group(101, "deepseek" if ds else "gpt")
    e.router.chat.media = ImageMedia()
    e.router.group_history = SimpleNamespace(configured=True, fetch=AsyncMock(return_value=context(*rows)))
    return e


def ask(text, mid=90, **kw):
    return Request(
        800, 201, "group", 101, text, nickname="小明", message_id=mid, message_time=int(time.time()), **kw
    )


def images(payload):
    return [
        p["image_url"] for m in payload["input"] for p in m.get("content", []) if p["type"] == "input_image"
    ]


def url(i):
    return image_for(i)["image_url"]["url"]


def offered(payload):
    return [x.get("name") for x in payload.get("tools", [])]


def get(*ids):
    return _completed_sse(tool_calls=[("visual", TOOL, {"image_ids": list(ids)})])


@pytest.mark.parametrize(
    "text,expected",
    [
        ("刚才那张截图是什么意思", [5]),
        ("上一张", [1]),
        ("这个", [6]),
        ("帮我看看", [1, 4]),
        ("第几张有字", [1, 3]),
        ("帮我看看这几张图片", [2, 3, 4, 5]),
        ("看看第二张", [2]),
        ("这张是什么", [5]),
        ("比较一下前两张", [1, 2]),
        ("看看小红的截图", [6]),
        ("看下我刚才发的图", [2, 3, 4, 5]),
    ],
)
async def test_only_model_selects_recent_originals(tmp_path, text, expected):
    e = setup(
        tmp_path,
        photo(1, count=2, age=9999),
        photo(3, count=3, age=9998),
        photo(6, 202, age=9997),
        replies=[get(*(f"P{i}" for i in expected)), _completed_sse("已回答")],
    )
    prepare = e.router.chat.media.prepare

    async def checked(scope, refs):
        assert len(e.gpt_requests) == 1 and not images(e.gpt_requests[0])
        return await prepare(scope, refs)

    e.router.chat.media.prepare = checked
    await e.router.handle(ask(text))
    before, after = e.gpt_requests
    assert not images(before)
    assert {TOOL, "list_images", "get_reply_context"} <= set(offered(before))
    assert "get_group_images" not in offered(before)
    assert all(f"P{i}" in str(before["input"]) for i in range(1, 7))
    assert images(after) == [url(i) for i in expected]
    assert len(e.router.chat.media.calls) == len(expected)
    assert "gchat.qpic.cn" not in json.dumps(e.gpt_requests)


async def test_unclear_followup_loads_only_on_tool_call(tmp_path):
    e = setup(tmp_path, photo(1), photo(2), replies=[get("P2"), _completed_sse("这是一个报错")])
    reply = await e.router.handle(ask("这个报错怎么修"))
    assert reply == "这是一个报错"
    first, second = e.gpt_requests
    assert TOOL in offered(first) and not images(first)
    assert "P1" in str(first["input"]) and "P2" in str(first["input"])
    assert TOOL in offered(second) and images(second) == [url(2)]
    assert "gchat.qpic.cn" not in str(second)
    results = [m for m in second["input"] if m["type"] == "function_call_output"]
    assert len(results) == 1 and results[0]["call_id"] == "visual" and "base64" not in str(results)
    assert len(e.router.chat.media.calls) == 1
    assert "base64" not in str(read_history(e.db, GROUP))


@pytest.mark.parametrize("text", ["怎么看", "看看上一张图片", "刚才那张", "这张图", "看看第二张", "帮我看看"])
async def test_no_tool_no_download(tmp_path, text):
    e = setup(tmp_path, photo(1))
    await e.router.handle(ask(text))
    assert len(e.gpt_requests) == 1 and TOOL in offered(e.gpt_requests[0])
    assert not images(e.gpt_requests[0]) and not e.router.chat.media.calls


async def test_new_picture_beats_old_cached_answer(tmp_path):
    e = setup(
        tmp_path,
        replies=[
            _completed_sse("旧图"),
            get("P1"),
            _completed_sse("新图"),
            get("P1"),
            _completed_sse("缓存命中"),
        ],
    )
    await e.router.handle(ask("旧图", 7, attachments=(MediaRef("image", "7"),)))
    e.router.group_history.fetch.return_value = context(photo(8))
    await e.router.handle(ask("刚才那张截图是什么意思"))
    assert not images(e.gpt_requests[-2]) and images(e.gpt_requests[-1]) == [url(8)]
    await e.router.handle(ask("看这张图", 91))
    assert not images(e.gpt_requests[-2]) and images(e.gpt_requests[-1]) == [url(8)]
    assert len(e.router.chat.media.calls) == 2


async def test_recent_images_independent_of_text_budget_and_window(tmp_path):
    rows = [message(i, message=[{"type": "image", "data": {"file": str(i)}}]) for i in (1, 2)]
    rows += [message(i, "x" * 950) for i in range(3, 42)]
    _, _, _, client = make(tmp_path, [{"messages": rows}])
    page = await client.fetch(SCOPE, message_id=50, message_time=1200)
    assert len(page.messages) == 40
    assert sum(len(m["text"]) for m in page.messages) <= client.settings.group_context_max_chars
    assert page.messages[0]["message_id"] == "2"
    assert page.expanded["3"] == "x" * 950 and "1" not in page.expanded
    assert [r["message_id"] for r in page.recent_images] == ["2"]


@pytest.mark.parametrize("skip", [True, False])
async def test_automatic_judges_before_history_tool(tmp_path, skip):
    replies = [_completed_sse("SKIP" if skip else "REPLY"), get("P1"), _completed_sse("解答")]
    e = setup(tmp_path, photo(1, age=9999), replies=replies)
    e.router.autoreply.set_enabled(101, True)
    await e.router.handle(ask("这咋修", addressed=False))
    assert not images(e.gpt_requests[0]) and TOOL not in offered(e.gpt_requests[0])
    if skip:
        assert len(e.gpt_requests) == 1 and not e.router.chat.media.calls
    else:
        assert len(e.gpt_requests) == 3
        assert TOOL in offered(e.gpt_requests[1]) and images(e.gpt_requests[2]) == [url(1)]


async def test_deepseek_switches_to_vision_after_selection(tmp_path):
    call = {
        "id": "abc",
        "type": "function",
        "function": {"name": TOOL, "arguments": json.dumps({"image_ids": ["P1"]})},
    }
    e = setup(tmp_path, photo(4), ds=[{"tool_calls": [call]}, "这张图有问题"])
    reply = await e.router.handle(ask("这个怎么看"))
    assert reply == "这张图有问题"
    first, second = e.ds_requests
    assert TOOL in [t["function"]["name"] for t in first["tools"]]
    assert "base64" not in str(first)
    assert second["model"] == e.settings.vision_model
    assert url(4) in str(second["messages"])
    assert TOOL not in [t["function"]["name"] for t in second.get("tools", [])]


async def test_partial_failure_only_includes_the_successful_image(tmp_path):
    e = setup(tmp_path, photo(1), photo(2), replies=[get("P1", "P2"), _completed_sse("看到了")])
    original = e.router.chat.media.prepare

    async def partial(scope, refs):
        if any(ref.file_id == "1" for ref in refs):
            raise MediaUnavailable("failed")
        return await original(scope, refs)

    e.router.chat.media.prepare = partial
    reply = await e.router.handle(ask("看看这几张图"))
    assert not images(e.gpt_requests[0]) and images(e.gpt_requests[1]) == [url(2)]
    assert "未能读取" in reply


@pytest.mark.parametrize(
    "params",
    [
        {"image_ids": []},
        {"image_ids": "P1"},
        {"image_ids": ["P1", "P1"]},
        {"image_ids": ["P0"]},
        {"image_ids": ["P1", "P9"]},
        {"image_ids": ["P1"], "group": 102},
        {"image_ids": ["../other"]},
        {"image_ids": ["https://example.com/file"]},
        {"image_ids": ["P1", "P2", "P3", "P4", "P5"]},
    ],
)
async def test_bad_tool_arguments_never_download(tmp_path, params):
    e = setup(
        tmp_path,
        photo(1, count=5),
        replies=[_completed_sse(tool_calls=[("bad", TOOL, params)]), _completed_sse("请引用")],
    )
    await e.router.handle(ask("帮忙分析下"))
    assert len(e.gpt_requests) == 2
    assert not images(e.gpt_requests[-1]) and TOOL in offered(e.gpt_requests[-1])
    assert "编号无效" in str(e.gpt_requests[-1])
    assert not e.router.chat.media.calls


async def test_at_most_one_read_and_metrics_have_counts_only(tmp_path):
    e = setup(
        tmp_path,
        photo(1, count=3),
        replies=[
            _completed_sse(
                tool_calls=[("a", TOOL, {"image_ids": ["P3", "P1"]}), ("b", TOOL, {"image_ids": ["P2"]})]
            ),
            _completed_sse("对比结果"),
        ],
    )
    draft = await e.router._chat_turn(ask("怎么看"), text="怎么看", defer_commit=True)
    assert draft.answer == "对比结果"
    assert images(e.gpt_requests[-1]) == [url(1), url(3)]
    assert [m["call_id"] for m in e.gpt_requests[-1]["input"] if m["type"] == "function_call_output"] == [
        "a",
        "b",
    ]
    stats = draft.metrics["group_images"]
    assert stats["calls"] == 1 and stats["sent"] == 2 and stats["cache_hits"] == 0
    assert stats["elapsed_ms"] >= 0 and "private" not in str(stats) and "小明" not in str(stats)
    assert "base64" not in str(stats)


async def test_ambiguous_speakers_clarify_or_skip_without_downloading(tmp_path):
    e = setup(
        tmp_path,
        photo(1, 202),
        photo(2, 203, name="小青"),
        replies=[_completed_sse("你指的是哪张？"), _completed_sse("SKIP")],
    )
    answer = await e.router.handle(ask("刚才那张图呢"))
    assert "哪张" in answer and len(e.gpt_requests) == 1
    assert "view_images" in offered(e.gpt_requests[0])
    assert all(pid in str(e.gpt_requests[0]["input"]) for pid in ("P1", "P2"))
    assert not images(e.gpt_requests[0])
    e.router.autoreply.set_enabled(101, True)
    assert await e.router.handle(ask("那张截图是什么", mid=91, addressed=False)) is None
    assert len(e.gpt_requests) == 2 and not e.router.chat.media.calls
    assert "view_images" not in offered(e.gpt_requests[1])


async def test_other_member_explicit_at_overrides_mine_and_does_not_leave_cache_on_reset(tmp_path):
    e = setup(tmp_path, photo(1), photo(2, 202), replies=[get("P2"), _completed_sse("已查看")])
    await e.router.handle(ask("看他那张图", mentioned_user_ids=(202,)))
    assert not images(e.gpt_requests[0]) and images(e.gpt_requests[-1]) == [url(2)]
    saved = read_history(e.db, GROUP)
    assert saved[0]["image_sources"][0]["speaker_id"] == 202
    await e.router.chat.clear_member(GROUP, 202)
    assert not any(row.get("image_ids") or row.get("image_sources") for row in read_history(e.db, GROUP))


async def test_no_unrequested_images_when_topic_has_changed(tmp_path):
    e = setup(
        tmp_path,
        photo(1),
        dict(
            message_id="2",
            speaker_id=201,
            speaker_name="小明",
            text="换个话题，周末聚餐",
            time=time.time(),
            role="user",
        ),
    )
    await e.router.handle(ask("去哪里吃"))
    assert {"view_images", "list_images"} <= set(offered(e.gpt_requests[0]))
    assert not images(e.gpt_requests[0])
    assert not e.router.chat.media.calls


async def test_cached_turn_outside_qq_window_not_used_for_recent_request(tmp_path):
    e = setup(tmp_path, replies=[_completed_sse("旧图"), _completed_sse("没看到图")])
    await e.router.handle(ask("这是旧图", 1, attachments=(MediaRef("image", "1"),)))
    e.router.group_history.fetch.return_value = context(
        *(
            dict(
                message_id=str(i),
                role="user",
                speaker_id=201,
                speaker_name="小明",
                text="新话题",
                time=time.time(),
            )
            for i in range(2, 42)
        )
    )
    await e.router.handle(ask("刚才那张图片"))
    assert len(e.gpt_requests) == 1 or not images(e.gpt_requests[1])


@pytest.mark.parametrize("case", ["revoked", "disabled", "reset", "blocked"])
async def test_access_rechecked_after_loading_before_sending_pixels(tmp_path, case):
    e = setup(tmp_path, photo(2, 202), replies=[get("P1"), _completed_sse("不应读到")])
    original = e.router.chat.media.prepare

    async def delayed(scope, refs):
        part = await original(scope, refs)
        if case == "revoked":
            e.db.set_state("access", "groups", [102])
        elif case == "disabled":
            e.db.set_state("features", "multimodal", False)
        elif case == "blocked":
            e.router.blacklist.add(202, 101)
        else:
            e.db.set_state("group_member_reset", f"{scope.key}:202", {"at": time.time()})
        return part

    e.router.chat.media.prepare = delayed
    await e.router.handle(ask("这怎么回事"))
    assert len(e.gpt_requests) == 1 and not images(e.gpt_requests[0])
    assert not read_history(e.db, GROUP)


@pytest.mark.parametrize("source", ["wrong_group", "wrong_sender", "wrong_mid", "valid", "neronet"])
async def test_expired_cdn_refresh_validates_exact_original(tmp_path, source):
    e = setup(tmp_path, photo(2, 202), replies=[get("P1"), _completed_sse("已处理")])
    e.settings.qq_protocol_backend = "neronet"
    data = message(
        2,
        group_id=101,
        user_id=202,
        message=[{"type": "image", "data": {"file": "2", "url": "https://gchat.qpic.cn/new"}}],
    )
    if source == "wrong_group":
        data["group_id"] = 102
    elif source == "wrong_sender":
        data["sender"]["user_id"] = 204
    elif source == "wrong_mid":
        data["message_id"] = 5
    qq = SimpleNamespace(call=AsyncMock(return_value=data))
    e.router.chat.media.napcat = qq
    original = e.router.chat.media.prepare

    async def expired(scope, refs):
        if refs[0].url.endswith("private") or (source == "neronet" and refs[0].url):
            raise MediaUnavailable("过期")
        return await original(scope, refs)

    e.router.chat.media.prepare = expired
    reply = await e.router.handle(ask("看下这张图"))
    qq.call.assert_awaited_once_with("get_msg", {"message_id": "2"})
    if source in {"valid", "neronet"}:
        assert not images(e.gpt_requests[0]) and images(e.gpt_requests[1]) == [url(2)]
        assert bool(e.router.chat.media.calls[0][1][0].url) == (source == "valid")
    else:
        assert "未能读取" in reply
        assert not e.router.chat.media.calls and not any(map(images, e.gpt_requests))


@pytest.mark.parametrize("guard", ["sticker", "vision", "multimodal", "reset", "bot", "blacklist", "map"])
async def test_candidates_filtered_before_first_model_call(tmp_path, guard):
    e = setup(tmp_path, photo(2, 202, sticker=guard == "sticker"))
    if guard == "vision":
        e.settings.vision_enabled = False
    if guard == "multimodal":
        e.db.set_state("features", "multimodal", False)
    if guard == "reset":
        e.db.set_state("group_context_reset", GROUP.key, {"at": time.time()})
    if guard == "bot":
        e.router.chat.profiles.is_bot = lambda gid, uid: uid == 202
    if guard == "blacklist":
        e.router.blacklist.add(202, 101)
    await e.router.handle(ask("比赛图三的比分是多少" if guard == "map" else "怎么看"))
    # Map language must not upload an unrelated image or suppress model tools.
    assert "get_group_images" not in offered(e.gpt_requests[0])
    assert (TOOL in offered(e.gpt_requests[0])) is (guard == "map")
    assert not images(e.gpt_requests[0])
    assert not e.router.chat.media.calls


async def test_ambiguous_request_on_non_builtin_provider(tmp_path):
    call = {
        "id": "abc",
        "type": "function",
        "function": {"name": TOOL, "arguments": json.dumps({"image_ids": ["P1"]})},
    }
    e = setup(tmp_path, photo(4), ds=[{"tool_calls": [call]}, "看到了"])
    e.router.chat.search = SimpleNamespace(configured=False)
    await e.router.handle(ask("咋回事"))
    first, second = e.ds_requests
    assert TOOL in [t["function"]["name"] for t in first["tools"]]
    assert second["model"] == e.settings.vision_model
    assert url(4) in str(second["messages"]) and not second.get("tools")


@pytest.mark.parametrize("own", [True, False])
async def test_bare_at_keeps_both_own_and_others_images_available(tmp_path, own):
    e = setup(tmp_path, photo(1, author=201 if own else 202), replies=[get("P1"), _completed_sse("已回答")])
    answer = await e.router.handle(ask("", explicit_at=True))
    assert answer == "已回答"
    before, after = e.gpt_requests
    assert TOOL in offered(before) and not images(before)
    assert images(after) == [url(1)]


async def test_hybrid_qwen_only_judges_redacted_text(tmp_path):
    from test_hybrid import attach, reply

    seen = []

    async def handler(request):
        seen.append(request.content.decode())
        return reply("REPLY")

    e = setup(tmp_path, photo(1), replies=[get("P1"), _completed_sse("看到了")])
    aux = attach(e.settings, e.db, handler, e.router.hybrid)
    e.router.autoreply.set_enabled(101, True)
    try:
        assert await e.router.handle(ask("这个怎么办", addressed=False)) == "看到了"
    finally:
        await aux.close()
    assert len(seen) == 1
    for banned in ("base64", "private", "gchat.qpic.cn", TOOL, "image_url", "小明"):
        assert banned not in seen[0]
    assert not images(e.gpt_requests[0]) and images(e.gpt_requests[1]) == [url(1)]


async def test_group_stats_and_cleanup(tmp_path):
    from packages.core.admin_workspace import WorkspaceStore

    e = setup(
        tmp_path, photo(2), replies=[get("P1"), _completed_sse("已看到"), get("P1"), _completed_sse("继续看")]
    )
    workspace = WorkspaceStore(e.settings, e.db)
    await e.router.handle(ask("你看呢"))
    await e.router.handle(ask("看一下这张图", 91))
    counters = workspace.group(101)["group_image_stats"]
    assert counters["calls"] == counters["successes"] == 2 and counters["cache_hits"] == 1
    assert counters["sent"] == counters["requested"] == counters["batches"] == 2
    assert all(type(n) is int for n in counters.values())
    assert not workspace.group(102)["group_image_stats"]
    e.router.set_group_access(101, False)
    assert not e.db.get_state("group_image_stats", GROUP.key)


async def test_irrelevant_general_question_does_not_upload_a_photo(tmp_path):
    e = setup(tmp_path, photo(1))
    await e.router.handle(ask("Python 里面一般怎么压缩图片？"))
    assert len(e.gpt_requests) == 1
    assert not images(e.gpt_requests[0]) and not e.router.chat.media.calls


async def test_cached_image_not_confused_with_other_member_during_late_confirm(tmp_path):
    e = setup(tmp_path, photo(1, 202), replies=[get("P1"), _completed_sse("看过了")])
    draft = await e.router._chat_turn(ask("看这张图"), text="看这张图", defer_commit=True)
    assert not images(e.gpt_requests[0]) and images(e.gpt_requests[-1]) == [url(1)]
    await e.router.chat.clear_member(GROUP, 202)
    await e.router.chat._save(draft)
    saved = read_history(e.db, GROUP)
    assert not saved[0].get("image_sources") and not saved[0].get("image_ids")


async def test_followup_after_image_discussion_still_offers_same_picture(tmp_path):
    e = setup(
        tmp_path,
        photo(1),
        replies=[get("P1"), _completed_sse("看到报错了"), get("P1"), _completed_sse("检查配置")],
    )
    await e.router.handle(ask("看这张图", 3))
    original = e.router.group_history.fetch.return_value.recent_images[0]
    e.router.group_history.fetch.return_value = context(
        original,
        dict(message_id="3", role="user", speaker_id=201, text="看这张图", time=time.time()),
        dict(message_id="4", role="assistant", speaker_id=800, text="看到报错了", time=time.time()),
    )
    await e.router.handle(ask("这个怎么办"))
    assert [images(p) for p in e.gpt_requests] == [[], [url(1)], [], [url(1)]]
    assert len(e.router.chat.media.calls) == 1


async def test_no_substitution_if_named_member_has_no_eligible_picture(tmp_path):
    e = setup(tmp_path, photo(1), photo(2, 202, sticker=True), replies=[_completed_sse("没有她的截图")])
    result = await e.router.handle(ask("帮我看看小红刚发的截图"))
    assert result == "没有她的截图" and not e.router.chat.media.calls
    assert len(e.gpt_requests) == 1 and not images(e.gpt_requests[0]) and TOOL in offered(e.gpt_requests[0])


async def test_fresh_reply_link_and_direct_picture_win_over_ambient(tmp_path):
    from test_image_context_chat import RecordingResolver

    e = setup(tmp_path, photo(1))
    e.router.message_images = RecordingResolver(refs=(MediaRef("image", "3"),), context="另一条图片")
    await e.router.handle(ask("对比这两张", attachments=(MediaRef("image", "2"),), reply_message_id=5))
    assert len(e.gpt_requests) == 1 and TOOL in offered(e.gpt_requests[0])
    assert images(e.gpt_requests[0]) == [url(2), url(3)]


async def test_real_neronet_get_image_bytes_after_url_expiry(tmp_path):
    from packages.core.media import MediaDownloadUnavailable, MediaService

    e = setup(tmp_path, photo(2, 202), replies=[get("P1"), _completed_sse("已处理")])
    e.settings.qq_protocol_backend = "neronet"
    raw = message(
        2, group_id=101, user_id=202, message=[{"type": "image", "data": {"file_id": "file42.png"}}]
    )
    qq = SimpleNamespace(call=AsyncMock(side_effect=[raw, {"file": "base64://" + url(2).split(",", 1)[1]}]))
    media = MediaService(e.settings, napcat=qq)
    media._fetch = AsyncMock(side_effect=MediaDownloadUnavailable("过期"))
    e.router.chat.media = media
    await e.router.handle(ask("看看截图"))
    assert [c.args for c in qq.call.await_args_list] == [
        ("get_msg", {"message_id": "2"}),
        ("get_image", {"file": "file42.png"}),
    ]
    assert not images(e.gpt_requests[0]) and images(e.gpt_requests[1]) == [url(2)]


async def test_missing_history_page_cannot_resurrect_an_unrelated_old_picture(tmp_path):
    e = setup(tmp_path, replies=[_completed_sse("已看到"), _completed_sse("没看到近期的图")])
    await e.router.handle(ask("请看图", 1, attachments=(MediaRef("image", "1"),)))
    e.router.group_history.fetch.return_value = GroupContext(GROUP.key, note="历史不可用", as_of=time.time())
    reply = await e.router.handle(ask("刚才的图呢"))
    assert "没看到近期的图" in reply and len(e.gpt_requests) == 2
    assert not images(e.gpt_requests[-1]) and len(e.router.chat.media.calls) == 1


async def test_author_checks_are_bounded_by_selected_senders(tmp_path, monkeypatch):
    from unittest.mock import Mock

    e = setup(tmp_path, *(photo(i, author=300 + i, name=f"成员{i}") for i in range(1, 41)))
    check = Mock(wraps=e.router.chat.profiles.is_bot)
    monkeypatch.setattr(e.router.chat.profiles, "is_bot", check)
    await e.router.handle(ask("你好"))
    assert check.call_count == 0 and not e.router.chat.media.calls
