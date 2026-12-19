import sqlite3
import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from apps.qqbot.router import Request, Router
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.media import MediaRef, PreparedMedia
from packages.core.outbound_media import sticker_answer_ok, sticker_chat_ok
from packages.core.stickers import AUTO_COOLDOWN, REPEAT_WINDOW
from packages.core.webchat import WebChatClient
from test_sticker_notes import description


@pytest.mark.parametrize("text", [
    "今晚吃什么", "你在干嘛", "刚下班饿死了", "明天又要早八",
    "你怎么这么晚还不睡", "今天怎么这么冷", "为什么被窝里就暖和多了",
    "这是什么情况", "1.5公里不算远", "路上堵住了。\n我打算绕过去。\n估计还要等一会儿。",
])
def test_everyday_chat_has_no_keyword_requirement(text):
    assert sticker_chat_ok(text)
    assert sticker_answer_ok(text)


@pytest.mark.parametrize("text", [
    "真的不要发表情", "不加表情回答我", "帮我写个Python快排", "服务器 502 报错怎么排查", "原样返回JSON",
    "输出为 Markdown 代码块", "这段翻译一下", "教教我部署的步骤", "先总结再回复",
    "https://example.com", "www.example.com", "#feature sticker off", "＃help",
    "跑下 \x60echo hello\x60", "$ ls /tmp", "1. 打开终端", '{"status":"ok"}', '["work", "home"]',
    "我不想活了", "我想伤害自己", "朋友胸痛怎么办", "刚出了车祸，怎么办",
    "我想请律师处理债务", "联网查一下比分", "为什么服务器日志有502", "SQL怎么写",
    "private-secret", "request_id.123", "client-token:abc123",
])
def test_hard_exclusions_on_input_and_output(text):
    assert not sticker_chat_ok(text)
    assert not sticker_answer_ok(text)


def test_bounded_multiline_short_chat():
    assert sticker_chat_ok("甲"*200)
    assert not sticker_chat_ok("甲"*201)
    assert sticker_answer_ok("甲"*160)
    assert not sticker_answer_ok("甲"*161)
    assert not sticker_chat_ok("这边等车\n人有点多\n我站到旁边了\n你呢")
    assert not sticker_chat_ok("   \n   ")
    assert not sticker_answer_ok("？？")


def setup(tmp_path: Path, *, group=False, web=False):
    cfg = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
                   allowed_groups="300", chatgpt_web_enabled=web, group_context_enabled=False,
                   hltv_mcp_enabled=False, websearch_enabled=False, refine_enabled=False)
    db = Database(cfg.database_path)
    router = Router(cfg, db)
    router.web = WebChatClient(cfg, db)
    req = Request(bot_id=800, user_id=900, kind="group" if group else "private",
                  target_id=300 if group else 900, text="你怎么还没睡？")
    with db.transaction() as conn:
        router.stickers._save(conn, "800:global", "合成", "吐槽", False, image=b"synthetic-one")
        router.stickers._save(conn, "800:global", "合成2", "吐槽", False, image=b"synthetic-two")
        rows=conn.execute("SELECT id,digest FROM sticker_assets").fetchall()
        for row in rows:
            router.stickers.notes.generated(conn,row["digest"],description(),model="synthetic")
    async def choose(messages,**kwargs):
        candidates=json.loads(messages[-1]["content"])["candidates"]
        return json.dumps({"asset_id":candidates[0]["id"],"reason":"matched"})
    router.stickers.auto.llm=SimpleNamespace(configured=True,complete=AsyncMock(side_effect=choose))
    return cfg, db, router, req


class Quoted:
    def __init__(self, group, segments):
        self.group, self.segments, self.calls = group, segments, []

    async def call(self, action, parameters):
        self.calls.append(action)
        if action == "get_forward_msg":
            return {"messages":[{"message":[{"type":"text","data":{"text":"刚回来。"}}]}]}
        assert action == "get_msg"
        return {"self_id":800, "message_type":"group" if self.group else "private", "message_id":21,
                "group_id":300,"target_id":900,"user_id":800,"sender":{"user_id":800,"nickname":"助手"},
                "message":self.segments}


@pytest.mark.parametrize(("group","web"),[(True,False),(False,False),(False,True)])
async def test_verified_text_quotation_keeps_context_and_selects_image_after_text(tmp_path, monkeypatch, group, web):
    _, db, router, req = setup(tmp_path, group=group, web=web)
    req.reply_message_id = 21
    quot = Quoted(group, [{"type":"text","data":{"text":"刚回来。"}},{"type":"face","data":{"id":"14"}}])
    router.message_images.napcat = quot
    synthetic = "我就在等你这句[[qq:偷笑]]。\n[[表情包:后:吐槽]]"
    policy = []
    if web:
        async def fake_send(text, request_id):
            assert "刚回来" not in text
            policy.append(text)
            return {"status":"completed","reply":synthetic}
        monkeypatch.setattr(router.web, "send", fake_send)
    else:
        async def fake_answer(messages, scope, generation, *, role_reminder):
            assert any("刚回来" in m["content"] for m in messages if m["role"] == "user")
            policy.append("\n".join(m["content"] for m in messages if m["role"] == "system"))
            return synthetic
        monkeypatch.setattr(router.chat, "_answer", fake_answer)
    wire=[]
    async def send(message,**kwargs):
        wire.append(message)
        return {"message_id":100+len(wire)}
    answer = await router.handle(req,send=send)
    assert quot.calls == ["get_msg"]
    assert "[[qq:" not in policy[0]
    assert answer.text == "我就在等你这句。" and answer.optional_state=="sent"
    assert [[s.type for s in message] for message in wire]==[["text"],["image"]]
    if not web:
        with sqlite3.connect(db.path) as c:
            history = json.loads(c.execute("SELECT messages FROM conversations").fetchone()[0])
        assert history[-1]["content"] == "我就在等你这句。"


