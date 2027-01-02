"""Real model routing with synthetic feed, store, reminder and mailbox inputs."""

from contextlib import closing
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.plugins import steam
from packages.core import personal_delivery
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_memory_store import GroupMemoryStore
from packages.core.media import MediaService
from packages.core.model_center import changes, pins
from packages.core.model_center.runtime import ModelRouter
from packages.core.semantic_memory import SemanticMemory
from services.ddl_reminder import ReminderService
from services.gmail_notifier.__main__ import _models
from services.steam_notifier.intros import GameIntros
from services.steam_notifier.queries import SteamResult
from test_ai_daily import app as app, NoImportantNews, edition
from test_tibo_editor import monitor as monitor, feed, post, response, service, status


def configure(s, db, task, name, **options):
    s.llm_model = "first"
    s.llm_summary_model = "second"
    s.llm_base_url = "https://not-used.invalid/v1"
    with db.transaction() as c:
        old = c.execute("SELECT config FROM model_routes WHERE task=?", (task,)).fetchone()
        row = dict(
            task=task,
            scope="global",
            before=json.loads(old[0]) if old else None,
            after=dict(provider="deepseek", model=name, **options),
        )
        return changes.save_record(c, s.bot_qq, {"routes": [row]}, task + name)


@pytest.fixture
def env(tmp_path):
    s = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900, allowed_groups="101")
    db = Database(s.database_path)
    llm = SimpleNamespace(configured=True, complete=AsyncMock())
    return SimpleNamespace(s=s, db=db, llm=llm, router=ModelRouter(s, db, original=llm))


async def test_ddl_override_still_needs_owner_and_confirmation(env):
    configure(env.s, env.db, "ddl.draft", "second")
    service = ReminderService(env.s, env.db, env.llm)
    env.llm.complete.return_value = json.dumps(
        dict(title="交作业", due_at="2035-08-01T12:00:00+08:00", remind_minutes=[0])
    )
    with env.router.activate(new_turn=True):
        assert "仅限主人" in await service.handle(200, "明天提醒")
        assert "待确认" in await service.handle(900, "八月一日交作业")
    env.llm.complete.assert_awaited_once()
    assert env.llm.complete.await_args.kwargs["model"] == "second"
    assert not service.list(900)


def test_gmail_only_uses_published_owner_identity_without_mutating_settings(env):
    isolated = env.s.model_copy(update={"bot_qq": 0})
    assert _models(isolated, env.db, env.llm) is None
    personal_delivery.install(env.s, env.db)
    models = _models(isolated, env.db, env.llm)
    assert models.bot == 800 and isolated.bot_qq == 0
    assert models.original is env.llm and models.app is None
    assert _models(isolated.model_copy(update={"owner_qq": 901}), env.db, env.llm) is None


async def test_daily_research_and_writer_retry_preserve_one_edition_policy(app):
    rev = configure(app.s, app.db, "daily.write", "first")
    revisions = []

    async def source(*args, **kwargs):
        revisions.append(pins.current())
        if len(revisions) == 1:
            raise NoImportantNews()
        return edition()

    app.source.side_effect = source
    with ModelRouter(app.s, app.db, original=app.llm).activate():
        assert await app.d.tick() == "waiting"
        configure(app.s, app.db, "daily.write", "second")
        app.clock.now += timedelta(minutes=18)
        assert await app.d.tick() == "queued"
    assert revisions == [rev, rev]
    assert app.llm.complete.await_args.kwargs["model"] == "first"


async def test_screen_and_review_resume_prior_model_without_screening_twice(monitor):
    e = monitor
    item = post("New feature now available.")
    feed(e, item)
    e.ds.configured = e.gpt.configured = True
    configure(e.settings, e.db, "tibo.screen", "first")
    revision = configure(e.settings, e.db, "tibo.review", "first")
    e.db.set_state(
        "model_catalog",
        "800:deepseek",
        {"models": [{"id": "first", "vision": True}, {"id": "second", "vision": True}]},
    )
    triage = e.ds.complete.side_effect
    calls = []

    async def reply(messages, **kwargs):
        calls.append((pins.current(), kwargs["model"]))
        if len(calls) == 1:
            return await triage(messages)
        if len(calls) == 2:
            raise TimeoutError
        return response(item, reason="not an announcement")

    e.ds.complete.side_effect = reply
    app = SimpleNamespace(llm=e.ds, chat=SimpleNamespace(gpt_llm=e.gpt))
    with ModelRouter(e.settings, e.db, app=app).activate():
        assert await e.svc.tick(force=True) == "model_error"
        configure(e.settings, e.db, "tibo.review", "second")
        e.now += 130
        assert await service(e).tick() == "ok"
    assert calls == [(revision, "first")] * 3
    e.gpt.complete.assert_not_awaited()
    with closing(e.db.connect()) as c:
        assert not c.execute("SELECT 1 FROM model_pins WHERE kind='tibo'").fetchone()


