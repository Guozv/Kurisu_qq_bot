import json
import re
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from packages.core.db import Database
from services.ddl_reminder import ReminderService


OWNER = 12345678
NOW = datetime(2030, 1, 1, 12, tzinfo=ZoneInfo("Asia/Hong_Kong")).timestamp()


@pytest.fixture
def service(tmp_path):
    settings = SimpleNamespace(owner_qq=OWNER, timezone="Asia/Hong_Kong", ddl_enabled=True)
    return ReminderService(settings, Database(tmp_path / "bot.sqlite3"))


def outbox(service):
    with service.db.transaction() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM outbox ORDER BY id")]


@pytest.mark.asyncio
async def test_explicit_crud_without_model(service, monkeypatch):
    monkeypatch.setattr("services.ddl_reminder.service.time.time", lambda: NOW)
    result = await service.handle(OWNER, "add 2030-01-03 20:00 | 课程报告")
    assert "已保存 DDL #1" in result
    assert "2030-01-03 20:00" in result
    assert "课程报告" in await service.handle(OWNER, "list")
    assert "已修改" in await service.handle(OWNER, "edit 1 2030-01-04 08:00 | 修改后的报告 | 60,0")
    assert json.loads(service.list(OWNER)[0]["remind_minutes"]) == [60, 0]
    assert "已完成" in await service.handle(OWNER, "done 1")
    assert service.list(OWNER) == []
    assert "没有找到" in await service.handle(OWNER, "delete 1")


@pytest.mark.asyncio
async def test_reject_other_owner_and_group(service):
    assert "仅限主人" in await service.handle(999, "list")
    assert "仅限主人" in await service.handle(OWNER, "list", scope="group")
    with pytest.raises(PermissionError):
        service.create(999, "Secret", NOW + 1000)
    with pytest.raises(PermissionError):
        service.list(OWNER, scope="group")


@pytest.mark.asyncio
async def test_restart_catchup_merges_and_deduplicates(service):
    reminder_id = service.create(OWNER, "报告", NOW + 2 * 86400, now=NOW)
    # Simulate a service restart after all three reminder windows have passed.
    restarted = ReminderService(service.settings, Database(service.db.path))
    await restarted.tick(now=NOW + 3 * 86400)
    messages = outbox(service)
    assert len(messages) == 1
    assert "恢复运行后补发" in messages[0]["body"]
    assert "已合并" in messages[0]["body"]
    assert messages[0]["target_kind"] == "private"
    assert messages[0]["target_id"] == OWNER
    await restarted.tick(now=NOW + 4 * 86400)
    assert len(outbox(service)) == 1
    assert f"ddl:{reminder_id}:1:" in messages[0]["dedupe_key"]


@pytest.mark.asyncio
async def test_skip_reminder_windows_already_past_at_creation(service):
    service.create(OWNER, "紧急任务", NOW + 30 * 60, now=NOW)
    await service.tick(now=NOW + 60)
    assert outbox(service) == []
    await service.tick(now=NOW + 30 * 60)
    assert len(outbox(service)) == 1
    assert "已到期" in outbox(service)[0]["body"]


@pytest.mark.asyncio
async def test_complete_cancels_queued_and_claimed_notifications(service):
    reminder_id = service.create(OWNER, "报告", NOW + 2 * 86400, now=NOW)
    await service.tick(now=NOW + 86401)
    with service.db.transaction() as conn:
        conn.execute("UPDATE outbox SET status='sending'")
    service.complete(OWNER, reminder_id)
    assert all(row["status"] == "cancelled" for row in outbox(service))
    await service.tick(now=NOW + 5 * 86400)
    assert len(outbox(service)) == 1


@pytest.mark.asyncio
async def test_edit_cancels_old_revision_and_reschedules(service):
    reminder_id = service.create(OWNER, "报告", NOW + 2 * 86400, now=NOW)
    await service.tick(now=NOW + 86401)
    service.edit(OWNER, reminder_id, "延期报告", NOW + 4 * 86400, now=NOW + 86402)
    assert outbox(service)[0]["status"] == "cancelled"
    await service.tick(now=NOW + 3 * 86400 + 1)
    messages = outbox(service)
    assert len(messages) == 2
    assert messages[-1]["status"] == "pending"
    assert f"ddl:{reminder_id}:2:" in messages[-1]["dedupe_key"]
    assert "延期报告" in messages[-1]["body"]


@pytest.mark.asyncio
async def test_new_window_supersedes_pending_old_window(service):
    service.create(OWNER, "报告", NOW + 2 * 86400, now=NOW)
    await service.tick(now=NOW + 86401)
    await service.tick(now=NOW + 2 * 86400 - 3599)
    messages = outbox(service)
    assert [message["status"] for message in messages] == ["cancelled", "pending"]


