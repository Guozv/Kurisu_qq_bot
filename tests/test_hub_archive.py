"""A local database, synthetic grants and mocked HUB calls only."""

from contextlib import closing
from types import SimpleNamespace

import pytest

from packages.core import agent_dialogue, hub_archive as archive, site_reader as site
from packages.core.db import Database
from packages.core.personal_tools import PersonalTools
from test_admin_management import env as env
from test_agent_engine import agent as agent, q
from test_hub_tool import ACCOUNT, COURSE, DAY, hub as hub

OTHER = "a" * 32
TOMORROW = "2026-12-31"
TARGET = dict(kind="site", target="timetable", account=ACCOUNT)


def test_protected_storage_date_binding_restart_and_key_loss(hub):
    s, db = hub.settings, hub.db
    with db.transaction() as c:
        assert archive.save(c, s, ACCOUNT, "timetable", [dict(COURSE, key="internal")], 100)
        assert archive.save(c, s, ACCOUNT, "timetable", [dict(COURSE, date=TOMORROW, title="物理")], 200)
        assert not archive.save(c, s, ACCOUNT, "timetable", [dict(COURSE, title="旧数据")], 90)
        assert not archive.save(
            c, s, ACCOUNT, "timetable", [dict(COURSE, empty=True, text="", complete=False)], 300
        )
        assert not archive.save(c, s, ACCOUNT, "timetable", [dict(COURSE, date="")], 310)
    key = s.data_dir / ".hub-archive.key"
    assert key.stat().st_mode & 0o777 == 0o600
    with closing(Database(s.database_path).connect()) as c:
        assert [row["day"] for row in archive.listing(c, s, ACCOUNT, "timetable")] == [TOMORROW, DAY]
        assert not archive.load(c, s, ACCOUNT, "timetable", "2026-12-29")
        saved = archive.load(c, s, ACCOUNT, "timetable", DAY)
        assert saved["rows"] == [COURSE] and saved["at"] == 100
        sealed = c.execute("SELECT payload FROM hub_snapshots WHERE day=?", (DAY,)).fetchone()[0]
        assert "数学分析".encode() not in sealed and "东九".encode() not in sealed
        c.execute("UPDATE hub_snapshots SET payload=? WHERE day=?", (sealed, TOMORROW))
        assert archive.load(c, s, ACCOUNT, "timetable", TOMORROW) is None
        key.rename(s.data_dir / "moved.key")
        assert archive.load(c, s, ACCOUNT, "timetable", DAY) is None
    with db.transaction() as c:
        assert not archive.save(c, s, ACCOUNT, "timetable", [COURSE], 500)
        assert not key.exists()


def test_credit_filters_scope_version_and_no_network_capability(hub):
    s, db = hub.settings, hub.db
    entries = db.get_state(site.NS, hub.memory.scope)
    entries[OTHER] = dict(entries[ACCOUNT], account=OTHER)
    db.set_state(site.NS, hub.memory.scope, entries)
    with db.transaction() as c:
        lines = ["几何 · 学分 3.5"]
        assert archive.save(c, s, ACCOUNT, "credit", lines, 123)
        assert archive.save(c, s, OTHER, "credit", ["另一门课 · 学分 1"], 123)
        for target, batch in (
            ("credit", []),
            ("credit", [{"title": "几何", "text": "学分记录 · abc"}]),
            ("credit", ["几何 · 成绩 99 · 学分 3.5"]),
            ("credit", ["几何 · 学分 3.5 · Cookie: test"]),
            ("credit", ["几何 · 学分 3.5", "未校验"]),
            ("grade", ["几何 · 成绩 99"]),
            ("notice", ["公告"]),
            ("exam", [COURSE]),
        ):
            assert not archive.save(c, s, ACCOUNT, target, batch, 124)
        snap = archive.load(c, s, ACCOUNT, "credit")
        assert snap["rows"] == lines and snap["at"] == 123
        assert not archive.load(c, s.model_copy(update={"owner_qq": 999}), ACCOUNT, "credit")
        assert not archive.load(c, s.model_copy(update={"bot_qq": 999}), ACCOUNT, "credit")
        ref = archive.source(ACCOUNT, "credit", snap)
    assert site.valid(s, db, ref)
    with pytest.raises(site.SiteExpired):
        site.validate(s, db, ref)
    db.set_state("features", "personal_agent", False)
    assert not site.valid(s, db, ref)
    db.set_state("features", "personal_agent", True)
    with db.transaction() as c:
        assert archive.save(c, s, ACCOUNT, "credit", ["几何 · 学分 4"], 125)
        assert not archive.valid(c, s, ref)
        archive.remove(c, s, ACCOUNT)
        assert not archive.listing(c, s, ACCOUNT, "credit")
        assert archive.load(c, s, OTHER, "credit")["rows"] == ["另一门课 · 学分 1"]


