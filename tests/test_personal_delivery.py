"""Synthetic receipts, independent scheduler connections and simulated service outages."""

import base64
import io
import json
import time
from contextlib import closing
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image

from apps.qqbot.router import Request
from apps.qqbot.transport import send_reply
from packages.core import personal_delivery as delivery
from packages.core.chat import ConversationScope
from packages.core.chat_delivery import DeliveryLog
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.gemini_mail import save_config
from packages.core.mail_queue import MailQueue, can_process, review
from nonebot.adapters.onebot.v11.exception import ActionFailed
from packages.core.napcat import NapCatClient, SendRejected
from packages.core.notifications import Dispatcher
from services.admin_web.digest import install as mount
from services.ddl_reminder import ReminderService
from services.gmail_notifier.service import GmailNotifier
import test_ai_daily
from test_ai_daily import ZONE
from test_gmail import FakeAPI, FakeLLM, message
from test_gemini_mail import mail
daily=test_ai_daily.app


@pytest.fixture
def env(tmp_path):
    s = Settings(
        _env_file=None,
        data_dir=tmp_path,
        owner_qq=900,
        bot_qq=800,
        napcat_http_url="https://local.example.invalid",
        onebot_access_token="unit",
        qq_protocol_backend="neronet",
        notification_interval=0.5,
    )
    db = Database(s.database_path)
    delivery.install(s, db)
    transport = SimpleNamespace(
        ready=AsyncMock(return_value=True),
        send=AsyncMock(return_value={"message_id": 89}),
        send_forward=AsyncMock(return_value={"message_id": 90}),
        send_mail_forward=AsyncMock(return_value={"message_id": 91}),
    )
    dispatcher = Dispatcher(s, db, transport)
    dispatcher._reserve_send = AsyncMock()
    api = FakeAPI()
    jobs = MailQueue(s, db)
    return SimpleNamespace(
        s=s,
        db=db,
        qq=transport,
        dispatcher=dispatcher,
        api=api,
        jobs=jobs,
        notifier=GmailNotifier(s, db, FakeLLM(), api),
    )


def query(e, sql, *params):
    with closing(e.db.connect()) as c:
        return [dict(r) for r in c.execute(sql, params)]


def rows(e):
    return query(e, "SELECT * FROM outbox ORDER BY id")


async def drain(dis):
    await dis.tick()
    if dis.media_task:
        await dis.media_task


def test_nodes_preserve_text_and_fences():
    text = (
        "普通内容。\n" * 61 + "\x60\x60\x60python\n" + "print(5)\n" * 100 + "\x60\x60\x60\n" + "结束。" * 300
    )
    result = delivery.nodes(text)
    assert "".join(result) == text and all(0 < len(s) <= 3500 for s in result)
    assert sum("\x60\x60\x60" in s for s in result) == 1


@pytest.mark.parametrize("n,state", [(800, "sent"), (801, "sent"), (801, "failed"), (801, "uncertain")])
async def test_direct_receipts_history_and_definite_rejection(env, n, state):
    send = AsyncMock(return_value={"message_id": 130})
    send.forward = AsyncMock(return_value={"message_id": 131} if state == "sent" else {})
    if state == "failed":
        send.forward.side_effect = SendRejected()
    text = "精" * n
    req = Request(800, 201, "group", 101, "hi", message_id=31)
    receipt = await send_reply(
        DeliveryLog(env.db), ConversationScope(800, "group", 101), req, text, send, lambda: True
    )
    assert send.forward.await_count == int(n > 800)
    if n > 800:
        assert send.forward.await_args.args[0] == "send_group_forward_msg"
        assert send.forward.await_args.kwargs["group_id"] == 101
    if state == "uncertain":
        assert receipt.state == "uncertain" and receipt.text != text
        assert send.await_count == 1
    else:
        assert receipt.state == "sent" and receipt.text == text
        assert send.await_count == (2 if state == "failed" else 1)
    assert (
        await send_reply(
            DeliveryLog(env.db), ConversationScope(800, "group", 101), req, text, send, lambda: True
        )
        is None
    )


