"""Verify queue controls against the actual owner API with a synthetic local session."""

import time

import pytest

from packages.core.relay import RelayStore
from test_admin_management import env as env
from test_relay_ui import console


@pytest.mark.parametrize("width", [375, 1360])
def test_owner_queue_retry_pause_and_cancel(env, width):
    pw = pytest.importorskip("playwright.sync_api")
    store = RelayStore(env.s, env.db)
    now = time.time()
    store.cache.save(
        dict(
            gid="101", mid="42", uid="211", name="群友", kind="forward", at=now - 120,
            reply="", historical=False, incomplete=False,
            nodes=[dict(speaker="A", text="离线测试", images=[])],
        ),
        {}, lambda: True, collected=now, enqueue_intake=True, intake_model="qwen",
    )
    row = store.queue_view()["items"][0]
    store.cache.update_job(row["id"], attempts=4, next_attempt_at=now + 1800, status="model_unavailable",
                           qwen_retry=1, last_error_code="generation_timeout", error="模拟生成超时")
    store.db.set_state("relay_qwen_backoff_v22", store.key, {"since": now - 60, "until": now + 15})
    with console(env, width) as (page, app, _d, _tab, click, fit):
        page.evaluate("location.hash = '#groups/relay/queue'")
        pw.expect(app).to_contain_text("失败 4 次")
        pw.expect(app).to_contain_text("模拟生成超时")
        pw.expect(app).to_contain_text("下次尝试")
        pw.expect(app).to_contain_text("初评、复评共用退避时间")
        fit("queue")
        click("暂停")
        pw.expect(app.get_by_role("button", name="恢复", exact=True)).to_be_visible()
        assert store.queue_view()["items"][0]["paused"]
        click("恢复")
        click("重试")
        pw.expect(app).to_contain_text("置顶")
        assert store.queue_view()["items"][0]["attempts"] == 4
        click("取消")
        pw.expect(app).to_contain_text("已取消")
        assert store.queue_view()["items"][0]["status"] == "cancelled"
