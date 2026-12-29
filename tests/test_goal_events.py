"""Owner goal evidence and DDL confirmation using a temporary SQLite database only."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from packages.core import goal_events as events
from packages.core.agent_metrics import ZONE
from packages.core.db import Database
from services.ddl_reminder import ReminderService


def date(day, hour=17):
    return datetime(2030, 1, day, hour, tzinfo=ZONE).timestamp()


NOW = date(1, 8)
OWNER = 10000001


@pytest.fixture
def scope(tmp_path):
    db = Database(tmp_path / "events.sqlite")
    s = SimpleNamespace(owner_qq=OWNER, bot_qq=10000002, timezone="Asia/Shanghai", ddl_enabled=True)
    service = ReminderService(s, db)
    db.execute_script(
        "CREATE TABLE agent_goals(id TEXT PRIMARY KEY);INSERT INTO agent_goals VALUES('target');"
        + events.SCHEMA
    )
    db.execute_script(events.SCHEMA)
    goal = dict(
        id="target",
        bot=s.bot_qq,
        owner=s.owner_qq,
        state="running",
        version=1,
        created=NOW,
        ends=date(30),
        spec=dict(
            objective="关注本学期选课、补选、退课通知",
            sources=[
                dict(kind="site", target="notice"),
                dict(kind="gmail", target="subject:选课"),
                dict(kind="ddl", target=""),
            ],
            links=[],
        ),
    )
    return db, service, goal


def source(text, *, title="选课通知", mail=False, key="notice", at=NOW, **extra):
    return dict(
        title=title,
        kind="gmail" if mail else "site",
        source=int(mail),
        key=key,
        url="https://mail.google.com/mail/u/0/#all/test-message" if mail else "https://hubs.hust.edu.cn/",
        text=text,
        at=at,
        **extra,
    )


FRI = source("选课截止时间为 2030-01-04 17:00。")
SAT = source("选课截止时间由周五17:00改为周六17:00。", key="extension", at=NOW + 60)


def test_merge_resume_confirm_then_official_change(scope):
    db, service, goal = scope
    s = service.settings
    mail = source("本轮选课截止1月4日17:00。私人正文不可复制", mail=True, key="secret-id")
    with db.transaction() as c:
        (note,) = events.process(c, s, goal, [FRI, mail], NOW)
        assert note["draft"] and note["due"] == date(4)
        assert events.deadlines(c, goal, NOW) == [date(4)]
        assert events.deadlines(c, goal, date(4)) == []
        assert c.execute("SELECT count(*) FROM ddl_reminders").fetchone()[0] == 0
        (event,) = events.detail(c, s, goal, NOW)["events"]
        assert {p["url"] for p in event["evidence"]} == {mail["url"], FRI["url"]}
        for table in ("agent_events", "agent_event_evidence", "agent_goal_drafts"):
            saved = str([tuple(row) for row in c.execute(f"SELECT * FROM {table}")])
            assert all(token not in saved for token in ("私人正文", "secret-id"))
    with Database(db.path).transaction() as c:
        assert not events.process(c, s, goal, [mail, FRI], NOW + 1)
        assert "新增" in events.decide(c, s, goal, note["draft"], "confirm", NOW + 1)
        with pytest.raises(ValueError):
            events.decide(c, s, goal, note["draft"], "confirm", NOW + 2)
        (change,) = events.process(c, s, goal, [SAT], NOW + 60)
        assert change["event"] == note["event"] and change["version"] == 2
        assert "延期" in change["text"] and "01-04" in change["text"] and "01-05" in change["text"]
        (event,) = events.detail(c, s, goal, NOW)["events"]
        (draft,) = events.detail(c, s, goal, NOW)["drafts"]
        assert draft["action"] == "edit" and draft["old_due"] == date(4) and draft["original_revision"] == 1
        assert event["history"][0]["due"] == date(4)
        assert not events.process(c, s, goal, [FRI, dict(FRI, key="old-reprint")], NOW + 61)
        assert events.deadlines(c, goal, NOW) == [date(5)]
        assert "修改" in events.decide(c, s, goal, draft["id"], "confirm", NOW + 61)
    (row,) = service.list(OWNER)
    assert row["revision"] == 2 and row["due_at"] == date(5)


def test_same_existing_ddl_dedup_and_original_revision_guard(scope):
    db, service, goal = scope
    s = service.settings
    identifier = service.create(OWNER, "选课截止时间", date(4), [30, 0], now=NOW)
    with db.transaction() as c:
        (note,) = events.process(c, s, goal, [FRI], NOW)
        assert not note["draft"] and "已有" in note["text"]
        (change,) = events.process(c, s, goal, [SAT], NOW + 60)
        assert change["draft"]
    service.edit(OWNER, identifier, "选课截止时间", date(3), [10, 0], now=NOW)
    with db.transaction() as c:
        with pytest.raises(ValueError, match="原提醒"):
            events.decide(c, s, goal, change["draft"], "confirm", NOW + 61)
    assert service.list(OWNER)[0]["due_at"] == date(3)


def test_superseded_draft_ignore_and_cancel_never_delete(scope):
    db, service, goal = scope
    s = service.settings
    with db.transaction() as c:
        (first,) = events.process(c, s, goal, [FRI], NOW)
        (second,) = events.process(c, s, goal, [SAT], NOW + 60)
        with pytest.raises(ValueError):
            events.decide(c, s, goal, first["draft"], "confirm", NOW + 61)
        assert "忽略" in events.decide(c, s, goal, second["draft"], "ignore", NOW + 61)
        assert not events.process(c, s, goal, [SAT], NOW + 62)
        (earlier,) = events.process(
            c, s, goal, [source("选课截止时间提前至1月3日17:00", at=NOW + 63)], NOW + 63
        )
        assert "提前" in earlier["text"]
        events.decide(c, s, goal, earlier["draft"], "confirm", NOW + 64)
        (cancelled,) = events.process(c, s, goal, [source("本轮选课已取消。", at=NOW + 65)], NOW + 65)
        assert "取消" in cancelled["text"] and not cancelled["draft"]
        assert not events.deadlines(c, goal, NOW)
        assert not events.detail(c, s, goal, NOW)["drafts"]
    assert service.list(OWNER)[0]["due_at"] == date(3)


def test_cross_source_disagreement_and_explicit_resolution(scope):
    db, service, goal = scope
    s = service.settings
    mail = source("本轮选课截止时间为1月7日17:00。", mail=True, key="mail")
    with db.transaction() as c:
        (first,) = events.process(c, s, goal, [FRI], NOW)
        (conflict,) = events.process(c, s, goal, [mail], NOW + 1)
        assert not conflict["draft"] and not conflict["due"] and "分歧" in conflict["text"]
        assert "01-04" in conflict["text"] and "01-07" in conflict["text"]
        assert not events.deadlines(c, goal, NOW)
        with pytest.raises(ValueError):
            events.decide(c, s, goal, first["draft"], "confirm", NOW + 2)
        view = events.detail(c, s, goal, NOW)
        assert not view["drafts"]
        (event,) = view["events"]
        assert event["status"] == "conflict" and len(event["evidence"]) == 2
        selected = next(p for p in event["evidence"] if p["due"] == date(7))
        with pytest.raises(ValueError):
            events.resolve(c, s, goal, event["id"], event["version"], "other", NOW + 1)
        events.resolve(c, s, goal, event["id"], event["version"], selected["id"], NOW + 2)
        with pytest.raises(ValueError):
            events.resolve(c, s, goal, event["id"], event["version"], selected["id"], NOW + 3)
        assert events.deadlines(c, goal, NOW) == [date(7)]
        assert len(events.detail(c, s, goal, NOW)["drafts"]) == 1
        assert not events.process(c, s, goal, [FRI, mail], NOW + 4)
    assert service.list(OWNER) == []


def test_single_round_conflict_never_sends_earlier_draft(scope):
    db, service, goal = scope
    s = service.settings
    with db.transaction() as c:
        mail = source("选课截止延至1月5日17:00。", mail=True, key="mail")
        (note,) = events.process(c, s, goal, [FRI, mail], NOW)
        assert not note["draft"] and not note["due"]
        (update,) = events.process(c, s, goal, [SAT], NOW + 60)
        assert update["due"] == date(5) and update["draft"]


def test_multiple_batches_semesters_and_ranges(scope):
    db, service, goal = scope
    s = service.settings
    items = [
        source(
            "第一轮选课时间为1月2日8:00至1月3日17:00。第二轮选课时间为1月5日08:00至1月7日17:00，补选时间另行通知。",
            title="2029-2030学年第二学期本科生选课通知",
        ),
        source("课程编号CS101 选课截止1月9日17:00。", key="course"),
        source("课程编号CS102 选课截止1月9日17:00。", key="other"),
        source("发票截止1月8日17:00。", title="发票管理", key="irrelevant"),
    ]
    with db.transaction() as c:
        notes = events.process(c, s, goal, items, NOW)
        assert len(notes) == 5
        assert events.deadlines(c, goal, date(4)) == [date(7), date(9), date(9)]
        view = events.detail(c, s, goal, NOW)
        first = next(e for e in view["events"] if e["batch"] == "第一轮")
        assert first["start"] == date(2, 8) and first["due"] == date(3)
        assert "2029" in first["term"] and first["scope"] == "本科生"
        assert len(view["drafts"]) == 4
        assert next(e for e in view["events"] if e["kind"] == "补选")["status"] == "unclear"


@pytest.mark.parametrize(
    "text",
    [
        "选课截止时间为1月5日",
        "选课截止时间另行通知。",
        "选课暂定 1月10日17:00截止。",
        "选课截止时间为1月32日17:00",
        "选课开始时间为1月10日17:00",
        "选课截止时间由1月4日17:00改至1月7日。",
        "选课截止为1月7日17:00 UTC",
        "选课截止时间为1月10日17:00或1月11日17:00。",
        "发布日期 1月10日17:00。选课时间待定。",
    ],
)
def test_uncertain_dates_never_generate_draft(scope, text):
    db, service, goal = scope
    with db.transaction() as c:
        (note,) = events.process(c, service.settings, goal, [source(text)], NOW)
        assert not note["draft"] and not note["due"]


def test_ddl_grant_owner_lifecycle_and_duplicate_fence(scope):
    db, service, goal = scope
    s = service.settings
    with db.transaction() as c:
        (note,) = events.process(c, s, goal, [FRI], NOW)

        def confirm(g):
            events.decide(c, s, g, note["draft"], "confirm", NOW + 5)

        with pytest.raises(PermissionError):
            confirm(dict(goal, owner=OWNER + 1))
        with pytest.raises(PermissionError):
            confirm(dict(goal, spec=dict(goal["spec"], sources=goal["spec"]["sources"][:2])))
        for g in [dict(goal, state="paused"), dict(goal, version=2), dict(goal, ends=NOW + 1)]:
            with pytest.raises(ValueError):
                confirm(g)
        c.execute("INSERT INTO state VALUES ('features', 'ddl', 'false')")
        with pytest.raises(PermissionError):
            confirm(goal)
        c.execute("DELETE FROM state WHERE key='ddl'")
    assert service.list(OWNER) == []
    service.create(OWNER, "选课", date(4), now=NOW)
    with db.transaction() as c:
        with pytest.raises(ValueError):
            events.decide(c, s, goal, note["draft"], "confirm", NOW + 10)
    assert len(service.list(OWNER)) == 1


def test_no_ddl_permission_no_ddl_reads_or_untrusted_writes(scope):
    db, service, goal = scope
    goal["spec"]["sources"].pop()
    with db.transaction() as c:
        queries = []
        c.set_trace_callback(queries.append)
        notice = dict(FRI, url="https://foo.org/?token=secret", due=date(2), action="confirm")
        (note,) = events.process(c, service.settings, goal, [notice, dict(FRI, kind="gmail")], NOW)
        assert note["due"] == date(4) and not note["draft"] and "secret" not in note["text"]
        view = events.detail(c, service.settings, goal, NOW)
        assert not view["drafts"] and not view["events"][0]["evidence"][0]["url"]
        assert not any("ddl_reminders" in query for query in queries)


def test_attachment_and_generic_project_change_without_body_storage(scope):
    db, service, goal = scope
    s = service.settings
    goal["spec"]["objective"] = "关注项目进展"
    goal["spec"]["sources"].append(dict(kind="github", target="sample/repository"))
    goal["spec"]["links"] = ["existing"]
    message = dict(source("仅有附件，请单独确认读取。", mail=True), attachment_only=True)
    release = dict(source=3, kind="github", title="v1.2.3", key="release", text="优化细节")
    link = dict(source=4, kind="link", title="已选任务", key="existing", text="选课截止1月4日17:00。")
    with db.transaction() as c:
        notes = events.process(c, s, goal, [message, release, link, dict(link, source=5)], NOW)
        assert len(notes) == 3 and any("附件" in note["text"] for note in notes)
        assert not events.deadlines(c, goal, NOW)
        assert not events.process(c, s, goal, [release], NOW + 1)
        (note,) = events.process(c, s, goal, [dict(release, text="新提交")], NOW + 2)
        assert note["version"] == 2
        assert "新提交" not in str(events.detail(c, s, goal, NOW))
        c.execute("DELETE FROM agent_goals WHERE id='target'")
        for table in ("agent_events", "agent_event_evidence", "agent_goal_drafts"):
            assert c.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_reminder_and_approval_atomic_rollback(scope):
    db, service, goal = scope
    s = service.settings
    with db.transaction() as c:
        (note,) = events.process(c, s, goal, [FRI], NOW)
    with pytest.raises(RuntimeError), db.transaction() as c:
        events.decide(c, s, goal, note["draft"], "confirm", NOW + 1)
        raise RuntimeError("模拟提交失败")
    assert not service.list(OWNER)
    with db.transaction() as c:
        events.decide(c, s, goal, note["draft"], "confirm", NOW + 2)
    assert len(service.list(OWNER)) == 1


def test_official_replacement_without_a_clock_invalidates_old_draft(scope):
    db, service, goal = scope
    s = service.settings
    with db.transaction() as c:
        (first,) = events.process(c, s, goal, [FRI], NOW)
        (update,) = events.process(
            c,
            s,
            goal,
            [source("选课截止时间另行通知。", at=NOW + 1)],
            NOW + 1,
        )
        assert not update["draft"] and not update["due"]
        with pytest.raises(ValueError):
            events.decide(c, s, goal, first["draft"], "confirm", NOW + 2)
        assert not events.deadlines(c, goal, NOW)


def test_late_forward_does_not_overwrite_new_schedule(scope):
    db, service, goal = scope
    s = service.settings
    with db.transaction() as c:
        events.process(c, s, goal, [FRI, SAT], NOW + 60)
        assert not events.process(c, s, goal, [source(FRI["text"], mail=True, at=NOW + 100)], NOW + 100)
        assert events.deadlines(c, goal, NOW + 100) == [date(5)]
        (event,) = events.detail(c, s, goal, NOW + 100)["events"]
        assert event["evidence"][0]["status"] == "historical"


@pytest.mark.parametrize(
    "older",
    [
        source("选课截止时间延期至1月4日17:00。", key="earlier-change"),
        source("本轮选课取消。", key="earlier-cancellation", mail=True),
    ],
)
def test_first_seen_newer_notice_survives_older_change_from_another_origin(scope, older):
    db, service, goal = scope
    with db.transaction() as c:
        (first,) = events.process(c, service.settings, goal, [SAT], NOW + 60)
        assert not events.process(c, service.settings, goal, [older], NOW + 61)
        view = events.detail(c, service.settings, goal, NOW + 61)
        (event,) = view["events"]
        assert event["status"] == "verified" and event["version"] == 1 and event["due"] == date(5)
        assert event["evidence"][0]["status"] == "historical"
        assert [d["id"] for d in view["drafts"]] == [first["draft"]]
