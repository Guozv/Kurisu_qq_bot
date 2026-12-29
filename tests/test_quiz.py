"""Offline, real SQLite acceptance cases for group guessing games."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from itertools import count
from threading import Barrier

import pytest

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.quiz import QuizError, QuizStore
from packages.core.quiz_rules import BJ
from packages.core.reply_blacklist import GroupReplyBlacklist
from test_admin_management import ORIGIN, client, login
from test_admin_management import env as env


def ref(q):
    return {"id": q["id"], "version": q["version"]}


class Game:
    def __init__(self, tmp):
        settings = Settings(_env_file=None, data_dir=tmp, bot_qq=800, owner_qq=900, allowed_groups="101,102")
        self.db = Database(settings.database_path)
        self.now = datetime(2026, 12, 31, 23, 50, tzinfo=BJ).timestamp()
        self.store = QuizStore(settings, self.db, clock=lambda: self.now)
        self.ids = count()

    def view(self, **kwargs):
        return self.store.view(101, admin=True, **kwargs)

    def do(self, action, payload, *, op=None):
        return self.store.manage(101, 900, action, payload, op or f"owner:{next(self.ids)}")

    def create(self, kind="choice", **values):
        payload = dict(kind=kind, title="猜一猜")
        if kind == "choice":
            payload["options"] = ["红", "蓝", "白"]
        return self.do("save", {**payload, **values})["round"]

    def confirm(self, result, **kwargs):
        return self.do("confirm", {"token": result["token"]}, **kwargs)["round"]

    def open(self, *args, **kwargs):
        return self.confirm(self.do("open", ref(self.create(*args, **kwargs))))["id"]

    def act(self, qid, action, **kwargs):
        return self.do(action, {**ref(self.view(qid=qid)["detail"]), **kwargs})

    def play(self, uid, qid, answer="", amount=None, action="bet", op=None):
        return self.store.play(101, uid, f"成员{uid}", action, qid, answer, amount, op or f"bet:{next(self.ids)}")

    def settle(self, qid, answer):
        self.act(qid, "close")
        return self.confirm(self.act(qid, "settle", answer=answer))


@pytest.fixture
def g(tmp_path):
    return Game(tmp_path)


def test_100_concurrent_participants_and_duplicate_payout(g):
    qid = g.open()
    barrier = Barrier(100)

    def attend(uid):
        barrier.wait(timeout=15)
        return g.play(uid, qid, "A" if uid % 3 else "B", uid)

    with ThreadPoolExecutor(max_workers=100) as pool:
        assert len(list(pool.map(attend, range(1, 101)))) == 100
    current = g.view(qid=qid)
    assert current["stats"] == dict(open=1, closed=0, members=100, circulation=100000, pool=5050)
    assert current["detail"]["count"] == 100
    g.act(qid, "close")
    proposed = g.act(qid, "settle", answer="a")
    assert g.view()["stats"]["pool"] == 5050
    assert proposed["preview"]["winners"] == 67
    assert sum(x["payout"] for x in proposed["preview"]["entries"]) == 5050
    with ThreadPoolExecutor(max_workers=8) as pool:
        answers = list(pool.map(lambda _: g.confirm(proposed, op="confirm-once"), range(8)))
    assert all(a["status"] == "settled" for a in answers)
    with pytest.raises(QuizError):
        g.confirm(proposed)
    assert g.view()["stats"] == dict(open=0, closed=0, members=100, circulation=100000, pool=0)
    with closing(g.db.connect()) as c:
        assert c.execute("SELECT sum(profit),sum(plays),sum(wins) FROM quiz_accounts").fetchone()[:] == (0, 100, 67)
        assert c.execute("SELECT count(*) FROM quiz_ledger WHERE reason='结算'").fetchone()[0] == 100
        assert c.execute("SELECT count(*) FROM outbox WHERE dedupe_key LIKE '%:settled'").fetchone()[0] == 1
        assert c.execute("pragma foreign_key_check").fetchall() == []


def test_no_double_charge_no_second_account_and_remainders(g):
    qid = g.open()
    with pytest.raises(QuizError):
        g.play(9, qid, "A", 1001)
    assert g.view(uid=9)["account"] is None
    original = g.play(9, qid, "A", 1, op="qq:123")
    assert g.play(9, qid, "A", 1, op="qq:123") == original
    with pytest.raises(QuizError):
        g.play(9, qid, "A", 2, op="qq:123")
    g.play(7, qid, "A", 1)
    g.play(1, qid, "B", 1)
    result = g.settle(qid, "A")
    assert [r["payout"] for r in result["top"]] == [2, 1]
    assert result["top"][0]["name"] == "成员9"
    assert g.view(uid=9)["account"]["profit"] == 1
    qid = g.open()
    g.play(9, qid, "A", 1001)
    result = g.settle(qid, "C")
    assert not result["winners"] and not result["top"]
    assert g.view(uid=9)["account"]["wealth"] == 1001


@pytest.mark.parametrize("kind,params,answers,target,nearest", [
    ("number", {"precision": 4, "minimum": "-2", "maximum": "2"}, ["-0.1001", "-0.0999", "0.11"], "-0.1", "0.0001"),
    ("time", {"date": "2026-12-31", "minimum": "22:45", "maximum": "2027-01-01 01:00"},
     ["23:59:59", "2027-01-01 00:00:01", "23:58"], "2027-01-01 00:00", "0:00:01"),
    ("duration", {}, ["25:01:00", "1499:00", "0:01:00"], "25:00:00", "0:01:00"),
])
def test_equidistant_values_are_joint_winners(g, kind, params, answers, target, nearest):
    qid = g.open(kind, fee=101, **params)
    for i, guess in enumerate(answers, 1):
        g.play(i, qid, guess)
    for action in ("add", "change"):
        with pytest.raises(QuizError):
            g.play(1, qid, answers[0], 20, action)
    result = g.settle(qid, target)
    assert (result["winners"], result["nearest"]) == (2, nearest)
    assert [r["payout"] for r in result["top"]] == [152, 151]
    assert g.view()["stats"]["circulation"] == 3000


def test_separate_pools_edits_and_relief_day(g):
    one, two = g.open(), g.open()
    g.play(7, one, "B", 800)
    g.play(7, one, amount=110, action="add")
    g.play(7, one, "A", action="change")
    g.play(7, two, "B", 50)
    g.play(9, one, "B", 100)
    assert g.view(uid=7)["account"]["balance"] == 40
    with pytest.raises(QuizError):
        g.play(7, 0, action="relief")
    with pytest.raises(QuizError):
        g.play(7, one, "A", 960, "change")
    assert g.view(uid=7)["account"]["locked"] == 960
    g.settle(one, "B")
    g.play(7, 0, action="relief")
    assert g.view(uid=7)["account"]["balance"] == 50
    g.play(9, two, "A", 1)
    g.settle(two, "A")
    with pytest.raises(QuizError):
        g.play(7, None, action="relief")
    g.now += 601
    g.play(7, None, action="relief")
    assert g.view(uid=7)["account"]["balance"] == 100
    assert g.view(uid=7)["account"]["profit"] == -960
    assert g.view(uid=7)["ledger"][0]["delta"] == 50
    assert g.store.view(102, uid=7)["account"] is None


def test_deadline_restart_and_withdrawal_race(g):
    deadline = int(g.now)+10
    qid = g.open(deadline=deadline)
    g.play(10, qid, "A", 100)
    g.play(10, qid, action="withdraw")
    assert g.view(uid=10)["account"]["balance"] == 1000
    g.play(10, qid, "A", 200)
    g.now = deadline
    for action in ("bet", "withdraw", "change", "add"):
        with pytest.raises(QuizError, match="封盘"):
            g.play(10, qid, "B", 5, action)
    restarted = QuizStore(g.store.settings, g.db, clock=lambda: g.now)
    restarted.tick()
    restarted.tick()
    q = g.view(qid=qid)["detail"]
    assert q["status"] == "closed"
    assert {r["event"]:r["status"] for r in q["notices"]} == {"open":"cancelled","closed":"pending"}
    proposal = g.act(qid, "settle", answer="A")
    with ThreadPoolExecutor(max_workers=2) as pool:
        before = pool.submit(g.play, 10, qid, action="withdraw")
        after = pool.submit(g.confirm, proposal)
        assert isinstance(before.exception(), QuizError)
        assert after.result()["pool"] == 200
    assert g.view(uid=10)["account"]["balance"] == 1000


def test_stale_preview_authority_and_blacklist(g):
    q = g.create()
    assert not g.store.view(101)["rounds"]
    proposal = g.do("open", ref(q))
    with pytest.raises(QuizError):
        g.store.manage(102, 900, "confirm", {"token": proposal["token"]}, "another")
    with pytest.raises(QuizError):
        g.store.manage(101, 901, "confirm", {"token": proposal["token"]}, "unauthorized")
    with pytest.raises(QuizError):
        g.store.manage(103, 900, "save", dict(kind="duration", title="测试"), "denied")
    q = g.do("save", dict(ref(q), title="新题目", kind="number"))["round"]
    with pytest.raises(QuizError):
        g.confirm(proposal)
    old = g.do("open", ref(q))
    g.now += 300
    with pytest.raises(QuizError):
        g.confirm(old)
    qid = g.confirm(g.do("open", ref(q)))["id"]
    GroupReplyBlacklist(g.db, 800).add(user_id=9, group_id=101)
    with pytest.raises(QuizError):
        g.play(9, qid, "2")
    proposal = g.act(qid, "cancel")
    g.play(7, qid, "3")
    with pytest.raises(QuizError):
        g.confirm(proposal)
    g.confirm(g.act(qid, "cancel"))
    assert g.view(uid=7)["account"]["balance"] == 1000
    assert g.view(uid=7)["account"]["plays"] == 0


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "", "1e5", "1.12", "3.0", "1\n2", "🤖", "0.9"])
def test_malformed_or_outside_numbers_do_not_open_account(g, bad):
    qid = g.open("number", precision=1, minimum="1", maximum="2")
    with pytest.raises(QuizError):
        g.play(9, qid, bad)
    assert g.view()["stats"]["members"] == 0


def test_boards_and_history(g):
    for n in range(10):
        qid = g.open()
        g.play(900, qid, "A", 10)
        g.play(7, qid, "B", 50)
        if n == 9:
            assert not g.view(board="rate")["board"]
        g.settle(qid, "A")
    for board in ("rate", "profit", "wealth", "plays"):
        result = g.view(uid=900, board=board)
        assert len(result["board"]) == 2
        assert result["account"]["best"] == 50
        assert result["account"]["profit"] == 500
        assert len(result["history"]) == 10
    assert g.view(board="rate")["board"][0]["rate"] == 100


async def test_web_owner_auth_and_group_guard(env):
    url = "/api/workspace/groups/101/quiz"
    async with client(env) as c:
        assert (await c.get(url)).status_code == 401
        headers = await login(c)
        req = dict(action="save", payload=dict(title="猜总数", kind="number"), operation_id="create-number")
        assert (await c.post(url, json=req, headers={"Origin": ORIGIN})).status_code == 403
        assert (await c.post(url.replace("101", "104"), json=req, headers=headers)).status_code == 403
        assert (await c.post(url, json={**req, "uid": 5}, headers=headers)).status_code == 422
        first = (await c.post(url, json=req, headers=headers)).json()
        assert first["round"]["id"] == 1
        assert (await c.post(url, json=req, headers=headers)).json() == first
        assert (await c.get(url)).json()["rounds"][0]["title"] == "猜总数"
        assert (await c.get(url.replace("101", "102"))).json()["rounds"] == []


def test_live_stakes_allow_manual_close_but_changed_preview_cannot_settle(g):
    qid = g.open()
    opened = g.view(qid=qid)["detail"]
    g.play(1, qid, "A", 50)
    g.play(2, qid, "B", 75)
    assert g.do("close", ref(opened))["round"]["pool"] == 125
    first = g.act(qid, "settle", answer="A")
    second = g.act(qid, "settle", answer="B")
    with pytest.raises(QuizError):
        g.confirm(first)
    assert g.confirm(second)["top"][0]["payout"] == 125
    assert g.view(uid=2)["account"]["balance"] == 1050