async def test_active_steam_query_uses_public_store_fields_and_cache_by_revision(env, monkeypatch):
    intros = GameIntros(env.s, env.db, llm=env.llm)
    game = dict(
        game_id="steam:123",
        title="模拟农场",
        short_description="经营农场，照顾动物。",
        intro="原商店简介",
        price=300,
        user_note="SECRET-USER-NOTE",
    )
    result = SteamResult("新游", [game])
    monkeypatch.setattr(steam, "read", AsyncMock(return_value=result))
    monkeypatch.setattr(SteamResult, "text", lambda self, timezone: self.games[0]["intro"])
    service = SimpleNamespace(intros=intros, queries=SimpleNamespace(permitted=lambda _: True))
    req = SimpleNamespace(bot_id=800, kind="private", target_id=900, user_id=900)
    ctx = SimpleNamespace(
        kind="private",
        request=req,
        settings=env.s,
        db=env.db,
        steam=service,
        router=SimpleNamespace(_permitted=lambda req: True),
    )
    env.llm.complete.return_value = json.dumps({"games": [{"id": "steam:123", "intro": "经营自己的农场。"}]})
    with env.router.activate():
        assert await steam.handle(ctx, "steam", "新游") == "原商店简介"
        assert not env.llm.complete.called
        for name in ("first", "second"):
            configure(env.s, env.db, "steam.intro", name)
            for _ in range(2):
                assert await steam.handle(ctx, "steam", "新游") == "经营自己的农场。"
    assert [call.kwargs["model"] for call in env.llm.complete.await_args_list] == ["first", "second"]
    material = str(env.llm.complete.await_args)
    assert "经营农场" in material and "SECRET-USER" not in material and "price" not in material
    assert intros.attach([game])[0]["intro"] == ""


async def test_steam_revocation_during_generation_drops_output(env):
    intros = GameIntros(env.s, env.db, llm=env.llm)
    configure(env.s, env.db, "steam.intro", "first")
    rows = [{"game_id": "1", "short_description": "模拟飞行", "title": "天空"}]
    allowed = [True]

    async def stop(*args, **kwargs):
        allowed[0] = False
        return '{"games":[{"id":"1","intro":"不应被缓存。"}]}'

    env.llm.complete.side_effect = stop
    with env.router.activate():
        assert await intros.for_query(rows, allowed=lambda: allowed[0]) is rows
    with closing(env.db.connect()) as c:
        assert not c.execute("SELECT 1 FROM state WHERE namespace LIKE 'steam_game_intro%'").fetchone()


async def test_local_inference_only_persists_fixed_metadata(env):
    media = MediaService(env.s, speech=SimpleNamespace(transcribe=AsyncMock(return_value="语音私密文本")))
    media._api_data = AsyncMock(return_value=(b"ID3secret-audio", None))
    encoder = SemanticMemory(GroupMemoryStore(env.s, env.db))
    encoder._encoder = SimpleNamespace(encode=lambda texts: [1])
    try:
        with env.router.activate():
            assert await media._voice(None) == "语音私密文本"
            assert await encoder._encode(["保密查询"], 1) == [1]
    finally:
        encoder.close()
    with closing(env.db.connect()) as c:
        rows = [dict(row) for row in c.execute("SELECT * FROM model_calls")]
    assert {row["task"] for row in rows} == {"local.embedding", "local.speech"}
    assert all(word not in str(rows) for word in ("语音私密文本", "secret-audio", "保密查询"))


