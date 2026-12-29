"""Owner-only goals use an isolated SQLite DB and synthetic mailbox and HUB data."""

import asyncio
from contextlib import closing
import hashlib
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.core import goal_tools, mail_queue, mail_reader, personal_delivery, site_reader
from packages.core.agent_store import Stale
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.private_hybrid import private_scope
from services.ddl_reminder import ReminderService
from services.gmail_notifier.reader import ReadWorker
from services.site_reader.hub import table_data
from test_gmail import FakeAPI, message

SITE = dict(kind="site", account="a" * 32, target="notice")
GMAIL = dict(kind="gmail", target="from:alice@example.com subject:选课")
DDL = dict(kind="ddl", target="")
BOX = hashlib.sha256(b"owner@example.com").hexdigest()[:24]


@pytest.fixture
def app(tmp_path):
    s = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900, ddl_enabled=True)
    db = Database(s.database_path)
    personal_delivery.install(s, db)
    db.execute_script(goal_tools.SCHEMA)
    mail_queue.bind_account(db, s, BOX)
    db.set_state("features", "gmail", False)
    db.set_state(
        site_reader.NS,
        private_scope(s),
        {
            SITE["account"]: dict(
                account=SITE["account"],
                targets=["notice", "grade"],
                status="active",
                credential="secret-handle",
            )
        },
    )
    return SimpleNamespace(settings=s, db=db, store=SimpleNamespace(clock=time.time))


def goal_for(app, *sources):
    grants = goal_tools.validate(app.settings, app.db, list(sources), time.time())
    assert goal_tools.inputs(grants) == list(sources)
    return dict(
        bot=800,
        owner=900,
        id="1234abcd00",
        epoch=3,
        run=1,
        lease="run-1",
        version=2,
        starts=time.time() - 60,
        ends=time.time() + 3600,
        state="running",
        spec={"sources": grants},
    )


def read(app, goal, checkpoint=None, **kwargs):
    return goal_tools.read(
        app, goal, 0, goal["spec"]["sources"][0], checkpoint, lambda: True, AsyncMock(), **kwargs
    )


@pytest.mark.parametrize(
    "invalid",
    [
        dict(GMAIL, mailbox="other"),
        dict(GMAIL, target=""),
        dict(GMAIL, target="in:inbox"),
        dict(GMAIL, target="subject:foo OR bar"),
        dict(GMAIL, target="from:alice"),
        dict(GMAIL, target="from:a@example.org subject:"),
        dict(GMAIL, attachment="yes"),
        dict(SITE, target="grade"),
        dict(SITE, target="credit"),
        dict(SITE, account="b" * 32),
        dict(SITE, url="https://example.org"),
        dict(DDL, owner="8"),
        dict(DDL, target="other"),
    ],
)
def test_reject_unsafe_or_unbound_goal_tools(app, invalid):
    with pytest.raises(ValueError):
        goal_for(app, invalid)


def test_goal_grants_do_not_revive_after_account_or_switch_change(app):
    source = goal_for(app, GMAIL, DDL)["spec"]["sources"]
    with closing(app.db.connect()) as c:
        assert all(goal_tools.allowed(c, app.settings, r) for r in source)
        mail_queue.bind_account(app.db, app.settings, "other")
        mail_queue.bind_account(app.db, app.settings, BOX)
        assert not goal_tools.allowed(c, app.settings, source[0])
        assert goal_tools.allowed(c, app.settings, source[1])
        renewed = goal_for(app, GMAIL)["spec"]["sources"][0]
        for value in (False, True):
            app.db.set_state("personal_delivery", "800:900", {"mail_read": value})
            app.db.set_state("features", "ddl", value)
        assert not goal_tools.allowed(c, app.settings, renewed)
        assert not goal_tools.allowed(c, app.settings, source[1])


async def test_hub_uses_only_bound_columns_and_returns_opaque_checkpoint(app, monkeypatch):
    goal = goal_for(app, SITE)
    records = table_data(
        "notice",
        [
            [
                ["标题", "发布日期", "通知内容", "学号"],
                ["选课", "2026-12-15", "截止 12月22日17:00", "U1234567"],
            ]
        ],
        b"key",
    )
    collect = AsyncMock(return_value=records)
    monkeypatch.setattr(site_reader, "collect", collect)
    rows, checkpoint = await read(app, goal)
    assert rows[0]["date"] == "2026-12-15 00:00" and rows[0]["title"] == "选课"
    assert collect.await_args.args[-1] == SITE
    assert "U1234567" not in str(rows) and "选课" not in str(checkpoint)
    assert not (await read(app, goal, checkpoint))[0]
    with pytest.raises(Stale):
        await goal_tools.read(
            app, goal, 0, dict(goal["spec"]["sources"][0], target="grade"), {}, lambda: True, None
        )
    app.db.set_state(site_reader.NS, private_scope(app.settings), {})
    with pytest.raises(Stale):
        await read(app, goal)
    assert collect.await_count == 2


async def test_ddl_reads_only_active_owner_reminders(app):
    ReminderService(app.settings, app.db).create(900, "选课", time.time() + 50000)
    with app.db.transaction() as c:
        c.execute("""INSERT INTO ddl_reminders(owner_id,title,due_at,created_at,updated_at,remind_minutes)
        VALUES(901,'其他主人',1000,0,0,'[]')""")
    goal = goal_for(app, DDL)
    rows, checkpoint = await read(app, goal)
    assert [r["title"] for r in rows] == ["选课"]
    assert "选课" not in str(checkpoint)
    assert not (await read(app, goal, checkpoint))[0]


