import base64
import io
import time
from types import SimpleNamespace
import pytest
from PIL import Image
from packages.core.gemini_mail import GeminiMail, extract, matches, save_config, allowed
from packages.core.db import Database
from services.gmail_notifier.service import GmailNotifier
from test_gmail import FakeAPI, FakeLLM, message
from test_admin_management import env as env
from test_admin_management import client, login


def setup(tmp_path):
    settings = SimpleNamespace(
        owner_qq=900, gmail_enabled=True, gmail_query="in:inbox", gmail_summary_threshold=1200
    )
    db = Database(tmp_path / "test.db")
    api = FakeAPI()
    model = FakeLLM()
    notifier = GmailNotifier(settings, db, model, api)
    rule = save_config(db, 900, {"enabled": True, "sender": "alice@example.com", "prefix": "[Gemini通知]"})
    return settings, db, api, model, notifier, rule


def mail(mid, body="结果", stamp=None, labels=None):
    m = message(mid, body, timestamp=int(stamp or time.time() + 1), labels=labels)
    m["payload"]["headers"][1]["value"] = "[Gemini通知] 测试任务"
    return m


def rows(db):
    with db.connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM outbox ORDER BY id")]


async def test_full_text_over_old_limit_and_same_mail_excluded_from_summary(tmp_path):
    s, db, api, llm, n, rule = setup(tmp_path)
    body = ("完整正文\n" * 40001) + "尾部不能丢失"
    m = mail("aaa", body)
    api.message_data = {"aaa": m}
    api.matches = {"aaa"}
    api.ids = ["aaa"]
    await n.sync()  # ordinary baseline
    await n.tick()
    output = rows(db)
    assert output and all(r["dedupe_key"].startswith("geminimail:") for r in output)
    parts = []
    for r in output:
        if ":text:" in r["dedupe_key"]:
            parts.append(r["body"].split("\n正文 ", 1)[1].split("\n", 1)[1])
    assert "".join(parts) == body
    assert llm.inputs == []
    previous = len(output)
    await n.tick()
    assert len(rows(db)) == previous


async def test_other_mail_still_summarized_and_disabled_gemini_not_generic(tmp_path):
    s, db, api, llm, n, rule = setup(tmp_path)
    await n.sync()
    other = message("bbb", "普通邮件 Gemini " + ("文字" * 2000), timestamp=int(time.time() + 1))
    api.message_data = {"bbb": other}
    api.ids = ["bbb"]
    api.matches = {"bbb"}
    await n.tick()
    assert len(llm.inputs) == 1 and "中文摘要" in rows(db)[0]["body"]
    assert not matches(other, rule)
    save_config(db, 900, {"enabled": False, "sender": "alice@example.com", "prefix": "[Gemini通知]"})
    api.message_data["ccc"] = mail("ccc")
    api.ids = ["ccc"]
    api.matches = {"ccc"}
    await n.tick()
    assert len(rows(db)) == 1


async def test_self_sent_independent_switch_and_baseline(tmp_path):
    s, db, api, llm, n, rule = setup(tmp_path)
    db.set_state("features", "gmail", False)
    old = mail("old", stamp=rule["since"] - 100)
    current = mail("new", labels=["SENT"])
    api.message_data = {"old": old, "new": current}
    api.matches = {"old", "new"}
    await n.tick()
    assert rows(db) and all(":new:" in r["dedupe_key"] for r in rows(db))
    assert all(allowed(s, db, r) for r in rows(db))
    save_config(db, 900, {"enabled": False, "sender": "alice@example.com", "prefix": "[Gemini通知]"})
    assert all(r["status"] == "cancelled" for r in rows(db))
    assert all(not allowed(s, db, r) for r in rows(db))


async def test_mime_full_body_links_images_and_failed_attachment():
    image = io.BytesIO()
    Image.new("RGB", (16, 16), "blue").save(image, format="PNG")

    def part(mime, text, **extra):
        return {"mimeType": mime, "body": {"data": base64.urlsafe_b64encode(text).decode()}, **extra}

    p = {
        "mimeType": "multipart/mixed",
        "parts": [
            {
                "mimeType": "multipart/alternative",
                "parts": [part("text/plain", b"complete text"), part("text/html", b"<p>duplicate</p>")],
            },
            part("image/png", image.getvalue(), filename="image.png"),
            part("image/png", b"invalid", filename="bad.png"),
            part("application/pdf", b"pdf", filename="file.pdf"),
        ],
    }
    text, images, warnings = await extract(p, None, "abc")
    assert text == "complete text" and len(images) == 1 and len(warnings) == 2
    text, _, _ = await extract(
        part("text/html", b'<p>Hello</p><a href="https://example.com">source</a>'), None, "abc"
    )
    assert "https://example.com" in text
    with pytest.raises(ValueError):
        await extract({"mimeType": "text/plain", "body": {"size": 20}}, None, "abc")