@pytest.mark.parametrize(
    "cause,expected",
    [("NERONET_SEND_NO_RESPONSE", "uncertain"), ("NERONET_ACTION_UNSUPPORTED", "sent")],
)
async def test_direct_forward_only_falls_back_after_rejection(env, cause, expected):
    send = AsyncMock(return_value={"message_id": 22})
    send.forward = AsyncMock(side_effect=ActionFailed(status="failed", retcode=1404, message=cause))
    receipt = await send_reply(
        DeliveryLog(env.db), ConversationScope(800, "group", 101),
        Request(800, 201, "group", 101, "hi", message_id=31), "精" * 805, send, lambda: True,
    )
    assert receipt.state == expected
    assert send.await_count == (2 if expected == "sent" else 1)


@pytest.mark.parametrize("command", ["#help", "#帮助", "-help", "#ddl list", "#gpt models", "#AI日报"])
async def test_long_command_result_preserves_original_syntax_and_does_not_send_forward(env, command):
    send = AsyncMock(return_value={"message_id": 42})
    send.forward = AsyncMock(return_value={"message_id": 43})
    text = "#ddl list\n#help 表情\n" * 60
    result = await send_reply(
        DeliveryLog(env.db), ConversationScope(800, "private", 900),
        Request(800, 900, "private", 900, command, message_id=31), text, send, lambda: True,
    )
    assert result.state == "sent" and result.text == text
    assert send.await_count == 1 and send.await_args.args[0].extract_plain_text() == text
    send.forward.assert_not_awaited()


async def test_long_one_shot_gpt_is_still_a_chat_turn(env):
    send = AsyncMock(return_value={"message_id": 42})
    send.forward = AsyncMock(return_value={"message_id": 43})
    confirm = AsyncMock()
    text = "长文" * 600
    result = await send_reply(
        DeliveryLog(env.db), ConversationScope(800, "private", 900),
        Request(800, 900, "private", 900, "#gpt 请分析", message_id=31), text, send, lambda: True,
        on_confirm=confirm,
    )
    assert result.state == "sent" and result.text == text
    send.forward.assert_awaited_once()
    confirm.assert_awaited_once_with(result)


def report(e, **fields):
    with e.db.transaction() as c:
        return delivery.queue_report(
            e.s, e.db, c, key="research:3", title="研究报告", summary="概要", body="内容。" * 300, **fields
        )


async def test_http_conflict_does_not_send_a_fallback_or_repeat_after_restart(env):
    assert report(env, link="查看详情")
    await drain(env.dispatcher)
    calls = []

    def rejected_with_id(request):
        calls.append(request.url.path)
        return httpx.Response(403, json={"status": "ok", "retcode": 0, "data": {"message_id": 8001}})

    async with NapCatClient(env.s, httpx.MockTransport(rejected_with_id)) as client:
        env.qq.send_forward = client.send_forward
        await drain(env.dispatcher)
        await drain(Dispatcher(env.s, env.db, env.qq))
    assert [r["status"] for r in rows(env)] == ["sent", "uncertain"]
    assert env.qq.send.await_count == 1 and calls == ["/send_private_forward_msg"]
    assert [r["part"] for r in query(env, "SELECT part FROM personal_receipts")] == ["brief"]


async def test_pair_receipts_restart_and_no_retarget(env):
    assert report(env)
    assert not report(env)
    brief = rows(env)[0]
    assert delivery.allowed(env.s, env.db, brief)
    for change in (
        dict(body="x"),
        dict(target_kind="group"),
        dict(target_id=901),
        dict(message_format="forward"),
    ):
        assert not delivery.allowed(env.s, env.db, {**brief, **change})
    await drain(env.dispatcher)
    assert [r["status"] for r in rows(env)] == ["sent", "pending"]
    restart = Dispatcher(env.s, Database(env.db.path), env.qq)
    await drain(restart)
    assert [r["status"] for r in rows(env)] == ["sent", "sent"]
    rs = query(env, "SELECT * FROM personal_receipts")
    assert [r["mid"] for r in rs] == ["89", "90"]
    assert len({r["token"] for r in rs}) == 1 and rs[0]["token"] == delivery.delivery_token(
        env.s, "research:3"
    )