async def test_history_reference_survives_expiry_but_not_revocation(hub):
    s, db = hub.settings, hub.db
    req = q("今天上什么课", 901)
    req.personal = await hub.memory.prepare(req)
    await site.collect(s, db, TARGET, allowed=lambda: True)
    req._site_grant = TARGET
    req._hub_query = True
    hub.dialogue.confirm(req, SimpleNamespace(receipts=["9010"], text="数学分析"))
    later = q("那明天呢", 902)
    later.personal = await hub.memory.prepare(later)
    personal = PersonalTools(hub, later, lambda: True)
    assert agent_dialogue.private_history(personal, [], [])[1]
    site.rpc.side_effect = site.SiteExpired()
    with pytest.raises(site.SiteExpired):
        await site.collect(s, db, TARGET, allowed=lambda: True)
    assert not site.valid(s, db, TARGET)
    assert hub.valid(later)
    with closing(db.connect()) as c:
        ref = archive.source(ACCOUNT, "timetable", archive.load(c, s, ACCOUNT, "timetable", DAY))
    assert site.valid(s, db, ref)
    later._site_grant = ref
    later._hub_query = True
    hub.dialogue.confirm(later, SimpleNamespace(receipts=["9020"], text="数学分析"))
    history = db.get_state(agent_dialogue.NS, hub.memory.scope)
    assert "数学分析" not in str(history)
    assert history[-1]["site"] == dict(kind="hub_archive", account=ACCOUNT, target="timetable")
    db.set_state(site.NS, hub.memory.scope, {})
    assert not hub.valid(later) and not site.valid(s, db, ref)


async def test_passive_credit_fingerprints_do_not_replace_details(hub):
    s, db = hub.settings, hub.db
    src = dict(TARGET, target="credit")
    site.rpc.return_value = {"rows": ["几何 · 学分 3"]}
    await site.local_scores(s, db, src, allowed=lambda: True)
    site.rpc.return_value = {"rows": [dict(title="几何", text="学分记录 · abc")]}
    await site.collect(s, db, src, allowed=lambda: True)
    with closing(db.connect()) as c:
        assert archive.load(c, s, ACCOUNT, "credit")["rows"] == ["几何 · 学分 3"]


async def test_date_interval_week_parity_and_explicit_empty_round_trip(hub):
    from datetime import date

    from packages.core import personal_hub

    saturday = date(2026, 12, 19)
    anchor = dict(COURSE, term="fall", date="2026-12-14", text="教学周 第14周 · 星期 一 · 节次 1-2")
    weekly = dict(COURSE, term="fall", date="", title="物理", text="周次 1-16周(双) · 星期 六 · 节次 3-4")
    odd = dict(weekly, title="英语", text="周次 1-16周(单) · 星期 六 · 节次 3-4")
    span = dict(weekly, title="日语", text="教学周 2026-12-14 至 2026-12-20 · 星期 6 · 节次 1-2")
    site.rpc.return_value = {"rows": [anchor, weekly, odd, span]}
    live = await personal_hub.timetable(hub, q("查课表"), allowed=lambda: True, day=saturday)
    assert [r["title"] for r in live["courses"]] == ["物理", "日语"]
    assert not live["complete"]
    site.rpc.return_value = {"rows": [dict(COURSE, empty=True, title="当前列表为空", text="")]}
    await site.collect(hub.settings, hub.db, TARGET, allowed=lambda: True)
    site.rpc.side_effect = site.SiteExpired()
    archived = await personal_hub.timetable(hub, q("查课表"), allowed=lambda: True, day=saturday)
    assert archived["courses"] == live["courses"] and not archived["complete"]
    empty = await personal_hub.timetable(hub, q("查课表"), allowed=lambda: True, day=date.fromisoformat(DAY))
    assert empty["status"] == "empty" and empty["complete"]
    assert "本地留档" in empty["source"]
    with closing(hub.db.connect()) as c:
        days = {r["day"]: r["count"] for r in archive.listing(c, hub.settings, ACCOUNT, "timetable")}
        assert days[DAY] == 0 and days[saturday.isoformat()] == 2
