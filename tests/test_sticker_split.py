import asyncio
import io
import json
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from PIL import Image
from websockets.asyncio.client import connect

from apps.qqbot.router import Request, Router
from packages.core.chat import ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.outbound_media import (
    InlineFace, MediaReply, QQ_FACES, outbound_messages, parse_chat_reply,
)
from packages.core.stickers import AUTO_TTL, StickerService
from packages.core.sticker_notes import StickerNotes
from test_sticker_notes import description


def png():
    image = Image.new("RGBA", (48, 48), (210, 80, 110, 145))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.parametrize(("marker", "expected"), [
    ("[[表情包:前:开心]]", "before"), ("[[表情包:后:开心]]", "after"),
    ("[[表情包:开心]]", "after"), ("[[表情:开心]]", "after"),
])
def test_mix_classic_segments_and_image_position(marker, expected):
    reply = parse_chat_reply("哈哈[[qq:偷笑]]，好呀！\n" + marker, ("开心",), inline=True)
    assert (reply.text, reply.mood, reply.position, reply.inline) == ("哈哈，好呀！", "开心", expected, (InlineFace(2, 20),))
    parts = outbound_messages(MediaReply(reply.text, png(), True, position=reply.position, inline=reply.inline))
    (picture, pic_req), (body, body_req) = parts if expected == "before" else reversed(parts)
    assert list((seg.type, seg.data) for seg in body) == [
        ("text", {"text": "哈哈"}),
        ("face", {"id": "20", "large": "0"}),
        ("text", {"text": "，好呀！"}),
    ]
    assert not body_req and pic_req and len(picture) == 1
    assert picture[0].data["file"].startswith("base64://") and picture[0].data["sub_type"] == 1


@pytest.mark.parametrize("bad", [
    "[[qq:陌生表情]]", "[[qq:123]]", "[[qq:微笑]", "[[qq：微笑",
    "[[qq微笑]]", "[QQ 表情:微笑]", "［［qq：微笑］］", "[CQ:face,id=14]",
    "[[表情包:左:开心]]", "[[表情包:前：不认识]]", "[[表情包:前:开心]",
    "[[表情包 : 前 : 开心]]",
])
def test_malformed_or_unknown_controls_do_not_leak(bad):
    parsed = parse_chat_reply("正文\n" + bad, ("开心",), inline=True)
    assert (parsed.text, parsed.mood, parsed.inline) == ("正文", None, ())
    wire = outbound_messages("正文\n" + bad)
    assert wire[0][0][0].data == {"text": "正文"}


@pytest.mark.parametrize(("raw","position","mood"), [
    ("[[表情包:前:开心]]\n哈哈，真好笑。", "before", "开心"),
    ("哈哈，真好笑。[[表情包:后:开心]]", "after", "开心"),
    ("[[表情包:后:开心]]\n哈哈，真好笑。", "after", None),
    ("哈哈，[[表情包:前:开心]]真好笑。", "after", None),
    ("哈哈，真好笑。[[表情:开心]]", "after", None),
])
def test_positioned_models_may_use_the_correct_edge(raw,position,mood):
    hint = parse_chat_reply(raw,("开心",),inline=True)
    assert (hint.text,hint.position,hint.mood) == ("哈哈，真好笑。",position,mood)


def test_duplicated_face_is_bounded_multiple_picture_tags_are_ignored():
    reply = parse_chat_reply("嗯[[qq:流泪]]，真好笑[[qq:惊讶]]。\n[[表情包:前:开心]]\n[[表情:开心]]",
                             ("开心",), inline=True)
    assert reply.inline == (InlineFace(1, QQ_FACES["流泪"]),)
    assert reply.mood is None and reply.text == "嗯，真好笑。"


@pytest.mark.parametrize("raw", [
    '{"value":"哈哈[[qq:赞]]"}',
    '["哈哈[[qq:赞]]"]',
    "\x60\x60\x60\n哈哈[[qq:赞]]\n\x60\x60\x60",
    "Docker 配置如下\n\x60\x60\x60\n[[qq:赞]]\n\x60\x60\x60",
])
def test_structured_answer_is_plain_even_when_emoji_is_requested(raw):
    parsed = parse_chat_reply(raw+"\n[[表情包:后:开心]]",("开心",),inline=True)
    assert parsed.inline == () and parsed.mood is None and "[[" not in parsed.text


def test_a_technical_word_does_not_override_a_valid_model_control():
    parsed = parse_chat_reply("Docker 终于跑通了[[qq:赞]]。", inline=True)
    assert parsed.text == "Docker 终于跑通了。"
    assert parsed.inline == (InlineFace(len("Docker 终于跑通了"), QQ_FACES["赞"]),)