@pytest.mark.parametrize("where", ["brief", "detail"])
async def test_missing_receipt_stops_pipeline(env, where):
    report(env, link="查看详情")
    if where == "brief":
        env.qq.send.return_value = {}
    else:
        await drain(env.dispatcher)
        env.qq.send_forward.return_value = {}
    await drain(env.dispatcher)
    assert rows(env)[-1]["status"] == "uncertain"
    await drain(Dispatcher(env.s, env.db, env.qq))
    assert env.qq.send.await_count == 1 and env.qq.send_forward.await_count == int(where == "detail")


@pytest.mark.parametrize("mutation", ["state='cancelled'", "state='paused'", "version=2", "owner=1000"])
async def test_cancel_between_brief_and_release(env, mutation):
    env.db.execute_script(
        "CREATE TABLE agent_jobs(id TEXT,bot INTEGER,owner INTEGER,version INTEGER,state TEXT);"
        "INSERT INTO agent_jobs VALUES('abc',800,900,1,'done');"
    )
    assert report(env, job_id="abc", version=1)
    await drain(env.dispatcher)
    with env.db.transaction() as c:
        c.execute("UPDATE agent_jobs SET " + mutation)
    await drain(env.dispatcher)
    assert rows(env)[-1]["status"] == "cancelled" and not env.qq.send_forward.await_count


def make_worker(e):
    return ReminderService(
        e.s.model_copy(update={"bot_qq": 0, "aidaily_enabled": False}), Database(e.db.path)
    )


@pytest.mark.parametrize("news", [True, False])
async def test_morning_prepare_cutoffs_and_ddl_worker_claim(daily, news):
    d = daily
    delivery.install(d.s, d.db)
    worker = make_worker(d)
    d.clock.now = datetime(2031, 1, 5, 7, 29, tzinfo=ZONE)
    now = d.clock.now.timestamp()
    assert await d.d.tick() == "outside"
    d.clock.now += timedelta(minutes=1)
    if news:
        assert await d.d.tick() == "queued"
        assert not rows(d) and not d.d.latest()
    d.clock.now = d.clock.now.replace(minute=55)
    assert await d.d.tick() in ("done", "outside")
    assert not rows(d)
    due = d.clock.now.replace(hour=8, minute=0).timestamp()
    first = worker.create(9, "提交课程报告", due, [0], now=now)
    worker.create(9, "稍后开会", due + 3600, [60, 0], now=now)
    worker.create(9, "后天交作业", due + 2 * 86400, [0], now=now)
    await worker.tick(now=due - 1)
    assert not rows(d)
    await worker.tick(now=due)
    await make_worker(d).tick(now=due + 15)
    assert len(rows(d)) == 1
    assert len(query(d, "select * from ddl_jobs where queued_at is not null")) == 2
    qq = SimpleNamespace(
        ready=AsyncMock(return_value=True),
        send=AsyncMock(return_value={"message_id": 11}),
        send_forward=AsyncMock(return_value={"message_id": 12}),
    )
    dispatcher = Dispatcher(d.s, d.db, qq)
    dispatcher._reserve_send = AsyncMock()
    await drain(dispatcher)
    brief = qq.send.await_args.args[2]
    assert "提交课程报告" in brief and "稍后开会" in brief
    assert ("AI 重点" in brief) is news
    worker.edit(9, first, "已经改期", due + 3600, [0], now=due + 2)
    await drain(dispatcher)
    detail = "".join(qq.send_forward.await_args.args[3])
    assert "提交课程报告" not in detail and "已经改期" in detail
    assert "后天交作业" in detail
    if news:
        assert d.d.latest()["forward"]["nodes"] and d.d.request_detail("1")
    else:
        assert "尚未准备好" in detail
    await worker.tick(now=due + 3601)
    assert rows(d)[-1]["dedupe_key"].startswith("personal:")
    await drain(dispatcher)
    assert qq.send.await_count == 2
    assert "稍后开会" in qq.send.await_args.args[2]


