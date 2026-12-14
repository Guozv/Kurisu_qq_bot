import asyncio
import json

import pytest

from apps.qqbot.router import Request, Router
from packages.core.chat import ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_context import GroupLine

GROUP = ConversationScope(800, "group", 100)


def group(text, member=901, room=100):
    return Request(800, member, "group", room, text, nickname="同名", message_id=71)


def private(text):
    return Request(800, 900, "private", 900, text)


def read(db):
    with db.transaction() as conn:
        return conn.execute("SELECT * FROM conversations WHERE scope=?", (GROUP.key,)).fetchone()


@pytest.fixture
def router(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, owner_qq=900, bot_qq=800, allowed_groups="100,200")
    db = Database(settings.database_path)
    service = Router(settings, db)
    members = []
    history = []
    for uid in (901, 902):
        service.chat.recent_inputs.remember(GROUP, uid, "42", ("only-" + str(uid),))
        members.append({"speaker_id": uid, "speaker_name": "同名", "summary": str(uid)})
        history.extend([{"role": "user", "content": GroupLine(uid, "同名", str(uid)).envelope(),
                         "image_ids": ["a" * 64, str(uid)[-1] * 64]},
                        {"role": "assistant", "content": "答" + str(uid)}])
    summary = {"version": 1, "members": members, "unattributed": "旧档案"}
    with db.transaction() as conn:
        conn.execute("INSERT INTO conversations VALUES(?,?,?,?)", (GROUP.key, json.dumps(summary),
                                                                    json.dumps(history), 123))
        for c in "a12":
            conn.execute("INSERT INTO chat_images VALUES(?,?,?,1,unixepoch(),unixepoch())",
                         (GROUP.key, c * 64, "image/png"))
    return service


@pytest.mark.parametrize("text", ["#reset", "#memory reset", "#清空记忆", "#reset group 123", "#reset 902"])
async def test_no_implicit_group_deletion(router, text):
    before = read(router.db)
    assert "主人" in await router.handle(group(text))
    assert read(router.db) == before and router.resets.pending == {}
    assert router.db.get_state("group_context_reset", GROUP.key) is None


async def test_personal_reset_keeps_shared_images_other_associations_and_legacy_records(router):
    assert "已清空你" in await router.handle(group("#memory reset me"))
    row = read(router.db)
    data = json.loads(row["summary"])
    assert data["unattributed"] == "旧档案" and [m["speaker_id"] for m in data["members"]] == [902]
    assert row["updated_at"] == 123 and "901" not in row["messages"]
    assert json.loads(row["messages"])[1]["content"] == "答902"
    with router.db.transaction() as conn:
        assert {r[0] for r in conn.execute("SELECT image_id FROM chat_images")} == {"a" * 64, "2" * 64}
    assert router.chat.recent_inputs.get(GROUP, 901, "42") == ()
    assert router.chat.recent_inputs.get(GROUP, 902, "42") == ("only-902",)
    assert router.db.get_state("group_context_reset", GROUP.key) is None


async def test_owner_must_confirm_in_same_group_once(router):
    response = await router.handle(group("#清空记忆", 900))
    assert "群 100" in response and "90 秒" in response
    confirm = "#memory reset group " + response.split()[-1]
    assert "无效" in await router.handle(group(confirm, 900, 200))
    assert "主人" in await router.handle(group(confirm))
    assert "无效" in await router.handle(group(confirm + "假", 900))
    assert read(router.db)
    assert "已清空群 100" in await router.handle(group(confirm, 900))
    assert read(router.db) is None
    assert "无效" in await router.handle(group(confirm, 900))
    assert router.db.get_state("group_context_reset", GROUP.key)["message_id"] == "71"


async def test_expired_or_revoked_grant_cannot_be_used_after_waiting_for_lock(router):
    grant = "#group grant-reset 100 901"
    assert "私聊" in await router.handle(group(grant, 900))
    assert "已授予" in await router.handle(private(grant))
    assert "主人" in await router.handle(group("#reset", room=200))
    code = (await router.handle(group("#reset"))).split()[-1]
    router.resets.pending[GROUP.key, 901] = (0, code)
    assert "无效" in await router.handle(group("#memory reset group " + code))
    code = (await router.handle(group("#reset"))).split()[-1]
    async with router.chat.lock(GROUP):
        task = asyncio.create_task(router.handle(group("#memory reset group " + code)))
        await asyncio.sleep(0)
        assert "已撤销" in await router.handle(private("#group revoke-reset 100 901"))
    assert "无效" in await task
    assert read(router.db)
    await router.handle(private(grant))
    await router.handle(private("#group remove 100"))
    await router.handle(private("#group allow 100"))
    assert "主人" in await router.handle(group("#reset"))
    await router.handle(private(grant))
    code = (await router.handle(group("#reset"))).split()[-1]
    assert "已清空群" in await router.handle(group("#memory reset group " + code))
