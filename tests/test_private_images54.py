"""Owner image lookups with the actual SQLite cache and Responses conversion. No live QQ or GPT."""

import base64
from contextlib import closing
from io import BytesIO
import json
import time
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from packages.core import agent_dialogue, agent_mode, site_reader
from packages.core.chat import ConversationScope
from packages.core.chatgpt_llm import _to_responses_input
from packages.core.media import MediaRef, PreparedMedia
from packages.core.message_images import ResolvedMessageImages
from packages.core.private_images import NAMES
from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_agent_runtime import call, fake, live as live, names, reply
from test_hub_tool import hub as hub, DAY

SCOPE = ConversationScope(800, "private", 900)


def image(n):
    data = BytesIO()
    Image.new("RGB", (2, 2), (n, 60, 150)).save(data, "PNG")
    url = "data:image/png;base64," + base64.b64encode(data.getvalue()).decode()
    return {"type": "image_url", "image_url": {"url": url}}


def pixels(model_call):
    _, items = _to_responses_input(model_call.args[0])
    return [
        part["image_url"]
        for item in items
        for part in item.get("content", ())
        if part["type"] == "input_image"
    ]


def urls(*indices):
    return [image(n)["image_url"]["url"] for n in indices]


def incoming(app, mid, text, *indices, quote=None):
    req = q(text, mid)
    if indices:
        req.attachments = tuple(MediaRef("image", f"opaque-private-{i}") for i in indices)
        app.router.chat.media.prepare = AsyncMock(
            return_value=PreparedMedia(images=tuple(image(i) for i in indices))
        )
    if quote:
        req.reply_message_id = quote
        app.router.message_images.resolve = AsyncMock(
            return_value=ResolvedMessageImages(notes=("引用暂不可用",))
        )
    return req


async def deliver(app, req):
    result = await app.route(req, AsyncMock(return_value={"message_id": 1000 + req.message_id}))
    assert result and result.state == "sent"
    return result


def metrics(app, mid):
    with closing(app.db.connect()) as c:
        row = c.execute("SELECT metrics FROM chat_deliveries WHERE incoming=?", (str(mid),)).fetchone()
    return json.loads(row[0])["private_images"]


def ordinary(app):
    with closing(app.db.connect()) as c:
        row = c.execute("SELECT messages FROM conversations WHERE scope=?", (SCOPE.key,)).fetchone()
    return json.loads(row[0]) if row else []


async def test_history_on_demand_actual_pixels_and_bot_reply_inherits_selection(live):
    model = fake(
        live,
        {"content": "夕阳的倒影"},
        {"content": "树林里"},
        reply(call("list_images", 1, author="owner", keyword="倒影", ordinal=2)),
        reply(call("view_images", 2, image_ids=["P2"])),
        {"content": "第二张中间是倒影"},
        reply(call("get_reply_context", 3, depth=3)),
        reply(call("view_images", 4, image_ids=["P2"])),
        {"content": "再检查了一下"},
    )
    await deliver(live, incoming(live, 1, "在江边", 1, 2))
    await deliver(live, incoming(live, 2, "森林", 3))
    await deliver(live, incoming(live, 3, "从前面挑张有倒影的"))
    await deliver(live, incoming(live, 4, "中间还有什么", quote=1003))
    a, b, c, d, e, f, g, h = model.await_args_list
    assert pixels(a) == urls(1, 2) and pixels(b) == urls(3)
    assert not (names(a) & NAMES) and NAMES <= names(c)
    assert not pixels(c) and not pixels(d)
    result = json.loads(d.args[0][-1]["content"])
    assert [r["image_id"] for r in result["images"]] == ["P2"]
    assert not pixels(f) and not pixels(g)
    assert pixels(e) == pixels(h) == urls(2)
    assert "M1" in str(e.args[0][-1]) and "第2张" in str(e.args[0][-1])
    context = json.loads(next(m["content"] for m in g.args[0] if m["role"] == "tool"))
    assert context["messages"][0]["image_ids"] == ["P2"]
    assert "第二张中间是倒影" not in str(ordinary(live))
    assert "opaque-private" not in str(model.await_args_list)
    assert metrics(live, 3)["model_calls"] == 3 and metrics(live, 4)["mode"] == "tool"


