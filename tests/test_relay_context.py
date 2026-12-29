"""Only already-selected screenshots can borrow temporary, anonymous QQ history."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from packages.core.config import Settings
from packages.core.relay_capture import RelayCapture
from packages.core.relay_context import related


def seg(kind, **data):
    return {"type": kind, "data": data}


def row(mid, text="", *, uid=201, reply=None, parts=None, **changes):
    message = parts if parts is not None else [seg("text", text=text)]
    if reply is not None:
        message = [seg("reply", id=str(reply)), *message]
    return (
        dict(
            self_id=800,
            group_id=100,
            message_type="group",
            message_id=mid,
            message=message,
            time=1000 + mid - 10,
            user_id=uid,
            sender=dict(user_id=uid, nickname="队友小白"),
        )
        | changes
    )


def anchor(**changes):
    return row(10, uid=200, parts=[seg("image", file="x.png")], **changes)


@pytest.fixture
def ctx(tmp_path):
    app = SimpleNamespace(
        settings=Settings(
            _env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=801, qq_protocol_backend="neronet"
        ),
        blacklist=Mock(),
    )
    app.blacklist.blocked.side_effect = lambda gid, uid, **kw: uid == 202
    cap = RelayCapture(app, Mock(), lambda gid: {"gid": "100", "enabled": True, "rev": 1})
    cap.napcat.call = AsyncMock()
    item = dict(
        uid="200",
        gid="100",
        mid="10",
        name="发图人",
        kind="image",
        at=1000,
        nodes=[dict(images=["x"], text="", speaker="200")],
    )
    return cap, item


async def test_related_only_verified_chain_and_caption_without_persistence(ctx):
    cap, item = ctx
    cap.napcat.call.side_effect = [
        {
            "messages": [
                row(7, "今晚吃饭吗"),
                row(8, "另一个话题", uid=200),
                row(9, "看看这张截图", uid=200),
                anchor(),
            ]
        },
        {
            "messages": [
                anchor(),
                row(11, "发图人这个太好笑了", reply=10),
                row(12, "队友小白也这么说", uid=200, reply=11),
                row(13, "明天一起吃饭吧"),
                row(14, "另外问一下", reply=10),
            ]
        },
    ]
    assert await related(cap, item, lambda: True) == dict(
        author="群友 A",
        before=[dict(mid="9", speaker="群友 A", text="看看这张截图")],
        after=[
            dict(mid="11", speaker="群友 B", text="某群友这个太好笑了"),
            dict(mid="12", speaker="群友 A", text="某群友也这么说"),
        ],
    )
    assert not cap.cache.mock_calls
    assert [call.args[1]["reverse_order"] for call in cap.napcat.call.await_args_list] == [True, False]
    assert all(
        call.args[0] == "get_group_msg_history"
        and call.args[1]["group_id"] == "100"
        and call.args[1]["message_id"] == 10
        for call in cap.napcat.call.await_args_list
    )


async def test_napcat_fallback_requires_actual_anchor(ctx):
    cap, item = ctx
    cap.settings.qq_protocol_backend = "napcat"
    cap.napcat.call.side_effect = [
        TimeoutError(),
        {"messages": []},
        {
            "messages": [
                row(8, "谁看过这个比赛"),
                row(9, "看过了", reply=8),
                anchor(reply=9),
                row(11, "右上角写错比分了", reply=10),
            ]
        },
    ]
    result = await related(cap, item, lambda: True)
    assert [entry["mid"] for entry in result["before"]] == ["8", "9"]
    assert result["after"][0]["mid"] == "11"
    assert cap.napcat.call.await_args_list[0].args[1]["message_seq"] == "10"
    assert "message_seq" not in cap.napcat.call.await_args.args[1]


@pytest.mark.parametrize(
    "bad",
    [
        None,
        anchor(group_id=999),
        anchor(self_id=801),
        anchor(time=1005),
        anchor(message_type="private"),
        row(10, "同号但没有图", uid=200),
        row(10, parts=[seg("image", file="x.png")]),
    ],
)
async def test_unverified_anchor_never_exports_context(ctx, bad):
    cap, item = ctx
    cap.napcat.call.return_value = {"messages": [bad, row(11, "回复了", reply=10)]}
    assert await related(cap, item, lambda: True) is None


async def test_privacy_blacklist_commands_and_unrelated_messages_are_not_read_out(ctx):
    cap, item = ctx
    cap.napcat.call.return_value = {
        "messages": [
            row(9, "今晚吃什么", uid=200),
            anchor(),
            row(11, "明天去打球", uid=200),
            row(12, "机器人", uid=800, reply=10),
            row(13, "被屏蔽", uid=202, reply=10),
            row(14, "https://example.org/", reply=10),
            row(15, "#help", reply=10),
            row(16, "验证码1234", reply=10),
            row(17, parts=[seg("forward", id="opaque")], reply=10),
            row(18, "跨群", group_id=200, reply=10),
            row(19, "其他消息的回复", reply=11),
            row(20, "冒用身份", sender={"user_id": 300}, reply=10),
            row(21, "过期", time=1201, reply=10),
            row(22, "试图私聊", reply=10),
        ]
    }
    assert await related(cap, item, lambda: True) is None
    assert not cap.cache.mock_calls


async def test_no_access_before_selection_or_after_revocation(ctx):
    cap, item = ctx
    assert await related(cap, item, lambda: False) is None
    assert await related(cap, item | {"kind": "forward"}, lambda: True) is None
    assert await related(cap, item | {"excluded": True}, lambda: True) is None
    cap.napcat.call.assert_not_awaited()
    cap.napcat.call.return_value = {"messages": [anchor(), row(11, "确实", reply=10)]}
    assert await related(cap, item, lambda: cap.napcat.call.await_count == 0) is None
    assert cap.napcat.call.await_count == 1


async def test_related_followup_needs_matching_topic_and_image_reference(ctx):
    cap, item = ctx
    cap.napcat.call.return_value = {
        "messages": [
            anchor(),
            row(11, "这张图右上角比分错了", uid=200),
            row(12, "截图右上角比分确实反了"),
            row(13, "另一张图是篮球吗"),
        ]
    }
    result = await related(cap, item, lambda: True)
    assert [e["mid"] for e in result["after"]] == ["11", "12"]


async def test_nearby_explanation_needs_same_author_and_independent_topic_support(ctx):
    cap, item = ctx
    cap.napcat.call.return_value = {
        "messages": [
            row(9, "额度重置了吗", uid=203),
            anchor(),
            row(11, "昨天额度才用了一点就重置了", uid=200, time=1024),
            row(12, "这周连续重置三次", uid=204, reply=10, time=1108),
            row(13, "快登，明天又要重置", uid=204, time=1113),
            row(14, "另外一个群也重置了", time=1114),
        ]
    }
    context = await related(cap, item, lambda: True)
    assert not context["before"]
    assert [n["mid"] for n in context["after"]] == ["11", "12", "13"]
    assert [n["speaker"] for n in context["after"]] == ["群友 A", "群友 B", "群友 B"]
    cap.napcat.call.return_value = {
        "messages": [anchor(), row(11, "刚重置了", uid=200), row(12, "今天放假吗", reply=10)]
    }
    result = await related(cap, item, lambda: True)
    assert [n["mid"] for n in result["after"]] == ["12"]


@pytest.mark.parametrize("caption, accepted", [(" \n\u3000", True), ("带文字的现场消息", False)])
async def test_anchor_accepts_only_blank_padding_around_a_reply_image(ctx, caption, accepted):
    cap, item = ctx
    parts = [seg("text", text=" "), seg("reply", id="9"), seg("image", file="x.png"),
             seg("text", text=caption)]
    cap.napcat.call.return_value = {"messages": [
        row(9, "看看这个截图"), row(10, uid=200, parts=parts), row(11, "确实好笑", reply=10)
    ]}
    result = await related(cap, item, lambda: True)
    if accepted:
        assert [n["mid"] for n in result["before"]] == ["9"]
        assert [n["mid"] for n in result["after"]] == ["11"]
    else:
        assert result is None