@pytest.mark.parametrize("mode", ("quote_file","quote_image","quote_technical","forward","file_segment","audio"))
async def test_nonchat_context_remains_plain(tmp_path, monkeypatch, mode):
    _, _, router, req = setup(tmp_path)
    calls = []
    if mode.startswith("quote"):
        req.reply_message_id = 21
    quoted_segment = ({"type":"text","data":{"text":"服务器日志出现故障"}} if mode=="quote_technical" else
                      {"type":"image","data":{"file":"fixture"}} if mode=="quote_image" else
                      {"type":"file","data":{"file":"fixture"}})
    router.message_images.napcat = Quoted(False, [quoted_segment])
    if mode=="forward":
        req.forward_ids = ("synthetic",)
    if mode=="file_segment":
        req.has_nonchat_segments = True
    if mode=="audio":
        req.attachments = (MediaRef("audio","synthetic"),)
    async def mock_prepare(scope, refs):
        if mode=="audio":
            return PreparedMedia(transcript="刚才路上遇到点事。")
        buf = io.BytesIO()
        Image.new("RGB", (20, 20), "pink").save(buf, format="PNG")
        url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        return PreparedMedia(images=({"type":"image_url","image_url":{"url":url}},))
    async def fake_answer(messages, scope, generation, *, role_reminder):
        calls.append("\n".join(m["content"] for m in messages if m["role"] == "system"))
        return "再等一会儿[[qq:微笑]]。\n[[表情包:后:吐槽]]"
    monkeypatch.setattr(router.chat.media, "prepare", mock_prepare)
    monkeypatch.setattr(router.chat, "_answer", fake_answer)
    assert await router.handle(req) == "再等一会儿。"
    assert len(calls)==1 and "[[qq:" not in calls[0]


async def test_image_cooldown_and_moderate_frequency_leave_plain_turns(tmp_path, monkeypatch):
    _, _, router, req = setup(tmp_path)
    assert AUTO_COOLDOWN == 30 and REPEAT_WINDOW == 600
    now = router.stickers.clock()
    monkeypatch.setattr(router.stickers,"clock",lambda:now)
    async def fake_answer(messages,scope,generation,*,role_reminder):
        return "我还醒着[[qq:微笑]]。\n[[表情包:后:吐槽]]"
    monkeypatch.setattr(router.chat,"_answer",fake_answer)
    wire=[]
    async def send(message,**kwargs):
        wire.append(message)
        return {"message_id":100+len(wire)}
    first = await router.handle(req,send=send)
    assert first.optional_state=="sent" and [m[0].type for m in wire]==["text","image"]
    now += 29
    second = await router.handle(req,send=send)
    assert second.optional_state=="none" and wire[-1][0].type=="text"
    now += 1
    third = await router.handle(req,send=send)
    assert third.optional_state=="sent" and wire[-1][0].type=="image"
    assert wire[1][0].data["file"]!=wire[-1][0].data["file"]
    now += 31
    fourth = await router.handle(req,send=send)
    assert fourth.optional_state=="none" and wire[-1][0].type=="text"


def test_available_goodnight_picture_matches_a_goodbye_without_forcing_a_marker():
    from packages.core.outbound_media import sticker_prompt

    text = "先下线了，晚安啦"
    assert "恰好有专用图" in sticker_prompt(("晚安",), inline=True, text=text)
    assert "恰好有专用图" not in sticker_prompt(("吐槽",), inline=True, text=text)
    assert "恰好有专用图" not in sticker_prompt(("晚安",), inline=True, text="晚安是什么意思")
    assert "独立图" not in sticker_prompt((), inline=True, text=text)

def test_inline_interval_is_scoped_and_expires_without_resetting_image_time(tmp_path):
    from packages.core.outbound_media import InlineFace
    from packages.core.stickers import INLINE_COOLDOWN

    _, db, router, req = setup(tmp_path, group=True)
    clock = [200.0]
    svc = router.stickers
    svc.clock = lambda: clock[0]
    face = (InlineFace(1, 14),)
    assert svc.decorate(req, "好呀", None, inline=face).inline == face
    assert svc.decorate(req, "好呀", None, inline=face) == "好呀"
    private = Request(800, 900, "private", 900, "在吗")
    assert svc.decorate(private, "好呀", None, inline=face).inline == face
    with db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM sticker_cooldown").fetchone()[0] == 0
    clock[0] += INLINE_COOLDOWN
    assert svc.decorate(req, "好呀", None, inline=face).inline == face