async def test_legacy_rows_do_not_consume_image_quota_or_appear_in_autopick(tmp_path, monkeypatch):
    cfg = Settings(_env_file=None, data_dir=tmp_path, bot_qq=100, owner_qq=200, allowed_groups="300")
    db = Database(cfg.database_path)
    svc = StickerService(cfg, db)
    req = Request(bot_id=100, user_id=200, kind="private", target_id=200, text="哈哈，好耶！", nickname="", addressed=True)
    old = time.time()-AUTO_TTL-200
    with db.transaction() as c:
        c.executemany("INSERT INTO sticker_assets(scope,digest,name,mood,face_id,size,manual,seen_at) "
                      "VALUES('100:global',?,?,?,?,0,0,?)",
                      [(f"f:{i}",f"face{i}","开心",str(i),old) for i in (13,14,20)])
    svc.offer(Request(bot_id=100, user_id=201, kind="group", target_id=300, text="", nickname="", addressed=False),
              [{"type":"face","data":{"id":"76"}}])
    await svc.tick()
    assert svc.labels(req) == () and svc.list(req) == []
    assert len(svc.list(req, legacy_faces=True)) == 3 and svc.send(req, "1").face_id == 13
    monkeypatch.setattr("packages.core.stickers.MAX_PER_SCOPE", 1)
    with db.transaction() as c:
        item = svc._save(c, "100:global", "快乐图片", "开心", False, image=png())
    assert len(svc.list(req, legacy_faces=True)) == 3
    assert svc.list(req)[0]["id"] == item
    decoration = svc.decorate(req, "不错。", "开心", position="before", inline=(InlineFace(1, 14),))
    assert decoration.image == png() and decoration.position == "before" and decoration.face_id is None
    remaining_face = svc.decorate(req, "没错。", "开心", inline=(InlineFace(1, 76),))
    assert remaining_face == "没错。"  # Both independent intervals are active.


@pytest.mark.parametrize(("position","reject_image","group"), [
    ("前", False, False), ("前", True, True), ("后", False, True), ("后", True, False),
])
async def test_wire_payload_sticker_position_body_delivery_and_clean_history(tmp_path, position, reject_image, group):
    async def mock_model(reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            n = next(int(x.split(b":",1)[1]) for x in head.split(b"\r\n") if x.lower().startswith(b"content-length:"))
            request_data=json.loads(await reader.readexactly(n))
            if "sent_reply" in request_data["messages"][-1]["content"]:
                supplied=json.loads(request_data["messages"][-1]["content"])
                body=json.dumps({"asset_id":supplied["candidates"][0]["id"],"reason":"matched"})
            else:
                body = f"别急[[qq:捂脸]]，这就来。\n[[表情包:{position}:开心]]"
            response = json.dumps({"choices":[{"message":{"content":body}}]},ensure_ascii=False).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                         + f"Content-Length: {len(response)}\r\n\r\n".encode() + response)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(mock_model, "127.0.0.1", 0)
    with socket.socket() as port_holder:
        port_holder.bind(("127.0.0.1", 0))
        port = port_holder.getsockname()[1]
    token = secrets.token_urlsafe(16)
    env = {**os.environ, "BOT_BIND_HOST":"127.0.0.1","BOT_PORT":str(port),"BOT_QQ":"100","OWNER_QQ":"200",
           "ALLOWED_GROUPS":"300","DATA_DIR":str(tmp_path),"ONEBOT_ACCESS_TOKEN":token,
           "LLM_BASE_URL":f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}","LLM_MODEL":"synthetic",
           "WEBSEARCH_ENABLED":"false","REFINE_ENABLED":"false",
           "GROUP_CONTEXT_ENABLED":"false","HLTV_MCP_ENABLED":"false",
           "NAPCAT_HTTP_URL":"http://127.0.0.1:9"}
    root = Path(__file__).resolve().parents[1]
    process = subprocess.Popen([sys.executable,"-m","apps.qqbot"],cwd=root,env=env,
                               stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    try:
        async with httpx.AsyncClient() as client:
            for _ in range(100):
                assert process.poll() is None
                try:
                    if (await client.get(f"http://127.0.0.1:{port}/healthz",timeout=0.2)).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.03)
            else:
                pytest.fail("NoneBot startup timed out")
        with sqlite3.connect(tmp_path/"bot.sqlite3") as db:
            data = png()
            db.execute("INSERT INTO sticker_assets(scope,digest,name,mood,image,size,manual,seen_at) "
                       "VALUES('100:global','i:synthetic','fixture','开心',?,?,0,?)",(data,len(data),time.time()))
        notes_db=Database(tmp_path/"bot.sqlite3")
        notes=StickerNotes(Settings(_env_file=None,bot_qq=100,owner_qq=200,allowed_groups="300"),notes_db)
        with notes_db.transaction() as conn:
            notes.generated(conn,"i:synthetic",description(),model="synthetic")
        hdr = {"X-Self-ID":"100","Authorization":f"Bearer {token}"}
        async with connect(f"ws://127.0.0.1:{port}/onebot/v11/ws",additional_headers=hdr) as ws:
            text = "哈哈，好耶！"
            msg = ([{"type":"at","data":{"qq":"100"}}] if group else [])+[{"type":"text","data":{"text":text}}]
            event = {"time":int(time.time()),"self_id":100,"post_type":"message","message_id":1001,"user_id":200,
                     "message_type":"group" if group else "private","sub_type":"normal" if group else "friend",
                     "message":msg,"raw_message":text,"font":0,"sender":{"user_id":200,"nickname":"测试"}}
            if group:
                event["group_id"]=300
            await ws.send(json.dumps(event))
            order = []
            while len(order)<2:
                packet = json.loads(await asyncio.wait_for(ws.recv(),4))
                action = packet.get("action")
                params = packet.get("params", {})
                segs = params.get("message", [])
                media = len(segs)==1 and segs[0]["type"]=="image"
                body = action in {"send_msg","send_private_msg","send_group_msg"} and not media
                failed = media and reject_image
                await ws.send(json.dumps({"status":"failed" if failed else "ok","retcode":1200 if failed else 0,
                                          "data":{"message_id":9001},"echo":packet.get("echo")}))
                if media:
                    assert segs[0]["data"]["sub_type"] == 1
                    order.append("image")
                if body:
                    content = [seg for seg in segs if seg["type"] not in {"reply","at"}]
                    if group:
                        assert [s["type"] for s in segs[:2]] == ["reply","at"]
                        assert content.pop(0) == {"type":"text","data":{"text":" "}}
                    assert content == [
                        {"type":"text","data":{"text":"别急，这就来。"}},
                    ]
                    order.append("body")
            assert order == ["body","image"]
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(ws.recv(),0.25)
        with sqlite3.connect(tmp_path/"bot.sqlite3") as db:
            saved = json.loads(db.execute("SELECT messages FROM conversations").fetchone()[0])
            diag = json.loads(db.execute("SELECT value FROM state WHERE namespace='diagnostics' AND key='last_owner_message'")
                              .fetchone()[0])
            optional=db.execute("SELECT optional_state FROM chat_deliveries WHERE incoming='1001'").fetchone()[0]
        assert saved[-1]["content"] == "别急，这就来。"
        assert diag["stage"] == "sent"
        assert optional == ("failed" if reject_image else "sent")
        assert diag["parts_sent"] == (1 if reject_image else 2)
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        server.close()
        await server.wait_closed()


