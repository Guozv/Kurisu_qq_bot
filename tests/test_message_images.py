"""Quoted lookup stays scoped; shared forwards are bounded, untrusted input."""
from types import SimpleNamespace
import json

import httpx
import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment

from packages.core.chat import ConversationScope
from packages.core.media import MediaRef, MediaUnavailable
from packages.core.message_images import MessageImageResolver, extract_message_links
from packages.core.napcat import SendRejected

IMAGE = {"type": "image", "data": {"file": "synthetic-image-id",
         "url": "https://gchat.qpic.cn/synthetic-image?secret=synthetic-temporary-token"}}
GROUP = ConversationScope(800, "group", 100)
PRIVATE = ConversationScope(800, "private", 900)


def quoted(**changes):
    return {"message_id": 123, "self_id": 800, "message_type": "group", "group_id": 100,
            "user_id": 901, "sender": {"user_id": 901, "nickname": "甲"},
            "message": [{"type": "text", "data": {"text": "猫咪照片"}}, IMAGE], **changes}


class FakeNapCat:
    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    async def call(self, action, parameters):
        self.calls.append((action, parameters))
        value = self.replies.get(action)
        if isinstance(value, Exception):
            raise value
        return value


def resolver(api):
    return MessageImageResolver(SimpleNamespace(bot_qq=800, owner_qq=900, media_max_images=4), api)


def test_extract_typed_and_dictionary_links_with_adapter_reply_fallback():
    message = Message([MessageSegment.reply(-123), MessageSegment("forward", {"id": "opaque-forward-id"})])
    assert extract_message_links(message) == ("-123", ("opaque-forward-id",))
    assert extract_message_links(message, SimpleNamespace(message_id=456)) == ("456", ("opaque-forward-id",))
    assert extract_message_links("[CQ:reply,id=-123][CQ:forward,id=opaque-forward-id]") == (
        "-123", ("opaque-forward-id",))


def test_invalid_identifiers_and_unbounded_forward_lists_are_not_extracted():
    message = [{"type": "reply", "data": {"id": True}},
               {"type": "forward", "data": {"id": "https://malicious.example/secrets"}}]
    message += [{"type": "forward", "data": {"id": str(index)}} for index in range(20)]
    reply_id, ids = extract_message_links(message)
    assert reply_id is None and len(ids) == 5


async def test_same_group_quote_collects_images_and_preserves_original_speaker():
    api = FakeNapCat({"get_msg": quoted()})
    result = await resolver(api).resolve(GROUP, 902, reply_message_id=123)
    assert result.refs == (MediaRef("image", IMAGE["data"]["file"], IMAGE["data"]["url"]),)
    assert '"speaker_id": 901' in result.context and "猫咪照片" in result.context
    assert "synthetic-temporary-token" not in result.context
    assert "猫咪照片" not in repr(result) and "synthetic-temporary-token" not in repr(result)
    assert api.calls == [("get_msg", {"message_id": "123"})]


async def test_group_market_face_quote_keeps_its_source_and_only_one_number():
    face = {"type": "mface", "data": {"file": "synthetic-image-id", "url": IMAGE["data"]["url"],
                                      "key": "secret-market-key", "summary": "[动画表情]"}}
    api = FakeNapCat({"get_msg": quoted(message=[face, IMAGE])})
    result = await resolver(api).resolve(GROUP, 902, reply_message_id=123)
    assert len(result.refs) == 1 and result.refs[0].sticker_hint
    record, = json.loads(result.context)["shared_message_context"]
    assert record["speaker_id"] == 901 and record["image_numbers"] == [1]
    assert "secret-market-key" not in result.context and "synthetic-temporary-token" not in result.context


@pytest.mark.parametrize("changes", [
    {"group_id": 200}, {"self_id": 801}, {"message_type": "private"}, {"group_id": None},
    {"message_id": 456}, {"message_id": True},
])
async def test_quote_from_another_scope_or_message_never_reaches_media(changes):
    result = await resolver(FakeNapCat({"get_msg": quoted(**changes)})).resolve(
        GROUP, 901, reply_message_id=123)
    assert result.refs == () and result.context == "" and result.notes