async def test_restart_overdue_offsets_for_same_reminder_merge_into_8am_claim(daily):
    delivery.install(daily.s, daily.db)
    worker = make_worker(daily)
    due = daily.clock.now.replace(hour=8, minute=0, second=0).timestamp()
    worker.create(9, "一次就够", due, [30, 0], now=due - 7200)
    await worker.tick(now=due + 60)
    assert len(rows(daily)) == 1
    assert len(query(daily, "SELECT id FROM ddl_jobs WHERE queued_at IS NOT NULL")) == 2


async def test_ordinary_ddl_and_news_failure_recovery(daily):
    e = daily
    delivery.install(e.s, e.db)
    worker = make_worker(e)
    due = e.clock.now.replace(hour=8, minute=0).timestamp()
    worker.create(9, "提交材料", due, [0], now=due - 1)
    await worker.tick(now=due)
    with e.db.transaction() as c:
        c.execute("UPDATE outbox SET attempts=2")
    qq = SimpleNamespace(ready=AsyncMock(return_value=True), send=AsyncMock(side_effect=SendRejected()))
    await drain(Dispatcher(e.s, e.db, qq))
    assert rows(e)[0]["status"] == "failed"
    assert "提交材料" in rows(e)[1]["body"] and rows(e)[1]["dedupe_key"].startswith("ddl:")


async def fetch(e, mail):
    with closing(e.db.connect()) as c:
        first = c.execute("SELECT count(*) FROM gmail_sync").fetchone()[0] == 0
    if first:
        await e.notifier.sync()
    mid = mail["id"]
    e.api.message_data[mid] = mail
    e.api.matches = {mid}
    e.api.ids = [mid]
    await e.notifier.tick()


async def test_gemini_full_text_inline_images_and_summary_failure(env):
    save_config(env.db, 900, {"sender": "alice@example.com", "prefix": "[Gemini通知]", "enabled": True})
    env.db.set_state("features", "gmail", False)
    body = "原文" * 2400 + "仍有最后一句[CQ:at,qq=all]"
    m = mail("agent", body)
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), "green").save(buf, format="PNG")
    m["payload"] = {
        "mimeType": "multipart/mixed",
        "headers": m["payload"]["headers"],
        "parts": [
            m["payload"],
            {"mimeType": "image/png", "body": {"data": base64.urlsafe_b64encode(buf.getvalue()).decode()}},
            {"mimeType": "application/pdf", "filename": "lecture.pdf"},
        ],
    }
    await fetch(env, m)
    assert not rows(env)
    fn = AsyncMock(side_effect=RuntimeError("provider unavailable"))
    assert await env.jobs.tick(fn) == "ready"
    fn.assert_awaited_once()
    assert fn.await_args.args[1] is True
    await drain(env.dispatcher)
    await drain(env.dispatcher)
    target, title, parts, images = env.qq.send_mail_forward.await_args.args
    assert target == 900 and body in "".join(parts) and "lecture.pdf" in "".join(parts)
    assert len(images) == 1
    await env.notifier.tick()
    assert await env.jobs.tick(fn) == "idle" and len(rows(env)) == 2
    calls = []

    def remote(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"message_id": 42}})

    async with NapCatClient(env.s, transport=httpx.MockTransport(remote)) as client:
        assert (await client.send_mail_forward(target, title, parts, images))["message_id"] == 42
    assert calls[0]["user_id"] == 900 and "group_id" not in calls[0]
    assert calls[0]["messages"][-1]["data"]["content"][0]["type"] == "image"
    assert all(r["data"]["content"][0]["type"] == "text" for r in calls[0]["messages"][:-1])