@pytest.mark.parametrize("mode", ["expired", "revoke", "reset", "reauthorize"])
async def test_authorized_private_image_only_and_recheck(live, mode):
    model = fake(
        live,
        reply(call("read_hub", 1, target="timetable", date=DAY)),
        {"content": "教务答案不应出现在历史中"},
        {"content": "纯图轮次私人答案"},
        reply(call("view_images", 2, image_ids=["P2"])),
        {"content": "继续核实"},
        {"content": "新的话题"},
    )
    await deliver(live, incoming(live, 11, "今天上课位置", 1))
    await deliver(live, incoming(live, 12, "", 2))
    await deliver(live, incoming(live, 13, "右下角有什么", quote=1012))
    assert not pixels(model.await_args_list[3])
    assert pixels(model.await_args_list[2]) == pixels(model.await_args_list[4]) == urls(2)
    assert not ordinary(live)
    saved = live.db.get_state(agent_dialogue.NS, SCOPE.key)
    assert len(live.dialogue.image_ids()) == 2
    assert "教务答案" not in str(saved) and "纯图轮次私人答案" not in str(saved)
    assert "base64" not in str(saved) and "数学分析" not in str(saved)
    assert saved[1]["question"] == "[图片]"
    if mode == "revoke":
        live.db.set_state(site_reader.NS, SCOPE.key, {})
    elif mode == "reauthorize":
        live.db.set_state(agent_mode.AUTONOMOUS_NS, SCOPE.key, dict(enabled=False, revision=2))
        live.db.set_state(agent_mode.AUTONOMOUS_NS, SCOPE.key, dict(enabled=True, revision=3))
    elif mode == "expired":
        for item in saved:
            item["at"] = time.time() - 86401
        live.db.set_state(agent_dialogue.NS, SCOPE.key, saved)
    else:
        await live.router.chat.clear(SCOPE)
    assert not live.dialogue.image_ids()
    assert not live.dialogue.has_image_reply(incoming(live, 14, "继续", quote=1012))
    await deliver(live, incoming(live, 15, "这张图是什么"))
    last = model.await_args_list[-1]
    assert not pixels(last) and not names(last) & NAMES


async def test_window_and_total_budget_allow_multiple_rounds(live):
    model = fake(
        live,
        {"content": "第一组"},
        {"content": "第二组"},
        reply(call("view_images", 1, image_ids=["P1", "P2", "P3", "P4"])),
        reply(call("view_images", 2, image_ids=["P5", "P6"])),
        reply(call("view_images", 3, image_ids=["P7", "P8"])),
        {"content": "对比结束"},
    )
    await deliver(live, incoming(live, 21, "第一组", 1, 2, 3, 4))
    await deliver(live, incoming(live, 22, "第二组", 5, 6, 7, 8))
    await deliver(live, incoming(live, 23, "请找出不同处"))
    first, second, third, last = model.await_args_list[-4:]
    assert not pixels(first)
    assert pixels(second) == urls(1, 2, 3, 4)
    assert pixels(third) == urls(3, 4, 5, 6)
    assert pixels(last) == urls(5, 6, 7, 8) and "view_images" not in names(last)
    stats = metrics(live, 23)
    assert stats["sent"] == stats["cache_hits"] == 8 and stats["calls"] == 3
    assert stats["extra_calls"] == 3
    assert "base64" not in str(stats) and "第一组" not in str(stats)


async def test_lower_limit_swap_back_and_unrelated_skip(live):
    live.settings.media_max_images = 1
    model = fake(
        live,
        {"content": "甲"},
        {"content": "乙"},
        {"content": "闲聊"},
        reply(call("view_images", 1, image_ids=["P1"])),
        reply(call("view_images", 2, image_ids=["P2"])),
        reply(call("view_images", 3, image_ids=["P1"])),
        {"content": "还是第一张"},
    )
    await deliver(live, incoming(live, 31, "甲", 1))
    await deliver(live, incoming(live, 32, "乙", 2))
    cache = live.router.chat.image_history
    cache.load = Mock(wraps=cache.load)
    await deliver(live, incoming(live, 33, "聊聊星空"))
    cache.load.assert_not_called()
    await deliver(live, incoming(live, 34, "比较一下", 3))
    assert [pixels(c) for c in model.await_args_list[-4:]] == [urls(3), urls(1), urls(2), urls(1)]
    assert "view_images" not in names(model.await_args_list[-1])


async def test_cache_expiry_disabled_and_wrong_scope_do_not_send_pixels(live):
    model = fake(
        live,
        {"content": "海边"},
        reply(call("view_images", 1, image_ids=["P1"])),
        {"content": "船"},
        reply(call("view_images", 2, image_ids=["P1"])),
        {"content": "已过期"},
        {"content": "关闭"},
    )
    await deliver(live, incoming(live, 51, "海边", 1))
    await deliver(live, incoming(live, 52, "图里有什么"))
    spoof = incoming(live, 53, "再看", quote=1052)
    spoof.user_id = 123
    assert not live.dialogue.has_image_reply(spoof)
    live.router.chat.image_history.clear(SCOPE)
    await deliver(live, incoming(live, 54, "这张图里还有什么"))
    live.db.set_state("features", "multimodal", False)
    await deliver(live, incoming(live, 55, "这张图里是什么"))
    assert not pixels(model.await_args_list[1]) and pixels(model.await_args_list[2]) == urls(1)
    assert not pixels(model.await_args_list[3]) and not pixels(model.await_args_list[4])
    assert metrics(live, 54)["failed"] == 1
    assert not names(model.await_args_list[5]) & NAMES and not pixels(model.await_args_list[5])


