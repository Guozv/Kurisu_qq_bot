"""Join the actual model input and the dashboard, without hitting QQ or the provider."""

from contextlib import closing
import sqlite3

from test_group_images import GROUP, ask, images, photo, setup
from test_group_image_rounds import get
from test_gpt_chat_backend import _completed_sse
from test_admin_management import env as env
from test_agent_engine import agent as agent
from test_hub_tool import hub as hub
from test_agent_runtime import call, fake, live as live, reply
from test_private_images54 import deliver, incoming, pixels, urls

from packages.core.maintenance import backup
from packages.core.media import MediaUnavailable
from services.admin_web.vision import dashboard


async def test_image_diagnostics_match_group_payload_and_do_not_enter_daily_backup(tmp_path):
    e = setup(tmp_path, photo(1), photo(2), replies=[get(1, 2), get(2, 1), _completed_sse("第二次换图")])
    await e.router.handle(ask("这个有什么问题"))
    assert list(map(lambda p: len(images(p)), e.gpt_requests)) == [0, 1, 2]
    data = dashboard(e.settings, e.db, 1, "group", 101)
    (row,) = data["recent"]
    assert data["summary"]["multiple_reads"] == 1
    assert row["model_calls"] == 3 and row["sent"] == row["calls"] == row["extra_calls"] == 2
    path = backup(e.db, tmp_path / "backups", "today")
    with closing(sqlite3.connect(path)) as c:
        assert c.execute("select count(*) from vision_diagnostics").fetchone()[0] == 0
    await e.router.chat.clear(GROUP)
    assert not dashboard(e.settings, e.db, 1, "group", 101)["recent"]


async def test_not_requested_and_unavailable_are_distinct(tmp_path):
    e = setup(tmp_path, photo(1), replies=[_completed_sse("随你"), get(1, 1), _completed_sse("暂时看不到")])
    await e.router.handle(ask("吃点什么"))

    async def offline(*a):
        raise MediaUnavailable("offline")

    e.router.chat.media.prepare = offline
    await e.router.handle(ask("看这张图片", mid=91))
    rows = dashboard(e.settings, e.db, 1, "group", 101)["recent"]
    assert [row["reason"] for row in rows] == ["unavailable", "not_requested"]
    assert rows[0]["model_calls"] == 2 and rows[1]["model_calls"] == 1
    assert not any(row["sent"] for row in rows)


async def test_owner_image_dashboard(live):
    model = fake(
        live,
        {"content": "已看"},
        reply(call("view_images", 1, image_ids=["P1"])),
        {"content": "再看"},
    )
    await deliver(live, incoming(live, 1, "看看", 1))
    await deliver(live, incoming(live, 2, "右上角有什么", quote=1001))
    original, before_view, after_view = model.await_args_list
    assert pixels(original) == pixels(after_view) == urls(1)
    assert not pixels(before_view)
    rows = dashboard(live.settings, live.db, 1, "private", 0)["recent"]
    assert [r["mode"] for r in rows] == ["tool", "current"]
    assert rows[0]["cache_hits"] == 1 and rows[0]["quote"] == 1
    assert all(r["sent"] == 1 for r in rows)
    assert [r["model_calls"] for r in rows] == [2, 1]