async def test_tool_backed_answer_strips_controls_even_in_social_turn(tmp_path):
    cfg = Settings(_env_file=None,data_dir=tmp_path,bot_qq=100,owner_qq=200,allowed_groups="300",
                   websearch_enabled=False,refine_enabled=False,cs_enabled=True)
    db = Database(cfg.database_path)
    router = Router(cfg,db)
    with db.transaction() as c:
        router.stickers._save(c,"100:global","笑","开心",False,image=png())
    class Tool:
        enabled = True
        async def tools(self):
            return [{"type":"function","function":{"name":"hltv_ranking","parameters":{"type":"object","properties":{}}}}]
        async def call(self,*a,**kw):
            return "HLTV 世界排名：#1 FURIA"
    class Client:
        turns = 0
        async def complete_message(self,*a,**kw):
            self.turns += 1
            if self.turns == 1:
                return {"tool_calls":[{"id":"x","type":"function","function":{"name":"hltv_ranking","arguments":"{}"}}]}
            return {"content":"不错[[qq:赞]]。\n[[表情包:前:开心]]"}
        async def complete(self,*a,**kw):
            return "不错[[qq:赞]]。\n[[表情包:前:开心]]"
    router.chat.hltv_mcp = Tool()
    router.chat.llm = Client()
    req = Request(bot_id=100,user_id=201,kind="group",target_id=300,text="HLTV 排名谁第一？",nickname="",addressed=True)
    assert await router.handle(req) == "不错。"
    with sqlite3.connect(cfg.database_path) as c:
        saved = json.loads(c.execute("SELECT messages FROM conversations").fetchone()[0])
    assert saved[-1]["content"] == "不错。"


async def test_incoming_control_literals_are_not_persisted(tmp_path):
    cfg = Settings(_env_file=None,data_dir=tmp_path,bot_qq=100,owner_qq=200,refine_enabled=False,
                   websearch_enabled=False)
    db = Database(cfg.database_path)
    class Client:
        async def complete(self,messages,**kw):
            assert messages[-1]["content"] == "哈哈[[qq:微笑]]，谢了。"
            return "不客气[[qq:无效]]。"
    chat = ChatService(cfg,db,Client())
    answer = await chat.reply(ConversationScope(100,"private",200),200,"测试","哈哈[[qq:微笑]]，谢了。")
    assert answer == "不客气。"
    with sqlite3.connect(cfg.database_path) as c:
        saved = json.loads(c.execute("SELECT messages FROM conversations").fetchone()[0])
    assert [value["content"] for value in saved] == ["哈哈，谢了。","不客气。"]