async def test_disable_during_generation_cancels_send(env):
    await fetch(env, message("aaa", "正文", timestamp=int(time.time() + 1)))

    async def disabled(*args):
        env.db.set_state("features", "gmail", False)
        return {}

    assert await env.jobs.tick(disabled) == "cancelled"
    assert not rows(env)


@pytest.mark.parametrize("during", [False, True])
async def test_rebind_excludes_old_mail_and_stops_remaining_models(env, during):
    await fetch(env, message("a", "旧邮箱", timestamp=int(time.time() + 1)))
    api = FakeAPI()
    api.profile = AsyncMock(return_value={"emailAddress": "new@example.com", "historyId": "12"})

    async def rebind():
        assert await GmailNotifier(env.s, env.db, FakeLLM(), api).tick() == "baselined"

    observed = []

    async def process(*args):
        observed.append(can_process())
        await rebind()
        observed.append(can_process())
        return {"summary": "旧邮箱摘要"}

    if not during:
        await rebind()
    assert await env.jobs.tick(process) == "cancelled"
    assert observed == ([True, False] if during else [])
    assert not rows(env)


async def test_oversize_article_no_truncated_copy(env):
    await fetch(env, message("m", "abc" * 20000 + "末尾", timestamp=int(time.time() + 1)))
    assert await env.jobs.tick(AsyncMock(return_value={"summary": "摘要"})) == "ready"
    assert query(env, "select body from personal_mail")[0]["body"].endswith("末尾")
    await drain(env.dispatcher)
    await drain(env.dispatcher)
    await drain(env.dispatcher)
    assert [r["status"] for r in rows(env)] == ["sent", "failed", "sent"]
    assert "管理页" in env.qq.send.await_args.args[2] and not env.qq.send_forward.await_count


def web(e):
    app = FastAPI()

    def auth():
        if not e.authorized:
            raise HTTPException(401)

    mount(app, e.s, e.db, auth)
    return TestClient(app)


async def test_suggestions_revision_and_access(env):
    e = env
    start = int(time.time())
    offset = ZoneInfo("Asia/Shanghai")

    async def draft(i):
        await fetch(e, message(str(i), "deadline + update", timestamp=start + i))
        due = datetime.fromtimestamp(start + 86400 * i, offset).strftime("%Y-%m-%d %H:%M")
        assert (
            await e.jobs.tick(
                AsyncMock(return_value={"summary": "收到", "drafts": [{"title": "交报告", "due": due}]})
            )
            == "ready"
        )
        return query(e, "select id from personal_mail_drafts where status='pending'")[0]["id"]

    first = await draft(1)
    second = await draft(2)
    assert not query(e, "select * from ddl_reminders")
    with pytest.raises(ValueError):
        review(e.s, e.db, first, "approve")
    e.authorized = False
    with web(e) as c:
        root = "/api/workspace/agent/mail"
        assert c.get(root).status_code == 401
        e.authorized = True
        listed = c.get(root).json()
        assert len(listed["drafts"]) == 1 and len(listed["items"]) == 2
        assert c.get(root + "/" + listed["items"][0]["id"]).json()["body"] == "deadline + update"
        path = root + "/drafts/" + second
        assert c.post(path, json={"action": "approve"}).status_code == 200
        assert c.post(path, json={"action": "approve"}).status_code == 409
    previous = query(e, "select * from ddl_reminders")[0]
    third = await draft(3)
    assert query(e, "select * from ddl_reminders")[0] == previous
    assert review(e.s, e.db, third, "approve")["reminder"] == previous["id"]
    assert query(e, "select revision from ddl_reminders") == [{"revision": 2}]
