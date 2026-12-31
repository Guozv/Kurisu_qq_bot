"""Exercise the real admin queue and delivery log with in-memory QQ transport."""

import base64
import io
import json
import time
from contextlib import closing
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from apps.qqbot import transport
from packages.core import napcat
from packages.core.admin_management import process
from packages.core.profile_memory import ProfileError
from packages.core.stickers import AUTO_TTL, _digest
from test_admin_management import env as env
from test_admin_workspace import directory, run


@pytest.fixture
def panel(env, monkeypatch):
    directory(env)
    client = AsyncMock()
    client.call.return_value = {"message_id": 98765}
    monkeypatch.setattr(napcat, "NapCatClient", lambda settings: client)
    env.client = client
    out = io.BytesIO()
    Image.new("RGB", (8, 8), "teal").save(out, format="PNG")
    env.image = out.getvalue()
    yield env
    with closing(env.db.connect()) as conn:
        assert not conn.execute("SELECT 1 FROM outbox").fetchone()


def add(panel, scope="800:group:101", name="测试表情"):
    with panel.db.transaction() as conn:
        return panel.router.stickers._save(conn, scope, name, "开心", True, image=panel.image)


def params(identifier, gid=101):
    return {"group": str(gid), "sticker": str(identifier)}


def no_artifacts(panel):
    with closing(panel.db.connect()) as conn:
        assert not conn.execute("SELECT 1 FROM admin_artifacts").fetchone()
        assert not conn.execute("SELECT 1 FROM admin_jobs WHERE instr(result_data, 'base64')>0").fetchone()


@pytest.mark.parametrize(
    "scope,gid",
    [
        ("800:private:900", 0),
        ("800:group:101", 101),
        ("800:global", 102),
        ("800:global", 0),
    ],
)
async def test_exact_sticker_confirmed_and_sent_once(panel, scope, gid):
    identifier = add(panel, scope)
    key = "send-sticker-same-id"
    body = params(identifier, gid)
    with pytest.raises(ProfileError) as denied:
        panel.store.submit(key, "ui.sticker.send", body)
    assert denied.value.status == 409
    result = await run(panel, "ui.sticker.send", body, key, True)
    assert result["state"] == "done" and result["data"] == {"group_id": str(gid)}
    assert panel.store.submit(key, "ui.sticker.send", body, True)["state"] == "done"
    with pytest.raises(ProfileError):
        panel.store.submit(key, "ui.sticker.send", params(identifier, 101 if not gid else 0), True)
    await process(panel.router)
    panel.client.call.assert_awaited_once_with(
        "send_group_msg" if gid else "send_private_msg",
        {
            "group_id" if gid else "user_id": gid or 900,
            "message": [
                {
                    "type": "image",
                    "data": {"file": "base64://" + base64.b64encode(panel.image).decode(), "sub_type": 1},
                }
            ],
        },
    )
    panel.client.close.assert_awaited_once()
    with closing(panel.db.connect()) as conn:
        row = conn.execute("SELECT scope,state,receipts FROM chat_deliveries").fetchone()
        assert row["scope"] == (f"800:group:{gid}" if gid else "800:private:900")
        assert row["state"] == "sent" and json.loads(row["receipts"]) == ["98765"]
    no_artifacts(panel)


@pytest.mark.parametrize(
    "scope,gid",
    [
        ("800:private:900", 101),
        ("800:group:101", 0),
        ("800:group:101", 102),
        ("800:private:901", 0),
        ("801:global", 101),
        ("800:global", 103),
    ],
)
async def test_wrong_scope_never_falls_back_to_numeric_name(panel, scope, gid):
    identifier = add(panel, scope)
    if scope != "800:global":
        add(panel, "800:global", str(identifier))
    result = await run(panel, "ui.sticker.send", params(identifier, gid), confirmed=True)
    assert result["state"] == "failed"
    panel.client.call.assert_not_awaited()
    no_artifacts(panel)


@pytest.mark.parametrize(
    "change", ["deleted", "disabled", "blacklisted", "revoked", "expired", "invalid_digest", "face"]
)
async def test_queued_sticker_rechecks_source_and_grant(panel, change):
    identifier = add(panel)
    key = "send-after-change"
    panel.store.submit(key, "ui.sticker.send", params(identifier), True)
    if change == "disabled":
        panel.db.set_state("features", "sticker", False)
    elif change == "blacklisted":
        panel.router.blacklist.add(900, 101)
    elif change == "revoked":
        panel.db.set_state("access", "groups", [102])
    elif change == "deleted":
        with panel.db.transaction() as conn:
            conn.execute("DELETE FROM sticker_assets WHERE id=?", (identifier,))
        add(panel, "800:global", str(identifier))
    elif change == "expired":
        with panel.db.transaction() as conn:
            conn.execute(
                "UPDATE sticker_assets SET manual=0,seen_at=? WHERE id=?",
                (time.time() - AUTO_TTL - 60, identifier),
            )
    elif change == "face":
        with panel.db.transaction() as conn:
            conn.execute("UPDATE sticker_assets SET image=NULL,face_id='14' WHERE id=?", (identifier,))
    else:
        with panel.db.transaction() as conn:
            conn.execute("UPDATE sticker_assets SET digest='old' WHERE id=?", (identifier,))
    await process(panel.router)
    assert panel.store.job(key)["state"] == "failed"
    panel.client.call.assert_not_awaited()
    no_artifacts(panel)


