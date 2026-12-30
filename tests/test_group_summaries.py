"""Offline conversation compaction, privacy, snapshot and revocation regressions."""

import asyncio
import json
import time
from contextlib import closing

import pytest

from packages.chat.context import load_history
from packages.chat.group_summaries import GroupSummaryRunner
from packages.core import chat_runtime
from packages.core.chat import ConversationScope, PreparedTurn
from packages.core.group_context import GroupLine
from test_autoreply import FakeClock, _make_router
from test_image_context_chat import cache_rows, image_for

GROUP = ConversationScope(800, "group", 101)
SECOND = ConversationScope(800, "group", 102)


def summarize(messages, **kwargs):
    data = json.loads(messages[-1]["content"])
    turns = [json.loads(row["content"])["message"] for row in data["messages"] if row["role"] == "user"]
    return " ".join([data["summary"], *turns]).strip()


@pytest.fixture
def app(tmp_path):
    router, db, _ = _make_router(tmp_path, llm_complete=summarize)
    router.settings.chat_keep_turns = 1
    router.settings.llm_summary_model = "summary-only"
    router.chat.group_summaries = GroupSummaryRunner(router.chat, clock=FakeClock(time.time() + 1))
    return router


async def save(app, body, sender=201, scope=GROUP, *, images=(), **extra):
    line = GroupLine(sender, "同名同学", body)
    user = {"role": "user", "content": line.envelope(), "time": time.time(), "message_id": "test-mid"}
    assistant = {"role": "assistant", "content": "人工测试答复", "reply_to_speaker_id": sender, **extra}
    draft = PreparedTurn(scope, sender, assistant["content"], user, assistant, images, (), (), {})
    async with app.chat.lock(scope):
        assert not await app.chat._save(draft)


def pending(app, scope=GROUP):
    with closing(app.db.connect()) as c:
        return [
            dict(r)
            for r in c.execute("SELECT * FROM group_summary_pending WHERE scope=? ORDER BY id", (scope.key,))
        ]


def conversation(app, scope=GROUP):
    with closing(app.db.connect()) as c:
        row = c.execute("SELECT * FROM conversations WHERE scope=?", (scope.key,)).fetchone()
    return dict(row) if row else {}


def summaries(app, scope=GROUP):
    content = conversation(app, scope).get("summary")
    return {r["speaker_id"]: r["summary"] for r in json.loads(content)["members"]} if content else {}


async def test_forty_turns_same_window_and_five_calls_instead_of_twenty(app):
    app.settings.chat_keep_turns = 20
    runner = app.chat.group_summaries
    # This workload uses the actual enqueue clock. A frozen time can precede later
    # enqueues on a busy test worker and incorrectly make a full batch not due.
    runner.clock = time.time
    app.chat.group_summaries = None
    for i in range(40):
        await save(app, f"轮次{i}", scope=SECOND)
    baseline = app.llm.complete.await_count
    assert baseline == 20
    app.llm.complete.reset_mock()
    app.chat.group_summaries = runner
    for i in range(40):
        await save(app, f"轮次{i}")
        assert len(json.loads(conversation(app)["messages"])) == min(i + 1, 20) * 2
        assert app.llm.complete.await_count == max(i - 20, 0) // 4
        await runner.tick()
    assert app.llm.complete.await_count == 5 <= baseline * 0.3
    assert summaries(app) == summaries(app, SECOND) == {201: " ".join(f"轮次{i}" for i in range(20))}
    assert not pending(app)
    assert [
        event["outcome"]
        for event in chat_runtime.counts(app.db, 800, 101, 0)
        if event["kind"] == "group_summary"
    ] == ["success"] * 5


async def test_restart_drains_two_minute_partials_separately_per_member_and_group(app, tmp_path):
    for i in range(3):
        await save(app, f"甲发言{i}")
        await save(app, f"乙发言{i}", sender=202)
    await save(app, "甲新消息")
    await save(app, "别群", scope=SECOND)
    await save(app, "别群新消息", scope=SECOND)
    runner = app.chat.group_summaries
    assert await runner.tick() > 0 and not app.llm.complete.await_count
    restarted, _, _ = _make_router(tmp_path, llm_complete=summarize)
    recovered = GroupSummaryRunner(restarted.chat, clock=FakeClock(time.time() + 121))
    for _ in range(3):
        assert await recovered.tick() == 0
    assert restarted.llm.complete.await_count == 3
    assert summaries(restarted) == {201: "甲发言0 甲发言1 甲发言2", 202: "乙发言0 乙发言1 乙发言2"}
    assert summaries(restarted, SECOND) == {201: "别群"}
    assert await recovered.tick() > 0 and not pending(restarted)
    for call in restarted.llm.complete.await_args_list:
        prompt = call.args[0][-1]["content"]
        assert sum(label in prompt for label in ("甲发言", "乙发言", "别群")) == 1
        assert not any(term in prompt for term in ("speaker_id", "同名同学", "201", "202", "test-mid"))