async def test_image_queue_owner_and_retry_does_not_repeat_uncertain(tmp_path):
    s, db, api, llm, n, rule = setup(tmp_path)
    m = mail("img")
    image = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(image, format="PNG")
    m["payload"] = {
        "mimeType": "multipart/mixed",
        "headers": m["payload"]["headers"],
        "parts": [
            m["payload"],
            {"mimeType": "image/png", "body": {"data": base64.urlsafe_b64encode(image.getvalue()).decode()}},
        ],
    }
    await n.gemini.capture(m)
    n.gemini.enqueue("img")
    assert any(r["message_format"] == "image" for r in rows(db))
    assert not allowed(s, db, {**rows(db)[0], "target_id": 901})
    with db.transaction() as c:
        c.execute("UPDATE outbox SET status='uncertain' WHERE message_format='image'")
        c.execute("UPDATE outbox SET status='failed' WHERE message_format='text'")
    n.gemini.enqueue("img", manual=True)
    assert [r["status"] for r in rows(db) if r["message_format"] == "image"] == ["uncertain"]
    assert all(r["status"] == "pending" for r in rows(db) if r["message_format"] == "text")


async def test_admin_auth_csrf_samples_preview_and_rule(env):
    async with client(env) as c:
        assert (await c.get("/api/gemini-mail")).status_code == 401
        headers = await login(c)
        body = {"enabled": False, "sender": "alice@example.com", "prefix": "[Gemini通知]"}
        assert (await c.post("/api/gemini-mail/config", json=body)).status_code == 403
        assert (await c.post("/api/gemini-mail/config", json=body, headers=headers)).status_code == 200
        assert (
            await c.post(
                "/api/gemini-mail/config", json={**body, "enabled": True, "sender": ""}, headers=headers
            )
        ).status_code == 400
        g = GeminiMail(env.s, env.db, None)
        await g.capture(mail("sample"))
        assert (await c.get("/api/gemini-mail/messages/sample")).json()["text"] == "结果"
        assert rows(env.db) == []
        assert (
            await c.post("/api/gemini-mail/refresh", json={"id": "sample-request"}, headers=headers)
        ).status_code == 200
        assert (
            await c.post("/api/gemini-mail/messages/sample/send", json={}, headers=headers)
        ).status_code == 409


async def test_image_dispatch_uses_owner_private_and_uncertain_not_replayed(env):
    from unittest.mock import AsyncMock
    from packages.core.notifications import Dispatcher
    from packages.core.napcat import SendUncertain

    save_config(env.db, 900, {"enabled": True, "sender": "alice@example.com", "prefix": "[Gemini通知]"})
    g = GeminiMail(env.s, env.db, None)
    m = mail("dispatch")
    image = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(image, format="PNG")
    m["payload"] = {
        "mimeType": "multipart/mixed",
        "headers": m["payload"]["headers"],
        "parts": [
            m["payload"],
            {"mimeType": "image/png", "body": {"data": base64.urlsafe_b64encode(image.getvalue()).decode()}},
        ],
    }
    await g.capture(m)
    g.enqueue("dispatch")
    transport = SimpleNamespace(
        ready=AsyncMock(return_value=True),
        send=AsyncMock(return_value={"message_id": 123}),
        _media_call=AsyncMock(side_effect=SendUncertain("unknown")),
    )
    dispatcher = Dispatcher(env.s, env.db, transport)
    await dispatcher.tick()
    await dispatcher.tick()
    if dispatcher.media_task:
        await dispatcher.media_task
    await dispatcher.tick()
    assert transport._media_call.await_count == 1
    assert transport._media_call.await_args.args[0] == "send_private_msg"
    assert transport._media_call.await_args.args[1]["user_id"] == 900
    assert [r["status"] for r in rows(env.db) if r["message_format"] == "image"] == ["uncertain"]
    await dispatcher.close()
    dispatcher = Dispatcher(env.s, env.db, transport)
    await dispatcher.tick()
    assert transport._media_call.await_count == 1
    await dispatcher.close()


async def test_missing_large_body_is_error_and_alternative_keeps_inline_images():
    from unittest.mock import AsyncMock

    api = SimpleNamespace(attachment=AsyncMock(return_value={}))
    with pytest.raises(ValueError):
        await extract(
            {"mimeType": "text/plain", "body": {"attachmentId": "missing", "size": 1000}}, api, "mid"
        )
    with pytest.raises(ValueError):
        await extract({"mimeType": "text/plain", "body": {"data": "YQ", "size": 2}}, api, "mid")
    image = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(image, format="PNG")
    p = {
        "mimeType": "multipart/alternative",
        "parts": [
            {"mimeType": "text/plain", "body": {"data": "dGV4dA"}},
            {
                "mimeType": "multipart/related",
                "parts": [
                    {"mimeType": "text/html", "body": {"data": "ZHVwbGljYXRl"}},
                    {
                        "mimeType": "image/png",
                        "body": {"data": base64.urlsafe_b64encode(image.getvalue()).decode()},
                    },
                ],
            },
        ],
    }
    text, images, warnings = await extract(p, api, "mid")
    assert text == "text" and len(images) == 1 and not warnings
