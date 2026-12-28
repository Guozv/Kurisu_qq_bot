"""Synthetic private message history only: never use a real QQ account here."""

from contextlib import closing
import hashlib
import time
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.personal import PersonalAgent
from packages.core import agent_mode, pdf_delivery, personal_delivery
from packages.core.file_reference import install, resolve_qq
from packages.core.profile_memory import ProfileError
from test_admin_management import env as env
from test_private_documents import req

FID = "opaque-id-for-test-only"


def message(mid, at, *, fid=None, user=800, text="[文件]"):
    payload = {"type": "text", "data": {"text": text}}
    if fid:
        payload = {
            "type": "file",
            "data": {"file_id": fid, "name": "合成材料.pdf", "url": "https://file.qq.com/?auth=fake"},
        }
    return dict(
        message_id=mid,
        time=at,
        message_type="private",
        self_id="800",
        target_id=900 if user == 800 else 800,
        sender={"user_id": str(user)},
        user_id=user,
        message=[payload],
    )


@pytest.fixture
def fx(env):
    app = PersonalAgent(env.router)
    env.lib = lib = app.memory.library
    install(env.db)
    doc = lib.add("手册.pdf", b"%PDF-test", reply=12)
    with env.db.transaction() as c:
        c.execute("update private_documents set status='ready' where id=?", (doc["id"],))
        cfg = lib._require(c)
        ctx = dict(
            scope=lib.scope,
            mode_revision=agent_mode.current(c, lib.s)["revision"],
            project_pin=cfg["active"],
            policy_revision=cfg["revision"],
            documents=[{"id": doc["id"], "version": doc["version"]}],
        )
        token = pdf_delivery.enqueue(lib, 455, doc, [2, 3], "合成材料.pdf", b"%PDF-abc", context=ctx, conn=c)
        row = c.execute("select * from outbox where body=?", (token,)).fetchone()
        env.at = at = int(time.time()) - 3000
        c.execute("update outbox set status='sent' where body=?", (token,))
        personal_delivery.acknowledged(env.db, c, row, hashlib.sha256(FID.encode()).hexdigest())
        c.execute("UPDATE personal_receipts SET at=?", (at,))
    env.target = message("23", str(at))
    env.sent = message(44, at, fid=FID)
    env.earlier = message(12, at - 100, user=900, fid="original")
    env.ref = dict(kind="artifact", id=token[:24], at=at)
    env.incoming = message(84, at + 3000, user=900, text="根据这个选课")
    env.items = [env.sent, env.incoming]

    async def call(action, params, **kwargs):
        if action == "get_msg":
            return env.target
        assert action == "get_friend_msg_history"
        assert params == {"user_id": 900, "count": 50, "parse_mult_msg": False}
        return {"messages": env.items}

    env.gateway = AsyncMock()
    env.gateway.call.side_effect = call
    return env


def resolve(fx, mid=23, **opts):
    r = req("这个", reply_message_id=mid, message_time=fx.at + 3000)
    for key, value in opts.items():
        setattr(r, key, value)
    return resolve_qq(fx.lib, fx.gateway, r, implicit=mid is None)


async def test_placeholder_links_different_mid_only_through_private_receipt(fx):
    assert await resolve(fx) == fx.ref
    with closing(fx.db.connect()) as c:
        aliases = [tuple(row) for row in c.execute("select * from owner_file_replies")]
        assert {a[1] for a in aliases} == {"23", "44"}
        assert FID not in str(aliases) and "auth=" not in str(aliases)
    fx.gateway.call.reset_mock()
    assert await resolve(fx) == await resolve(fx, 44) == fx.ref
    fx.gateway.call.assert_not_awaited()
    fx.lib.change(1, 1, "delete")
    with closing(fx.db.connect()) as c:
        assert not c.execute("select * from owner_file_replies").fetchone()
    with pytest.raises(ProfileError):
        await resolve(fx)


async def test_original_owner_message_wins_without_qq(fx):
    ref = await resolve(fx, "12")
    assert (ref["kind"], ref["id"], ref["version"]) == ("document", 1, 1)
    fx.gateway.call.assert_not_awaited()


@pytest.mark.parametrize("source", ["quoted", "history", "exact_history"])
async def test_exact_handle_without_alias(fx, source):
    if source == "quoted":
        fx.target = fx.sent
    elif source == "history":
        fx.target = None
    else:
        fx.target["message_id"] = 44
    assert await resolve(fx, 44) == fx.ref
    assert fx.gateway.call.await_count == (1 if source == "quoted" else 2)