async def test_qoder_notification_requires_explicit_model_and_live_allowance(env):
    candidate = SimpleNamespace(
        configured=True, complete=AsyncMock(return_value='{"clarification":"几点提交？"}')
    )
    rt = ModelRouter(env.s, env.db, original=env.llm, qoder=candidate)
    service = ReminderService(env.s, env.db, env.llm)
    env.llm.complete.return_value = '{"clarification":"原有模型"}'
    env.db.set_state("model_catalog", "800:qoder_cn", {"at": 1, "models": [{"id": "chosen"}]})
    env.db.set_state("model_probes", "800:qoder_cn", {"chosen": {"json": True}})
    with rt.activate(new_turn=True):
        assert "原有模型" in await service.handle(900, "提醒我交报告")
    candidate.complete.assert_not_awaited()
    with env.db.transaction() as c:
        changes.save_record(
            c,
            800,
            dict(
                routes=[
                    dict(
                        task="ddl.draft",
                        scope="global",
                        before=None,
                        after=dict(provider="qoder_cn", model="chosen"),
                    )
                ]
            ),
            "choose-qoder",
        )
    with rt.activate(new_turn=True):
        assert "暂时不可用" in await service.handle(900, "提醒我交报告")
        candidate.complete.assert_not_awaited()
        env.db.set_state("model_limits", "800", {"daily": 1, "hourly": 1})
        assert "暂时不可用" in await service.handle(900, "提醒保存 Authorization: Bearer fake-test-value")
        candidate.complete.assert_not_awaited()
        assert "几点提交" in await service.handle(900, "提醒我交报告")
        assert "暂时不可用" in await service.handle(900, "再次提醒我交报告")
    candidate.complete.assert_awaited_once()
    assert candidate.complete.await_args.kwargs["model"] == "chosen"
    with closing(env.db.connect()) as c:
        assert "fake-test-value" not in str([dict(r) for r in c.execute("SELECT * FROM model_calls")])


async def test_ddl_revocation_while_parsing_does_not_create_a_draft(env):
    configure(env.s, env.db, "ddl.draft", "second")

    async def revoke(*args, **kwargs):
        env.db.set_state("features", "ddl", False)
        return json.dumps(dict(title="待撤销", due_at="2035-08-01T12:00:00+08:00", remind_minutes=[0]))

    env.llm.complete.side_effect = revoke
    with env.router.activate(new_turn=True):
        assert "未执行" in await ReminderService(env.s, env.db, env.llm).handle(900, "提醒交作业")
    with closing(env.db.connect()) as c:
        assert not c.execute("SELECT 1 FROM ddl_drafts").fetchone()


async def test_daily_revocation_prevents_a_second_writer_or_backup(app):
    configure(app.s, app.db, "daily.write", "first")
    app.d.fallback_llm = SimpleNamespace(configured=True, complete=AsyncMock())

    async def disable(*args, **kwargs):
        app.db.set_state("features", "aidaily", False)
        return "invalid"

    app.llm.complete.side_effect = disable
    with ModelRouter(app.s, app.db, original=app.llm).activate():
        assert await app.d.tick() == "disabled"
    app.llm.complete.assert_awaited_once()
    app.d.fallback_llm.complete.assert_not_awaited()
    with closing(app.db.connect()) as c:
        assert not c.execute("SELECT 1 FROM outbox").fetchone()


async def test_tibo_uses_actual_backup_label_and_keeps_previous_screening(monitor):
    from packages.core.llm import LLMUnavailable

    e = monitor
    item = post("Public release update")
    feed(e, item)
    e.ds.configured = e.gpt.configured = True
    configure(
        e.settings,
        e.db,
        "tibo.review",
        "first",
        fallback="backup",
        backup_provider="deepseek",
        backup_model="second",
    )
    e.db.set_state(
        "model_catalog",
        "800:deepseek",
        {"models": [{"id": "first", "vision": True}, {"id": "second", "vision": True}]},
    )
    triage = e.ds.complete.side_effect

    async def reply(messages, **kwargs):
        if not kwargs.get("model"):
            return await triage(messages)
        if kwargs["model"] == "first":
            raise LLMUnavailable("synthetic outage")
        return response(item, reason="不构成新公告")

    e.ds.complete.side_effect = reply
    app = SimpleNamespace(llm=e.ds, chat=SimpleNamespace(gpt_llm=e.gpt))
    with ModelRouter(e.settings, e.db, app=app).activate():
        assert await e.svc.tick(force=True) == "ok"
        assert await service(e).tick(force=True) == "ok"
    assert "DeepSeek (second)" in status(e, item)["model"]
    assert [call.kwargs.get("model") for call in e.ds.complete.await_args_list] == [None, "first", "second"]
    e.gpt.complete.assert_not_awaited()


@pytest.mark.parametrize("mode,expected", [("wait", "waiting"), ("stop", "invalid")])
async def test_screen_failure_honors_explicit_wait_or_stop(monitor, mode, expected):
    e = monitor
    item = post("Synthetic public post")
    feed(e, item)
    e.ds.configured = e.gpt.configured = True
    configure(e.settings, e.db, "tibo.screen", "first", fallback=mode)
    e.ds.complete.side_effect = TimeoutError
    with ModelRouter(e.settings, e.db, original=e.ds).activate():
        assert await e.svc.tick(force=True) == "model_error"
    assert status(e, item)["status"] == expected
    e.gpt.complete.assert_not_awaited()