@pytest.fixture
def inbox(app, monkeypatch):
    import packages.core

    goal = goal_for(app, GMAIL)

    # The scheduler lease is the only fake. The reader and Gmail worker share a real queue.
    def current(c, s, claim, now):
        return (
            goal["state"] == "running"
            and goal["starts"] <= now < goal["ends"]
            and all(claim.get(k) == goal[k] for k in ("id", "version", "epoch", "lease", "run"))
        )

    monkeypatch.setattr(packages.core, "goal_store", SimpleNamespace(current=current), raising=False)
    with app.db.transaction() as c:
        c.execute("CREATE TABLE agent_goals(id,bot,owner,spec)")
        c.execute("INSERT INTO agent_goals VALUES(?,?,?,?)", (goal["id"], 800, 900, json.dumps(goal["spec"])))
    api = FakeAPI()
    for mid in ("valid", "wrong", "sender", "archive", "attachment"):
        data = message(mid, "私有正文，截止12月30日17:00", timestamp=int(time.time()))
        data["payload"]["headers"][1]["value"] = "选课通知" if mid != "wrong" else "无关邮件"
        api.message_data[mid] = data
    api.message_data["sender"]["payload"]["headers"][0]["value"] = "alice@example.com <eve@example.org>"
    api.message_data["archive"]["labelIds"] = []
    api.message_data["attachment"]["payload"].update(filename="answer.txt", body={"attachmentId": "file"})
    api.metadata = AsyncMock(side_effect=api.message_data.__getitem__)
    api.attachment = AsyncMock(side_effect=AssertionError)
    api.patrol_page = AsyncMock(return_value={"messages": [{"id": key} for key in api.message_data]})
    worker = ReadWorker(app.settings.model_copy(update={"bot_qq": 0}), app.db, api)
    return goal, worker, api


async def _round(app, goal, worker, checkpoint=None):
    async with asyncio.timeout(5):
        request = asyncio.create_task(read(app, goal, checkpoint))
        await asyncio.sleep(0)
        if request.done():
            return await request
        with closing(app.db.connect()) as c:
            row = c.execute("SELECT * FROM mail_reads").fetchone()
            assert row["expires"] - row["created"] <= 3600 and not row["notify"]
            assert not mail_reader.read(c, app.settings, row["id"])
        await worker.tick()
        return await request


async def test_gmail_matching_body_attachments_and_expiry(app, inbox):
    goal, worker, api = inbox
    rows, mark = await _round(app, goal, worker)
    api.patrol_page.assert_awaited_once_with('in:inbox from:alice@example.com subject:"选课"', "")
    assert api.message_calls == ["valid", "attachment"]
    assert "私有正文" in rows[0]["text"] and "私有正文" not in str(mark)
    assert rows[1]["attachment_only"] and "单独确认" in rows[1]["text"]
    assert not api.attachment.called and not app.db.get_state("features", "gmail")
    assert not (await _round(app, goal, worker, mark))[0] and api.message_calls == ["valid", "attachment"]
    with closing(app.db.connect()) as c:
        for table in ("mail_reads", "personal_mail", "outbox"):
            assert not c.execute(f"SELECT 1 FROM {table}").fetchone()


@pytest.mark.parametrize("fence", ["switch", "pause", "lease", "revoke"])
async def test_gmail_checks_grant_between_metadata_and_body(app, inbox, fence):
    goal, worker, api = inbox

    async def interrupt(mid):
        if fence == "switch":
            mail_queue.bind_account(app.db, app.settings, "another")
        elif fence == "pause":
            goal["state"] = "paused"
        elif fence == "lease":
            goal["lease"] = "new"
        else:
            app.db.set_state("personal_delivery", "800:900", {"mail_read": False})
        return api.message_data[mid]

    api.metadata.side_effect = interrupt
    with pytest.raises(Stale):
        await _round(app, goal, worker)
    assert not api.message_calls and not api.attachment.called


async def test_gmail_recovers_expired_cursor_only_against_verified_boundary(app, inbox):
    from services.gmail_notifier.client import GmailError

    goal, worker, api = inbox

    def batch(mid, token=""):
        return {"messages": [{"id": mid}], "nextPageToken": token}

    api.patrol_page.side_effect = [
        batch("wrong"),
        batch("valid", "p2"),
        GmailError("Gmail HTTP 400"),
        batch("valid", "again"),
        batch("attachment", "p3"),
        batch("wrong"),
    ]
    progress = None
    for _ in range(5):
        _, progress = await _round(app, goal, worker, progress)
    assert not progress.get("token")
    assert [call.args[-1] for call in api.patrol_page.await_args_list] == ["", "", "p2", "", "again", "p3"]
    assert api.message_calls == ["valid", "attachment"]


async def test_goals_preview_expiry_and_health_use_no_remote_model(app, monkeypatch):
    from packages.core import patrol_private

    goal = goal_for(app, dict(kind="health", target="abnormal"))
    collect = AsyncMock(
        return_value=[
            dict(key="1", title="服务", text="异常", date="", url="", abnormal=True),
            dict(key="2", title="队列", text="正常", date="", url="", abnormal=False),
        ]
    )
    monkeypatch.setattr(patrol_private, "collect", collect)
    with pytest.raises(Stale):
        await read(app, goal, preview=True)
    rows, _ = await read(app, goal)
    assert [r["title"] for r in rows] == ["服务"]
    goal["ends"] = time.time() - 1
    with pytest.raises(Stale):
        await read(app, goal)
    assert collect.await_count == 1
    assert "2029至2030学年" in goal_tools.safe_text("2029-2030学年第二学期", app.settings, 100)


async def test_gmail_expired_oauth_reported_separately(app, inbox):
    from packages.core.goal_mail import MailExpired

    goal, worker, api = inbox
    api.authorized = False
    with pytest.raises(MailExpired):
        await _round(app, goal, worker)
    assert not api.message_calls and not api.patrol_page.called