async def test_quoted_original_loaded_once_and_context_redacted(live):
    model = fake(live, {"content": "花"}, {"content": "红色"})
    await deliver(live, incoming(live, 61, "原图", 8))
    req = incoming(live, 62, "这朵是什么颜色", quote=61)
    raw = dict(
        source="quote",
        speaker_id=900,
        speaker_name="主人名字",
        image_numbers=[1],
        text="原图 https://example.org/pic?token=secret",
    )
    live.router.message_images.resolve = AsyncMock(
        return_value=ResolvedMessageImages(
            refs=(MediaRef("image", "opaque-private-8"),),
            context=json.dumps({"shared_message_context": [raw]}),
        )
    )
    await deliver(live, req)
    current = model.await_args_list[-1]
    assert pixels(current) == urls(8)
    assert not any(
        secret in str(current.args)
        for secret in ("speaker_id", "主人名字", "example.org", "opaque-private", "token=secret")
    )
    stats = metrics(live, 62)
    assert stats["requested"] == stats["sent"] == stats["quote"] == 1
    assert stats["cache_hits"] == 0


async def test_revoked_before_view_blocks_lookup_and_no_new_model_input(live):
    model = fake(live, reply(call("read_hub", 1, target="timetable", date=DAY)), {"content": "已核对"})
    await deliver(live, incoming(live, 71, "今天第一节课", 8))

    async def withdraw(*args, **kwargs):
        live.db.set_state(site_reader.NS, SCOPE.key, {})
        return reply(call("view_images", 2, image_ids=["P1"]))

    model.side_effect = withdraw
    cache = live.router.chat.image_history
    cache.load = Mock(wraps=cache.load)
    await live.router.handle(q("帮我挑一下", 72))
    cache.load.assert_not_called()
    assert model.await_count == 3 and not pixels(model.await_args)


async def test_forty_messages_bound_ordinary_and_private_image_references(live):
    model = fake(live, {"content": "原先回答"}, {"content": "当前回答"})
    await deliver(live, incoming(live, 81, "旧图", 1))
    at = time.time()
    live.db.set_state(
        agent_dialogue.NS,
        SCOPE.key,
        [
            dict(
                at=at + i,
                mids=[str(2000 + i)],
                incoming=str(100 + i),
                project=0,
                epoch=0,
                question=f"后续问题{i}",
                answer=f"后续答复{i}",
            )
            for i in range(20)
        ],
    )
    await deliver(live, incoming(live, 82, "再看刚才的图"))
    assert not names(model.await_args) & NAMES and not pixels(model.await_args)
    assert "旧图" not in str(model.await_args.args) and "后续问题0" in str(model.await_args.args)


async def test_unavailable_bot_quote_does_not_restore_plaintext_from_qq(live):
    model = fake(live, {"content": "请重新提供原图。"})
    req = incoming(live, 91, "这张图是谁", quote=1090)
    raw = dict(source="quote", speaker_id=800, text="此前已清除的私人答案", image_numbers=[])
    live.router.message_images.resolve = AsyncMock(
        return_value=ResolvedMessageImages(
            context=json.dumps({"shared_message_context": [raw]}, ensure_ascii=False),
        )
    )
    await deliver(live, req)
    assert "此前已清除" not in str(model.await_args) + str(ordinary(live))
    assert not pixels(model.await_args) and not names(model.await_args) & NAMES


async def test_short_followup_uses_last_choice_instead_of_newest_image(live):
    model = fake(
        live,
        {"content": "两张图"},
        reply(call("view_images", 1, image_ids=["P1"])),
        {"content": "第一张"},
        reply(call("view_images", 2, image_ids=["P1"])),
        {"content": "在右下角"},
        {"content": "无图回答"},
    )
    await deliver(live, incoming(live, 101, "在道路上", 3, 4))
    await deliver(live, incoming(live, 102, "仔细看第一张"))
    await deliver(live, incoming(live, 103, "右下角有什么"))
    await deliver(live, incoming(live, 104, "不用再看这张图"))
    assert not pixels(model.await_args_list[-3]) and "最近选图[\u0027P1\u0027]" in str(
        model.await_args_list[-3].args[0][0]["content"]
    )
    assert pixels(model.await_args_list[-2]) == urls(3)
    assert metrics(live, 103)["focus"] is True
    assert not pixels(model.await_args_list[-1]) and not metrics(live, 104)["focus"]