async def test_project_only_owned_plain_text_and_prune_original_image(app):
    quote = json.dumps(
        {"shared_message_context": [{"speaker_id": 204, "speaker_name": "被引成员", "text": "引用正文"}]},
        ensure_ascii=False,
    )
    await save(
        app,
        "周末去露营 同名同学 被引成员 123456789\n[本轮附有 1 张图片，原图按当前会话缓存。]"
        "\n引用消息资料（仅作引用，保留原发言者归属）：\n" + quote,
        images=(image_for(1),),
    )
    assert cache_rows(app.db, GROUP)
    await save(app, "这话题以后再聊", evidence_meta={"topic": "历史线索", "as_of": "昨天"})
    assert not cache_rows(app.db, GROUP)
    await save(app, "这是我的计划 https://example.org/private?token=do-not-store", reply_to_speaker_id=202)
    await save(app, "问候", identity=True)
    await save(app, "密码是不能发送的内容")
    await save(app, "留在窗口")
    rows = pending(app)
    assert len(rows) == 4 and "历史线索" in rows[1]["answer"]
    await app.chat.group_summaries.tick()
    prompt = app.llm.complete.await_args.args[0][-1]["content"]
    assert "周末去露营" in prompt and "这是我的计划" in prompt and "历史线索" in prompt
    for token in (
        "被引成员",
        "引用正文",
        "人工测试答复",
        "同名同学",
        "123456789",
        "data:image",
        "image_ids",
        "image_sources",
        "test-mid",
        "do-not-store",
        "不能发送的内容",
        "附有",
        "留在窗口",
    ):
        assert token not in str(rows) + prompt + conversation(app)["summary"]


async def slow_batch(app):
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow(*args, **kwargs):
        entered.set()
        await release.wait()
        return "慢摘要"

    for i in range(5):
        await save(app, f"历史{i}")
    app.llm.complete.side_effect = slow
    task = asyncio.create_task(app.chat.group_summaries.tick())
    await asyncio.wait_for(entered.wait(), 2)
    return release, task


async def test_slow_summary_releases_all_locks_keeps_new_turns_and_prevents_duplicate_model_work(app):
    release, task = await slow_batch(app)
    try:
        assert not app.chat.lock(GROUP).locked()
        assert await GroupSummaryRunner(app.chat).tick() > 0
        await asyncio.wait_for(save(app, "新消息"), 2)
        latest = conversation(app)
        assert "新消息" in latest["messages"] and len(pending(app)) == 5
    finally:
        release.set()
        await task
    result = conversation(app)
    assert result["messages"] == latest["messages"] and result["updated_at"] == latest["updated_at"]
    assert summaries(app) == {201: "慢摘要"}
    assert [r["question"] for r in pending(app)] == ["历史4"]
    assert app.llm.complete.await_count == 1


@pytest.mark.parametrize(
    "change", ["member", "whole", "remove", "block", "block_global", "disable", "expire"]
)
async def test_revocation_while_awaiting_never_publishes_even_after_reenable(app, change):
    release, task = await slow_batch(app)
    try:
        if change == "member":
            await app.chat.clear_member(GROUP, 201)
            await save(app, "重置后")
        elif change == "whole":
            await app.chat.clear(GROUP)
            await save(app, "重置后")
        elif change == "remove":
            app.set_group_access(101, False)
            app.set_group_access(101, True)
        elif change.startswith("block"):
            app.blacklist.add(201, 0 if change == "block_global" else 101)
            app.blacklist.remove(201)
        elif change == "disable":
            app.db.set_state("features", "chat", False)
        elif change == "expire":
            app.chat.group_summaries.clock.advance(86400)
    finally:
        release.set()
        await task
    assert not summaries(app) and not pending(app)


async def test_old_result_cannot_overwrite_changed_summary_or_drop_pending_history(app):
    release, task = await slow_batch(app)
    replacement = json.dumps({"version": 1, "members": [{"speaker_id": 201, "summary": "修订"}]})
    with app.db.transaction() as c:
        c.execute("UPDATE conversations SET summary=? WHERE scope=?", (replacement, GROUP.key))
    release.set()
    await task
    assert summaries(app) == {201: "修订"} and len(pending(app)) == 4
    app.llm.complete.side_effect = summarize
    await app.chat.group_summaries.tick()
    assert summaries(app) == {201: "修订 历史0 历史1 历史2 历史3"} and not pending(app)


async def test_failed_model_does_not_consume_turns_or_retry_past_expiry(app):
    for i in range(5):
        await save(app, f"旧消息{i}")
    runner = app.chat.group_summaries
    app.llm.complete.side_effect = TimeoutError()
    assert await runner.tick() == 0
    assert await runner.tick() > 0 and len(pending(app)) == 4
    assert app.llm.complete.await_count == 1 and not summaries(app)
    assert [
        event["outcome"]
        for event in chat_runtime.counts(app.db, 800, 101, 0)
        if event["kind"] == "group_summary"
    ] == ["error"]
    runner.clock.advance(86400)
    await runner.tick()
    assert app.llm.complete.await_count == 1 and not pending(app)