@pytest.mark.parametrize(
    "change",
    [
        "scope",
        "bytes",
        "digest",
        "replace",
        "deleted",
        "disabled",
        "revoked",
        "owner",
        "bot",
        "target",
        "blacklisted",
    ],
)
async def test_revocation_between_transport_check_and_submission(panel, monkeypatch, change):
    identifier = add(panel)
    original = transport.send_reply

    async def intercept(log, scope, req, answer, send, allowed, **options):
        assert allowed()

        async def race(message, **kwargs):
            # send_reply has already checked allowed(). Revoke just before the adapter call.
            if change == "disabled":
                panel.db.set_state("features", "sticker", False)
            elif change == "revoked":
                panel.db.set_state("access", "groups", [102])
            elif change == "blacklisted":
                panel.router.blacklist.add(900, 101)
            elif change == "owner":
                panel.s.owner_qq = 901
            elif change == "bot":
                panel.s.bot_qq = 801
            elif change == "target":
                req.target_id = 102
            else:
                with panel.db.transaction() as conn:
                    if change == "scope":
                        conn.execute("UPDATE sticker_assets SET scope='800:global' WHERE id=?", (identifier,))
                    elif change == "bytes":
                        conn.execute(
                            "UPDATE sticker_assets SET image=? WHERE id=?", (panel.image[::-1], identifier)
                        )
                    elif change == "digest":
                        conn.execute("UPDATE sticker_assets SET digest='other' WHERE id=?", (identifier,))
                    elif change == "replace":
                        changed = panel.image[::-1]
                        conn.execute(
                            "UPDATE sticker_assets SET digest=?,image=? WHERE id=?",
                            (_digest(changed), changed, identifier),
                        )
                    else:
                        conn.execute("DELETE FROM sticker_assets WHERE id=?", (identifier,))
            try:
                return await send(message, **kwargs)
            finally:
                panel.s.owner_qq, panel.s.bot_qq = 900, 800

        return await original(log, scope, req, answer, race, allowed, **options)

    monkeypatch.setattr(transport, "send_reply", intercept)
    result = await run(panel, "ui.sticker.send", params(identifier), confirmed=True)
    assert result["state"] == "failed"
    panel.client.call.assert_not_awaited()
    panel.client.close.assert_awaited_once()
    no_artifacts(panel)


@pytest.mark.parametrize(
    "failure,expected",
    [
        (napcat.SendRejected("refused"), "failed"),
        (napcat.SendUncertain("unknown"), "uncertain"),
        (TimeoutError(), "uncertain"),
        (None, "uncertain"),
    ],
)
async def test_failed_or_unknown_delivery_never_replays(panel, failure, expected):
    identifier = add(panel)
    if failure is None:
        panel.client.call.return_value = {}
    else:
        panel.client.call.side_effect = failure
    for _ in range(2):
        result = await run(panel, "ui.sticker.send", params(identifier), confirmed=True)
        assert result["state"] == expected
    panel.client.call.assert_awaited_once()
    panel.client.close.assert_awaited_once()
    no_artifacts(panel)


async def test_unattributed_previews_remain_unsendable(panel):
    with panel.db.transaction() as conn:
        payload = {"text": "", "image": base64.b64encode(panel.image).decode()}
        conn.execute(
            "INSERT INTO admin_artifacts VALUES(800,'fixture','preview',?,?)",
            (json.dumps(payload).encode(), time.time()),
        )
    result = await run(panel, "ui.artifact.send", {"artifact": "fixture", "group": "101"}, confirmed=True)
    assert result["state"] == "failed" and result["data"]["status"] == 409
    panel.client.call.assert_not_awaited()


async def test_query_preview_can_still_be_sent_explicitly(panel):
    panel.router.image_search.reply = AsyncMock(return_value="仅用于测试的预览")
    result = await run(panel, "ui.query", {"kind": "image_search", "query": "合成测试", "group": "101"})
    panel.client.call.assert_not_awaited()
    result = await run(
        panel,
        "ui.artifact.send",
        {"artifact": result["data"]["artifact_id"], "group": "101"},
        "send-query",
        True,
    )
    assert result["state"] == "done"
    panel.client.call.assert_awaited_once_with(
        "send_group_msg",
        {"group_id": 101, "message": [{"type": "text", "data": {"text": "仅用于测试的预览"}}]},
    )