async def test_bot_receipt_is_only_a_hint_for_multi_image_or_unrelated_replies(live):
    model = fake(
        live,
        {"content": "这四张都在湖边。"},
        {"content": "星期三"},
        reply(call("list_images", 1, ordinal=2)),
        reply(call("view_images", 2, image_ids=["P2"])),
        {"content": "第二张有船"},
        {"content": "今天是星期三"},
        reply(call("view_images", 3, image_ids=["P2"])),
        {"content": "船上有两个人"},
    )
    await deliver(live, incoming(live, 111, "湖边", 1, 2, 3, 4))
    cache = live.router.chat.image_history
    cache.load = Mock(wraps=cache.load)
    await deliver(live, incoming(live, 112, "今天星期几", quote=1111))
    cache.load.assert_not_called()
    await deliver(live, incoming(live, 113, "看看第二张", quote=1111))
    assert cache.load.call_count == 1
    await deliver(live, incoming(live, 114, "今天星期几", quote=1113))
    assert cache.load.call_count == 1
    await deliver(live, incoming(live, 115, "右边有什么", quote=1113))
    assert [pixels(c) for c in model.await_args_list] == [
        urls(1, 2, 3, 4),
        [],
        [],
        [],
        urls(2),
        [],
        [],
        urls(2),
    ]
    listing = json.loads(model.await_args_list[3].args[0][-1]["content"])
    assert [r["image_id"] for r in listing["images"]] == ["P2"]
    assert listing["quoted"] == ["P1", "P2", "P3", "P4"]


async def test_responses_body_contains_owner_event_and_directory_before_selected_pixels(live, tmp_path):
    from test_gpt_chat_backend import _completed_sse, _make_gpt_client

    requests = []
    answers = iter(
        [
            _completed_sse("沿江的路。"),
            _completed_sse("山林。"),
            _completed_sse(tool_calls=[("see", "view_images", {"image_ids": ["P1"]})]),
            _completed_sse("左边有桥。"),
        ]
    )

    def post(req):
        requests.append(json.loads(req.content))
        return next(answers)

    client, _ = _make_gpt_client(tmp_path, post)
    live.router.chat.gpt_llm = client
    try:
        await deliver(live, incoming(live, 121, "", 1))
        await deliver(live, incoming(live, 122, "换个地方", 2))
        result = await deliver(live, incoming(live, 123, "左边呢", quote=1121))
        assert result.text == "左边有桥。"
    finally:
        await client.close()
    first, second, query, checked = requests

    def media(payload):
        return [
            part["image_url"]
            for msg in payload["input"]
            for part in msg.get("content", ())
            if part["type"] == "input_image"
        ]

    assert media(first) == urls(1) and media(second) == urls(2)
    assert "本条无文字" in str(first["input"]) and "请理解这张图片" not in str(first)
    assert "manage_ddl" not in str(first["tools"])
    assert media(query) == [] and media(checked) == urls(1)
    assert "M1" in query["instructions"] and "附图1=P1" in query["instructions"]
    assert "M3" in query["instructions"] and "附图1=P2" in query["instructions"]
    assert "本条引用M2" in query["instructions"] and "回复M1 看过P1" in query["instructions"]
    assert {"discover_tools", "read_tool", *NAMES} <= {tool["name"] for tool in query["tools"]}
    assert query["tool_choice"] == "auto" and "左边呢" in str(query["input"][-1])
    assert "opaque-private" not in str(requests) and "1121" not in str(query["input"])


async def test_quoting_a_previous_quote_is_not_a_direct_photo(live):
    model = fake(live, {"content": "海上"}, {"content": "收到"}, {"content": "继续"})
    await deliver(live, incoming(live, 131, "海边", 3))
    req = incoming(live, 132, "这朵云", quote=131)
    live.router.message_images.resolve = AsyncMock(
        return_value=ResolvedMessageImages(
            refs=(MediaRef("image", "opaque-private-3"),),
            context=json.dumps(
                {
                    "shared_message_context": [
                        dict(source="quote", speaker_id=900, image_numbers=[1], text="海边")
                    ]
                }
            ),
        )
    )
    await deliver(live, req)
    cache = live.router.chat.image_history
    cache.load = Mock(wraps=cache.load)
    await deliver(live, incoming(live, 133, "换个话题", quote=132))
    assert pixels(model.await_args_list[1]) == urls(3)
    assert "直接引用" in str(model.await_args_list[1].args[0][-1])
    cache.load.assert_not_called()
    assert not pixels(model.await_args) and "引用1=P2" in model.await_args.args[0][0]["content"]