@pytest.mark.parametrize("reverse", [True, False])
async def test_implicit_after_fifty_minutes_only_without_topic_change(fx, reverse):
    fx.items.insert(0, fx.earlier)
    if reverse:
        fx.items.reverse()
    assert await resolve(fx, None) == fx.ref
    fx.items.append(message(71, fx.at + 100, user=900, text="新话题"))
    assert await resolve(fx, None) is None
    fx.items = [fx.earlier, fx.incoming]
    ref = await resolve(fx, None)
    assert ref["kind"] == "document"


@pytest.mark.parametrize(
    "change",
    [
        {"self_id": 803},
        {"user_id": 803},
        {"sender": {"user_id": "999"}},
        {"sender_user_id": "999"},
        {"target_id": "801"},
        {"peer_id": 999},
        {"message_type": "group"},
        {"group_id": 101},
        {"message_id": False},
    ],
)
@pytest.mark.parametrize("place", ["target", "sent"])
async def test_scope_and_peer_must_match_before_aliasing(fx, change, place):
    getattr(fx, place).update(change)
    with pytest.raises(ProfileError):
        await resolve(fx)
    with closing(fx.db.connect()) as c:
        assert not c.execute("select * from owner_file_replies").fetchone()


@pytest.mark.parametrize(
    "action",
    ["mid", "stamp", "digest", "typed", "owned", "multiple", "expired", "source", "receipt", "project"],
)
async def test_wrong_or_missing_proof_never_falls_back_to_original(fx, action):
    if action == "mid":
        fx.target.update(message_id=999)
    elif action == "stamp":
        fx.sent.update(time=fx.at + 1)
    elif action == "digest":
        fx.sent["message"][0]["data"]["file_id"] = "unknown"
    elif action == "typed":
        fx.target = message(23, fx.at, user=900)
    elif action == "owned":
        fx.sent = message(44, fx.at, user=900, fid=FID)
        fx.items = [fx.sent]
    elif action == "multiple":
        fx.items.append(message(77, fx.at, fid="unverified"))
    elif action == "expired":
        with fx.db.transaction() as c:
            c.execute("update owner_artifacts set expires=1")
    elif action == "source":
        fx.lib.change(1, 1, "save")
    elif action == "receipt":
        with fx.db.transaction() as c:
            c.execute("delete from personal_receipts")
    elif action == "project":
        fx.lib.memory.project("create", name="学业")
        fx.lib.memory.project("switch", project=1)
    with pytest.raises(ProfileError):
        await resolve(fx)


@pytest.mark.parametrize("change", [{"kind": "group"}, {"user_id": 801}, {"bot_id": 801}, {"target_id": 801}])
async def test_owner_only(fx, change):
    assert not await resolve(fx, **change)
    fx.gateway.call.assert_not_awaited()


@pytest.mark.parametrize("delta", [0, 1])
async def test_multiple_adjacent_files_must_be_disambiguated(fx, delta):
    fx.items.append(message(65, fx.at - delta, fid="another"))
    with pytest.raises(ProfileError, match="多个"):
        await resolve(fx, None)


async def test_concurrent_authorization_change_discards_lookup(fx):
    async def change(action, *a, **kw):
        if action == "get_msg":
            return fx.target
        fx.lib.memory.configure({"documents": False})
        fx.lib.memory.configure({"documents": True})
        return {"messages": fx.items}

    fx.gateway.call.side_effect = change
    with pytest.raises(ProfileError):
        await resolve(fx)
    with closing(fx.db.connect()) as c:
        assert not c.execute("select * from owner_file_replies").fetchone()


async def test_historical_text_or_image_is_not_an_artifact(fx):
    fx.target["message"] = [{"type": "image", "data": {"file": FID}}]
    assert await resolve(fx) is None
    fx.target = message(23, fx.at, text="对话中提到[文件]")
    assert await resolve(fx) is None


async def test_sender_ids_and_string_peers(fx):
    fx.target.update(target_id="900", sender_user_id="800")
    del fx.sent["user_id"]
    del fx.sent["target_id"]
    fx.sent.update(self_id=800, sender_user_id=800)
    assert await resolve(fx) == fx.ref


async def test_implicit_multiple_originals_plus_export_are_not_unique(fx):
    fx.items = [message(9, fx.at - 200, user=900, fid="older"), fx.earlier, fx.sent, fx.incoming]
    with pytest.raises(ProfileError, match="多个"):
        await resolve(fx, None)