async def test_owner_private_quote_is_bound_to_incoming_sender():
    message = quoted(message_type="private", group_id=None, user_id=900, sender={"user_id": 900})
    result = await resolver(FakeNapCat({"get_msg": message})).resolve(PRIVATE, 900, reply_message_id=123)
    assert len(result.refs) == 1
    message["sender"]["user_id"] = 999
    result = await resolver(FakeNapCat({"get_msg": message})).resolve(PRIVATE, 900, reply_message_id=123)
    assert not result.refs


async def test_bot_authored_private_quote_requires_scoped_peer_confirmation():
    message = quoted(message_type="private", user_id=800, sender={"user_id": 800})
    api = FakeNapCat({"get_msg": message, "get_friend_msg_history": {"messages": [message]}})
    result = await resolver(api).resolve(PRIVATE, 900, reply_message_id=123)
    assert len(result.refs) == 1
    assert api.calls[-1] == ("get_friend_msg_history", {"user_id": 900, "count": 20, "parse_mult_msg": False})
    api = FakeNapCat({"get_msg": message, "get_friend_msg_history": {"messages": []}})
    assert not (await resolver(api).resolve(PRIVATE, 900, reply_message_id=123)).refs


async def test_explicit_wrong_private_peer_does_not_trigger_history_fallback():
    message = quoted(message_type="private", user_id=800, sender={"user_id": 800}, target_id=999)
    api = FakeNapCat({"get_msg": message})
    assert not (await resolver(api).resolve(PRIVATE, 900, reply_message_id=123)).refs
    assert len(api.calls) == 1


@pytest.mark.parametrize("scope,user", [(ConversationScope(801, "group", 100), 901), (PRIVATE, 901),
                                       (ConversationScope(800, "private", 901), 901)])
async def test_invalid_owner_or_bot_scope_fails_before_any_lookup(scope, user):
    api = FakeNapCat({})
    with pytest.raises(MediaUnavailable):
        await resolver(api).resolve(scope, user, reply_message_id=123)
    assert not api.calls


async def test_forwarded_nodes_use_shared_content_and_never_follow_node_message_ids():
    nodes = [quoted(group_id=284840486, message_id=555),
             {"type": "node", "data": {"id": 999, "user_id": 902, "nickname": "乙",
                                        "content": [{"type": "text", "data": {"text": "转发记录说明"}}, IMAGE]}}]
    api = FakeNapCat({"get_forward_msg": {"messages": nodes}})
    result = await resolver(api).resolve(GROUP, 903, forward_ids=("shared-resource",))
    assert len(result.refs) == 1
    assert "转发记录说明" in result.context and '"speaker_id": 902' in result.context
    assert "284840486" not in result.context
    assert api.calls == [("get_forward_msg", {"message_id": "shared-resource"})]


async def test_nested_forward_is_bounded_and_repeated_resources_are_not_fetched_again():
    node = quoted(message=[IMAGE, {"type": "forward", "data": {"id": "loop"}}])
    api = FakeNapCat({"get_forward_msg": {"messages": [node]}})
    result = await resolver(api).resolve(GROUP, 901, forward_ids=("loop", "loop"))
    assert len(result.refs) == 1 and len(api.calls) == 1


async def test_inline_nested_nodes_and_forward_content_can_contain_images():
    nodes = [{"type": "node", "data": {"user_id": 901, "content": [
        {"type": "node", "data": {"user_id": 902, "message": [IMAGE]}},
        {"type": "forward", "data": {"content": [quoted()]}},
    ]}}]
    result = await resolver(FakeNapCat({"get_forward_msg": {"messages": nodes}})).resolve(
        GROUP, 901, forward_ids=("resource",))
    assert len(result.refs) == 1


async def test_nested_image_keeps_child_speaker_instead_of_outer_forward_author():
    nodes = [{"type": "node", "data": {"user_id": 901, "content": [
        {"type": "text", "data": {"text": "外层说明"}},
        {"type": "node", "data": {"user_id": 902, "message": [IMAGE]}},
    ]}}]
    result = await resolver(FakeNapCat({"get_forward_msg": {"messages": nodes}})).resolve(
        GROUP, 901, forward_ids=("resource",))
    records = json.loads(result.context)["shared_message_context"]
    assert next(record for record in records if record["speaker_id"] == 902)["image_numbers"] == [1]
    assert next(record for record in records if record["speaker_id"] == 901)["image_numbers"] == []