async def test_mailbox_route_switch_during_legacy_summary_cannot_publish_twice(env):
    from services.gmail_notifier.service import GmailError, GmailNotifier
    from test_gmail import FakeAPI, message, outbox

    env.s.gmail_enabled = True
    api = FakeAPI()
    notifier = GmailNotifier(env.s, env.db, env.llm, api, clock=lambda: 1000)
    assert await notifier.tick() == "baselined"
    api.ids, api.matches = ["new"], {"new"}
    api.message_data = {"new": message("new", "mail text " * 2000)}

    async def activate_queue(text):
        personal_delivery.install(env.s, env.db)
        return "旧投递方式"

    env.llm.summarize = AsyncMock(side_effect=activate_queue)
    with pytest.raises(GmailError, match="Owner routing changed"):
        await notifier.tick()
    assert not outbox(env.db)
    assert notifier._state(notifier.account)["history_id"] == "10"
    restarted = GmailNotifier(env.s, env.db, env.llm, api, clock=lambda: 1001)
    assert await restarted.tick() == "ok"
    assert await restarted.tick() == "ok"
    env.llm.summarize.assert_awaited_once()
    assert not outbox(env.db)
    with closing(env.db.connect()) as c:
        assert c.execute("SELECT count(*) FROM gmail_seen").fetchone()[0] == 1


async def test_admin_poster_reacquisition_uses_its_own_model_snapshot(env):
    import httpx
    from fastapi import FastAPI
    from PIL import Image
    from packages.core import top20_art, top20_posters
    from packages.core.cs_top20 import CsTop20Service
    from services.admin_web import top20

    env.s.cs_enabled = True
    env.s.chatgpt_search_dir = env.s.data_dir
    revision = configure(env.s, env.db, "cs.inspect", "first")
    env.db.set_state(
        "model_catalog",
        "800:deepseek",
        {"models": [{"id": "first", "vision": True}, {"id": "second", "vision": True}]},
    )
    app = FastAPI()
    top20.install(app, env.s, env.db, lambda: True)
    with env.db.transaction() as c:
        c.execute("INSERT INTO cs_top20_entries VALUES(2026,19,1,'foo','','',0,'',0)")
    path = "/api/workspace/top20-posters"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://local.invalid"
    ) as client:
        action = {"action": "retry", "group": 101, "year": 2026, "rank": 19}
        assert (await client.post(path, json=action)).status_code == 200
        configure(env.s, env.db, "cs.inspect", "second")
        assert (await client.post(path, json=action)).status_code == 409
    with closing(env.db.connect()) as c:
        assert pins.recall(c, 800, "top20_inspect", "2026:19") == revision
    url = "https://img-cdn.hltv.org/gallerypicture/fixture.jpg"
    raw = top20_art.jpeg(Image.new("RGB", (500, 500)))
    source = SimpleNamespace(
        fetch=AsyncMock(return_value=f'<div class="newstext-con"><img class="image" src="{url}"></div>'),
        scoreboard_asset=AsyncMock(return_value=(None, raw)),
    )
    info = dict(player="foo", rank=19, year=2026, alias="别名", comment="评语", layout="left65")
    env.llm.complete_message = AsyncMock(return_value={"content": json.dumps(info)})
    service = CsTop20Service(env.s, env.db, source=source)
    with env.router.activate():
        await top20_posters.tick(service, None)
        await top20_posters.tick(service, None)
    env.llm.complete_message.assert_awaited_once()
    assert env.llm.complete_message.await_args.kwargs["model"] == "first"
    with closing(env.db.connect()) as c:
        assert not c.execute("SELECT 1 FROM model_pins").fetchone()
        assert not c.execute("SELECT 1 FROM outbox").fetchone()


async def test_revoked_final_subscriber_cancels_pending_poster_before_model_use(env, monkeypatch):
    from packages.core import top20_posters
    from packages.core.cs_top20 import CsTop20Service

    env.s.cs_enabled = True
    configure(env.s, env.db, "cs.inspect", "first")
    service = CsTop20Service(env.s, env.db, source=None)
    service.subscribe(101)
    with env.db.transaction() as c:
        c.execute("INSERT INTO cs_top20_entries VALUES(2026,19,1,'foo','','',0,'',0)")
        top20_posters.schedule(c, 2026, 19, 101, service.clock(), bot=800)
    service.unsubscribe(101)
    fetch = AsyncMock()
    monkeypatch.setattr(top20_posters.art, "official", fetch)
    with env.router.activate():
        await top20_posters.tick(service, None)
    fetch.assert_not_awaited()
    with closing(env.db.connect()) as c:
        assert not c.execute("SELECT 1 FROM model_pins").fetchone()
        assert not c.execute("SELECT 1 FROM outbox").fetchone()