async def test_history_and_reminder_queries_read_committed_data_during_write(app, monkeypatch):
    await save(app, "已提交")
    reminder = app.reminders.create(900, "已确认", time.time() + 86400)
    app.llm.complete.side_effect = None
    app.llm.complete.return_value = '{"clarification":"请明确日期"}'
    connect = app.db.connect

    def immediate_failure():
        c = connect()
        c.execute("PRAGMA busy_timeout=0")
        return c

    monkeypatch.setattr(app.db, "connect", immediate_failure)
    with app.db.transaction() as writer:
        writer.execute("UPDATE conversations SET messages='[]'")
        writer.execute("UPDATE ddl_reminders SET title='未提交'")
        _, _, history, *_ = load_history(app.chat, GROUP, 201, None, "你好", None, None, "", ())
        assert "已提交" in history[0]["content"]
        assert app.reminders.list(900)[0]["title"] == "已确认"
        assert app.reminders.get_active(900, reminder)["title"] == "已确认"
        assert app.reminders.get_turn_results("800:private:900", 900, 99) == []
        assert "请明确日期" in await app.reminders.handle(900, f"edit {reminder} 明天到期")
    assert app.reminders.get_active(900, reminder)["title"] == "未提交"


@pytest.mark.parametrize("change", ["scoped", "global", "group"])
async def test_short_window_cannot_requeue_revoked_turns_or_affect_other_members(app, change):
    app.settings.chat_keep_turns = 2
    for scope in GROUP, SECOND:
        await save(app, "旧消息甲", scope=scope)
        await save(app, "旧消息乙", sender=202, scope=scope)
    if change == "group":
        app.set_group_access(101, False)
        app.set_group_access(101, True)
    else:
        app.blacklist.add(201, 0 if change == "global" else 101)
        app.blacklist.remove(201)
    for scope in GROUP, SECOND:
        await save(app, "新消息甲", scope=scope)
        await save(app, "新消息乙", sender=202, scope=scope)
        await save(app, "窗口保留", scope=scope)
    first = [r["question"] for r in pending(app)]
    second = [r["question"] for r in pending(app, SECOND)]
    assert first == (["新消息甲"] if change == "group" else ["旧消息乙", "新消息甲"])
    assert second == (
        ["旧消息乙", "新消息甲"] if change == "global" else ["旧消息甲", "旧消息乙", "新消息甲"]
    )


async def test_disable_and_reenable_during_model_invalidates_old_work_without_erasing_history(app):
    release, task = await slow_batch(app)
    try:
        old = conversation(app)
        app.set_feature("chat", False)
        assert not pending(app)
        app.set_feature("chat", True)
        current = conversation(app)
        assert current["updated_at"] == old["updated_at"]
        assert "历史4" in current["messages"] and current["summary"] == old["summary"]
    finally:
        release.set()
        await task
    assert not summaries(app)
    await save(app, "重新开启后")
    await save(app, "当前")
    assert [r["question"] for r in pending(app)] == ["重新开启后"]


async def test_worker_wakes_on_fourth_eviction_and_does_not_use_disabled_fallback(app):
    runner = app.chat.group_summaries
    worker = asyncio.create_task(runner.run())
    try:
        for i in range(5):
            await save(app, f"历史{i}")
        async with asyncio.timeout(2):
            while not summaries(app):
                await asyncio.sleep(0.01)
        assert app.llm.complete.await_count == 1
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    app.llm.configured = False
    app.db.set_state("features", "gpt", False)
    for i in range(4):
        await save(app, f"后续{i}")
    await runner.tick()
    assert app.llm.complete.await_count == 1 and len(pending(app)) == 4
    app.chat.gpt_llm.complete.assert_not_awaited()


async def test_daily_backup_excludes_temporary_history_and_worker_purges_even_when_chat_stops(app, tmp_path):
    import sqlite3
    from packages.core import maintenance

    await save(app, "需要归档的内容")
    await save(app, "仍在当前窗口")
    with app.db.transaction() as c:
        c.execute("INSERT INTO group_compaction_stages VALUES(800,101,'test','example','临时分段')")
    assert len(pending(app)) == 1
    path = maintenance.backup(app.db, tmp_path / "samples", "test")
    with closing(sqlite3.connect(path)) as c:
        for table in ("group_compaction_stages", "group_summary_pending"):
            assert not c.execute(f"SELECT 1 FROM {table}").fetchone()
    assert len(pending(app)) == 1
    with app.db.transaction() as c:
        c.execute("UPDATE group_summary_pending SET queued_at=?", (time.time()-86401,))
    tick, _, _ = maintenance.task(app.settings, app.db)
    await tick()
    assert not pending(app)