async def test_forward_node_count_image_count_and_context_are_bounded():
    nodes = [quoted(message=[{"type": "image", "data": {"file": f"image-{index}"}},
                             {"type": "text", "data": {"text": "a" * 1000}}]) for index in range(100)]
    result = await resolver(FakeNapCat({"get_forward_msg": {"messages": nodes}})).resolve(
        GROUP, 901, forward_ids=("resource",))
    assert len(result.refs) == 4 and len(result.context) < 4000


@pytest.mark.parametrize("error", [SendRejected("synthetic sensitive body"), ValueError("synthetic sensitive body"),
                                   httpx.ConnectError("synthetic sensitive body")])
async def test_lookup_failures_have_fixed_notes_without_raw_error(error):
    result = await resolver(FakeNapCat({"get_msg": error})).resolve(GROUP, 901, reply_message_id=123)
    assert not result.refs and result.notes
    assert "synthetic sensitive body" not in repr(result)


async def test_no_reply_or_forward_never_reads_qq_history():
    api = FakeNapCat({})
    result = await resolver(api).resolve(GROUP, 901)
    assert not result.refs and result.context == "" and not result.notes and not api.calls


async def test_group_plain_text_quote_can_refer_to_a_late_item_even_outside_recent_history():
    text = "第一项是树屋。" + "路程说明。" * 80 + "最后一项是天文馆。"
    data = quoted(message=[{"type":"text","data":{"text":text}}])
    result = await resolver(FakeNapCat({"get_msg":data})).resolve(GROUP, 902, reply_message_id=123)
    ref, = json.loads(result.context)["shared_message_context"]
    assert ref["text"] == text and result.plain_quote == text
    assert ref["speaker_id"] == 901 and not result.refs


async def test_forwarded_card_context_fits_history_without_cutting_urls_or_losing_authors():
    urls = ["https://example.org/article/" + str(i) + "a" * 300 for i in range(8)]
    nodes = [quoted(user_id=901 + i, sender={"user_id":901 + i,"nickname":f"成员{i}"}, message=[{
        "type":"json","data":{"data":json.dumps({"app":"com.tencent.structmsg","meta":{"news":{
            "jumpUrl":url,"title":"新闻标题" * 30,"desc":"摘要文字" * 60,
        }}})},
    }]) for i,url in enumerate(urls)]
    result = await resolver(FakeNapCat({"get_forward_msg":{"messages":nodes}})).resolve(GROUP,902,forward_ids=("cards",))
    assert len(result.context) <= 3000
    records = json.loads(result.context)["shared_message_context"]
    assert [record["speaker_id"] for record in records] == list(range(901,909))
    assert any(url in result.context for url in urls)
    assert any("未展开" in record["text"] for record in records)
    for record in records:
        if "https://" in record["text"]:
            assert any(url in record["text"] for url in urls)


@pytest.mark.parametrize("header", [
    "教务查询 · 成绩", "教务查询 · 学分", "教务查询 · 个人课表", "教务查询 · 考试安排",
    "教务查询 · 教务通知", "【变化巡查 #a1b2c3d4e5】", "【定时汇总 #a1b2c3d4e5】", "【定时提醒 #a1b2c3d4e5】"
])
async def test_sensitive_owner_quoted_result_omitted_before_model_context(header):
    from packages.core.message_images import plain_quote_text

    text = [MessageSegment.text(header[:2]), MessageSegment.text(header[2:] + "\n敏感内容")]
    assert not plain_quote_text(text)
    message = quoted(message_type="private", user_id=800, sender={"user_id": 800}, target_id=900, message=text)
    result = await resolver(FakeNapCat({"get_msg": message})).resolve(PRIVATE, 900, reply_message_id=123)
    assert not result.context and not result.plain_quote and not result.refs and result.notes


async def test_nested_forward_omits_entire_private_report_including_unlabelled_rows():
    nodes = [
        quoted(message=[IMAGE, MessageSegment.text("上一节点")]),
        {"type":"node", "data":{"content":[{"type":"forward","data":{"content":[
            quoted(message=[MessageSegment.text("教务查询 · 成绩\n课程和成绩")]),
            quoted(message=[MessageSegment.text("后续课程")]),
        ]}}]}},
    ]
    result = await resolver(FakeNapCat({"get_forward_msg":{"messages": nodes}})).resolve(
        GROUP, 901, forward_ids=("thread",))
    assert not result.refs and not result.context and not result.plain_quote and result.notes
