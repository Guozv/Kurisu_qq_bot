"""Actual NoneBot server and OneBot reverse WS; no real QQ account or network service."""
import asyncio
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
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus


async def test_real_nonebot_auth_help_ddl_and_group_trigger(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    token = secrets.token_urlsafe(24)
    env = {**os.environ, "BOT_BIND_HOST": "127.0.0.1", "BOT_PORT": str(port),
           "BOT_QQ": "100", "OWNER_QQ": "200", "DATA_DIR": str(tmp_path),
           "ONEBOT_ACCESS_TOKEN": token, "ALLOWED_GROUPS": "300", "LLM_BASE_URL": "", "LLM_MODEL": "",
           "NAPCAT_HTTP_URL": "http://127.0.0.1:9", "LINKREADER_ENABLED": "false"}
    root = Path(__file__).resolve().parents[1]
    process = subprocess.Popen([sys.executable, "-m", "apps.qqbot"], cwd=root, env=env,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        async with httpx.AsyncClient() as client:
            for _ in range(100):
                if process.poll() is not None:
                    pytest.fail("NoneBot startup failed")
                try:
                    response = await client.get(f"http://127.0.0.1:{port}/healthz", timeout=0.2)
                    if response.status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.05)
            else:
                pytest.fail("NoneBot did not become ready")
        url = f"ws://127.0.0.1:{port}/onebot/v11/ws"
        with pytest.raises(InvalidStatus):
            async with connect(url, additional_headers={"X-Self-ID": "100"}):
                pass
        async with connect(url, additional_headers={"X-Self-ID": "100", "Authorization": f"Bearer {token}"}) as ws:
            message_serial = int(time.time() * 1000)

            async def event(text, group=False, at=False, sender=200, missing_font=False, *, group_id=300, extra=()):
                nonlocal message_serial
                message_serial += 1
                segments = ([{"type": "at", "data": {"qq": "100"}}] if at else [])
                segments.append({"type": "text", "data": {"text": text}})
                segments.extend(extra)
                data = {"time": int(time.time()), "self_id": 100, "post_type": "message",
                        "message_type": "group" if group else "private", "sub_type": "normal" if group else "friend",
                        "message_id": message_serial, "user_id": sender, "message": segments,
                        "raw_message": text, "font": 0, "sender": {"user_id": sender, "nickname": "test"}}
                if missing_font:
                    data.pop("font")
                if group:
                    data["group_id"] = group_id
                await ws.send(json.dumps(data))
                return data["message_id"]

            async def reply(reject_send=False, return_segments=False):
                while True:
                    packet = json.loads(await asyncio.wait_for(ws.recv(), 3))
                    action = packet.get("action")
                    if action == "get_login_info":
                        data = {"user_id": 100, "nickname": "testbot"}
                    elif action == "get_status":
                        data = {"online": True, "good": True}
                    else:
                        data = {"message_id": 900}
                    rejected = reject_send and action in {"send_private_msg", "send_group_msg", "send_msg"}
                    await ws.send(json.dumps({"status": "failed" if rejected else "ok", "retcode": 1200 if rejected else 0,
                                              "data": data, "echo": packet.get("echo")}))
                    if action in {"send_private_msg", "send_group_msg", "send_msg"}:
                        segments = packet["params"]["message"]
                        return segments if return_segments else "".join(s["data"].get("text", "") for s in segments)

            await event("#help")
            segments = await reply(return_segments=True)
            assert "#ddl" in "".join(s["data"].get("text", "") for s in segments)
            assert not any(s["type"] in {"reply", "at"} for s in segments)
            async def diagnostic_stage(expected):
                for _ in range(100):
                    with sqlite3.connect(tmp_path / "bot.sqlite3") as db:
                        row = db.execute("SELECT value FROM state WHERE namespace='diagnostics' AND key='last_owner_message'").fetchone()
                    result = json.loads(row[0]) if row else {}
                    if result.get("stage") == expected:
                        return result
                    await asyncio.sleep(0.01)
                pytest.fail("Owner diagnostic stage was not recorded")

            meta = await diagnostic_stage("sent")
            assert meta["command"] == "help"
            assert meta["event_class"] == "PrivateMessageEvent"
            assert meta["owner_id"] == 200 and meta["bot_id"] == 100
            assert "raw_message" not in meta and "nickname" not in meta
            await event("#ddl list")
            assert "DDL" in await reply()
            # A card-only message must reach link handling instead of being
            # discarded as empty text. The disabled reader prevents real HTTP.
            card = {"type":"json","data":{"data":json.dumps({
                "app":"com.tencent.tuwen.lua", "meta":{"news":{
                    "jumpUrl":"https://example.org/article", "title":"合成新闻卡片",
                }},
            })}}
            await event("", extra=(card,))
            assert "网页阅读功能已关闭" in await reply()
            await event("", group=True, at=True, extra=(card,))
            # Group cards now go to the chat model, intentionally unconfigured in this fixture.
            assert "LLM_BASE_URL" in await reply()
            group_message = await event("#ping", group=True, at=True)
            segments = await reply(return_segments=True)
            assert "pong" in "".join(s["data"].get("text", "") for s in segments)
            assert [s for s in segments if s["type"] == "reply"] == [
                {"type": "reply", "data": {"id": str(group_message)}},
            ]
            assert [s for s in segments if s["type"] == "at"] == [
                {"type": "at", "data": {"qq": "200"}},
            ]
            # A real OneBot notice must reach chat even with no relay enrollment.
            await ws.send(json.dumps({
                "time": int(time.time()), "self_id": 100, "post_type": "notice", "notice_type": "group_recall",
                "group_id": 300, "user_id": 200, "operator_id": 200, "message_id": group_message,
            }))
            for _ in range(100):
                with sqlite3.connect(tmp_path / "bot.sqlite3") as db:
                    if db.execute("SELECT 1 FROM state WHERE namespace='group_image_recall' AND key=?",
                                  (f"100:group:300:{group_message}",)).fetchone():
                        break
                await asyncio.sleep(0.01)
            else:
                pytest.fail("Group recall was not recorded")

            # Non-allowed groups cannot execute commands or send replies. Their
            # classic face is no longer learned as a custom sticker.
            await event("#表情 收集 off", group=True, at=True, group_id=400,
                        extra=({"type": "face", "data": {"id": "14"}},))
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.3)
            await event("#表情 发 1", group=True, at=True, group_id=400)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.3)
            with sqlite3.connect(tmp_path / "bot.sqlite3") as db:
                assert db.execute("SELECT id FROM sticker_assets").fetchone() is None
                assert db.execute("SELECT 1 FROM state WHERE namespace='sticker_collect_global'").fetchone() is None

            # Two queued members' replies must reference their own triggering events.
            expected = {
                str(await event("#ping", group=True, at=True, sender=201)): "201",
                str(await event("#ping", group=True, at=True, sender=202)): "202",
            }
            for _ in range(2):
                segments = await reply(return_segments=True)
                quote = [s["data"]["id"] for s in segments if s["type"] == "reply"]
                mention = [s["data"]["qq"] for s in segments if s["type"] == "at"]
                assert len(quote) == 1 and mention == [expected.pop(quote[0])]
            assert not expected
            await event("#ping", group=True)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.2)
            await diagnostic_stage("no_reply")

            await event("nonowner-sensitive-content", sender=7654321)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.2)
            with sqlite3.connect(tmp_path / "bot.sqlite3") as db:
                diagnostic_rows = db.execute("SELECT value FROM state WHERE namespace='diagnostics'").fetchall()
            encoded = json.dumps(diagnostic_rows)
            assert "7654321" not in encoded and "nonowner-sensitive-content" not in encoded

            await event("#help owner-private-malformed-content", missing_font=True)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.2)
            meta = await diagnostic_stage("received")
            assert meta["event_class"] == "Event"
            assert {"loc": ["font"], "type": "missing"} in meta["validation_errors"]
            assert "owner-private-malformed-content" not in json.dumps(meta)
            assert "font" not in meta["present_fields"]

            await event("#ping")
            assert "pong" in await reply(reject_send=True)
            meta = await diagnostic_stage("send_failed")
            assert meta["error_type"] == "ActionFailed" and meta["parts_sent"] == 0
            # Known send rejection is retained for diagnosis; never blindly resend.
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.2)
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