class FakeLLM:
    def __init__(self, response):
        self.response = response
        self.messages = None

    async def complete(self, messages, **kwargs):
        self.messages = messages
        return self.response


@pytest.mark.asyncio
async def test_natural_language_requires_confirmation_and_survives_restart(service, monkeypatch):
    monkeypatch.setattr("services.ddl_reminder.service.time.time", lambda: NOW)
    service.llm = FakeLLM(json.dumps({"title": "报告", "due_at": "2030-01-04T20:00:00+08:00", "remind_minutes": [1440], "clarification": None}))
    response = await service.handle(OWNER, "周五晚上八点交报告，提前一天提醒")
    assert "待确认新增" in response
    assert service.list(OWNER) == []
    draft_id = re.search(r"confirm ([a-f0-9]+)", response).group(1)
    restarted = ReminderService(service.settings, Database(service.db.path))
    assert "仅限主人" in await restarted.handle(888, f"confirm {draft_id}")
    assert "已保存" in await restarted.handle(OWNER, f"confirm {draft_id}")
    assert len(service.list(OWNER)) == 1
    assert "不存在或已过期" in await restarted.handle(OWNER, f"confirm {draft_id}")
    assert len(service.list(OWNER)) == 1
    assert "2030-01-01T12:00:00+08:00" in service.llm.messages[0]["content"]


@pytest.mark.asyncio
async def test_ambiguous_date_asks_without_draft(service, monkeypatch):
    monkeypatch.setattr("services.ddl_reminder.service.time.time", lambda: NOW)
    service.llm = FakeLLM(json.dumps({"clarification": "明天几点截止？"}))
    assert "明天几点截止" in await service.handle(OWNER, "明天交报告")
    with service.db.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM ddl_drafts").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_draft_expiry_and_cancel(service, monkeypatch):
    monkeypatch.setattr("services.ddl_reminder.service.time.time", lambda: NOW)
    service.llm = FakeLLM(json.dumps({"title": "报告", "due_at": "2030-01-04T20:00:00+08:00"}))
    response = await service.handle(OWNER, "写报告")
    draft_id = re.search(r"confirm ([a-f0-9]+)", response).group(1)
    monkeypatch.setattr("services.ddl_reminder.service.time.time", lambda: NOW + 1801)
    assert "已过期" in await service.handle(OWNER, f"confirm {draft_id}")
    assert "已取消" in await service.handle(OWNER, f"cancel {draft_id}")


@pytest.mark.asyncio
async def test_stale_edit_draft_cannot_overwrite_explicit_edit(service, monkeypatch):
    monkeypatch.setattr("services.ddl_reminder.service.time.time", lambda: NOW)
    service.create(OWNER, "原报告", NOW + 2 * 86400, now=NOW)
    service.llm = FakeLLM(json.dumps({"title": "自然语言修改", "due_at": "2030-01-04T20:00:00+08:00"}))
    response = await service.handle(OWNER, "edit 1 延到周五晚上八点")
    draft_id = re.search(r"confirm ([a-f0-9]+)", response).group(1)
    service.edit(OWNER, 1, "明确修改", NOW + 4 * 86400, now=NOW)
    assert "已变更" in await service.handle(OWNER, f"confirm {draft_id}")
    assert service.list(OWNER)[0]["title"] == "明确修改"


@pytest.mark.asyncio
async def test_enqueue_and_checkpoint_are_atomic(service, monkeypatch):
    service.create(OWNER, "报告", NOW + 2 * 86400, now=NOW)
    original_enqueue = service.db.enqueue

    def fail_enqueue(*args, **kwargs):
        original_enqueue(*args, **kwargs)
        raise RuntimeError("Simulated process failure")

    monkeypatch.setattr(service.db, "enqueue", fail_enqueue)
    with pytest.raises(RuntimeError):
        await service.tick(now=NOW + 3 * 86400)
    assert outbox(service) == []
    monkeypatch.setattr(service.db, "enqueue", original_enqueue)
    await service.tick(now=NOW + 3 * 86400)
    assert len(outbox(service)) == 1


@pytest.mark.asyncio
async def test_validation_offline_and_disable(service, monkeypatch):
    monkeypatch.setattr("services.ddl_reminder.service.time.time", lambda: NOW)
    assert "未来" in await service.handle(OWNER, "add 2029-01-01 20:00 | 过去")
    assert "具体时间" in await service.handle(OWNER, "add 2030-01-04 | 只有日期")
    assert "整数分钟" in await service.handle(OWNER, "add 2030-01-04 20:00 | 任务 | -1")
    assert "未配置模型" in await service.handle(OWNER, "明天交报告")
    service.db.set_state("features", "ddl", False)
    assert await service.tick(now=NOW + 1000) == "disabled"
    assert "已关闭" in await service.handle(OWNER, "list")
