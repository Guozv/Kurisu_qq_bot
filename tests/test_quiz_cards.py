"""Group notices travel through the real outbox and an offline NeroNet transport."""
import base64
import json
from io import BytesIO
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image, ImageDraw

from packages.core import quiz, quiz_cards
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import NapCatClient
from packages.core.notifications import Dispatcher
from packages.core.quiz_rules import checked_answer, normalize

CHOICE = dict(kind="choice", title="谁先晋级？", options=["南风", "暮云"])


def _segments(event, q):
    return quiz_cards.prepare({"id": 1, "body": json.dumps({"event": event, "round": q})})


def _check_image(segments):
    assert [s["type"] for s in segments] == ["text", "image"]
    assert segments[0]["data"]["text"].startswith("【竞猜】")
    raw = base64.b64decode(segments[1]["data"]["file"].removeprefix("base64://"), validate=True)
    with Image.open(BytesIO(raw)) as card:
        assert card.format == "PNG" and card.width == 960 and 400 < card.height < 3000
        card.verify()


@pytest.mark.parametrize("params,expected", [
    (dict(kind="number", minimum="-5.25", maximum="-0.01", precision=2, unit="度"), "-0.01"),
    (dict(kind="time", date="2030-04-08", minimum="2030-04-09 01:30", maximum="2030-04-09 02:30"),
     "2030-04-09 01:30:00"),
    (dict(kind="duration", maximum="3:01"), "0:03:01"),
])
def test_open_card_examples_respect_precision_bounds_and_date(params, expected):
    q = dict(normalize(dict(title="猜一猜", deadline=1901880000, fee=75, **params), 0), id=12)
    segments = _segments("open", q)
    _check_image(segments)
    assert checked_answer(q, quiz_cards.example(q)) == expected
    text = segments[0]["data"]["text"]
    assert "2030-04-08 20:00:00" in text and f"#竞猜 12 {expected}" in text


def test_long_options_and_settlement_show_all_required_text(monkeypatch):
    drawn = []
    original = ImageDraw.ImageDraw.text

    def track(self, xy, text, *args, **kwargs):
        drawn.append(text)
        return original(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", track)
    q = dict(normalize(dict(kind="choice", title="长"*80, options=[str(i)+"字"*29 for i in range(8)]), 0), id=12)
    _check_image(_segments("open", q))
    assert "H" in drawn and sum(s.count("字") for s in drawn) == 8*29
    assert "手动封盘" in drawn and "#竞猜 12 A 100" in drawn
    drawn.clear()
    top = [dict(name=n, net=v, answer="H") for n, v in zip("甲乙丙丁", [800, 500, 200, 50], strict=True)]
    q.update(answer="H", top=top, count=8, pool=2000, winners=4)
    _check_image(_segments("settled", q))
    assert "正确答案" in drawn and "H  ·  7" in "".join(drawn)
    assert [s for s in drawn if s.startswith("+")] == ["+800", "+500", "+200"]
    assert "丁" not in drawn


def test_settlement_fallback_and_short_announcements(monkeypatch):
    def broken(event, q):
        raise OSError("missing font")

    monkeypatch.setattr(quiz_cards, "render", broken)
    q = dict(normalize(CHOICE, 0), id=13, answer="B", count=2, winners=1, pool=200,
             top=[dict(name="选手", answer="B", net=100)])
    for event, detail in [("open", "A. 南风"), ("closed", "等待开奖"), ("settled", "净收益 +100"),
                          ("cancelled", "全额退还")]:
        segments = _segments(event, q)
        assert len(segments) == 1 and segments[0]["type"] == "text"
        text = segments[0]["data"]["text"]
        assert text.startswith("【竞猜】") and detail in text
    q.update(winners=0, top=[])
    assert "无人猜中" in _segments("settled", q)[0]["data"]["text"]
    q.update(count=0)
    assert "无人参与" in _segments("settled", q)[0]["data"]["text"]


@pytest.fixture
async def env(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=201, allowed_groups="101,102",
                        onebot_access_token="test", napcat_http_url="http://onebot.test",
                        qq_protocol_backend="neronet")
    db = Database(settings.database_path)
    store = quiz.QuizStore(settings, db)
    draft = store.manage(101, 201, "save", CHOICE, "save")["round"]
    preview = store.manage(101, 201, "open", {"id": draft["id"], "version": draft["version"]}, "open")
    store.manage(101, 201, "confirm", {"token": preview["token"]}, "confirm-open")
    state = SimpleNamespace(db=db, store=store, sent=[], receipt={"status": "ok", "retcode": 0,
                                                                "data": {"message_id": "-9988"}})

    def handle(req):
        if req.url.path == "/get_login_info":
            return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"user_id": 800}})
        if req.url.path == "/get_status":
            return httpx.Response(200, json={"status": "ok", "retcode": 0, "data": {"online": True}})
        assert req.url.path == "/send_group_msg"
        state.sent.append(json.loads(req.content))
        if state.receipt is None:
            raise httpx.ReadTimeout("no reply")
        return httpx.Response(200, json=state.receipt)

    client = NapCatClient(settings, httpx.MockTransport(handle))
    state.dispatcher = Dispatcher(settings, db, client)
    yield state
    await state.dispatcher.close()


async def dispatch(env):
    await env.dispatcher.tick()
    if env.dispatcher.media_task:
        await env.dispatcher.media_task
    with env.db.transaction() as c:
        return [r[0] for r in c.execute("SELECT status FROM outbox ORDER BY id")]


async def test_neronet_one_message_and_quote_saved_in_same_transaction(env, monkeypatch):
    ack = quiz.acknowledge
    recorded = []

    def record(c, row, message_id):
        assert c.in_transaction
        assert c.execute("SELECT status FROM outbox WHERE id=?", (row["id"],)).fetchone()[0] == "sent"
        ack(c, row, message_id)
        recorded.append(message_id)

    monkeypatch.setattr(quiz, "acknowledge", record)
    assert await dispatch(env) == ["sent"]
    assert recorded == ["-9988"]
    assert len(env.sent) == 1 and env.sent[0]["group_id"] == 101
    _check_image(env.sent[0]["message"])
    assert env.store.quoted(101, "-9988") == 1
    assert env.store.quoted(102, "-9988") is None
    assert await dispatch(env) == ["sent"]
    assert len(env.sent) == 1


@pytest.mark.parametrize("receipt", [
    None,
    {"status": "ok", "retcode": 0, "data": {}},
    {"status": "ok", "retcode": 0, "data": {"message_id": True}},
    {"status": "ok", "retcode": 0, "data": {"message_id": "0"}},
    {"status": "ok", "retcode": 0, "data": {"message_id": "junk"}},
    {"status": "ok", "retcode": False, "data": {"message_id": "123"}},
    {"status": "failed", "retcode": 1500, "message": "NERONET_SEND_UNCONFIRMED"},
])
async def test_unknown_send_never_replays_or_issues_quote(env, receipt):
    env.receipt = receipt
    assert await dispatch(env) == ["uncertain"]
    assert await dispatch(env) == ["uncertain"]
    assert len(env.sent) == 1
    with env.db.transaction() as c:
        assert not c.execute("SELECT 1 FROM quiz_quotes").fetchone()


@pytest.mark.parametrize("reason", ["revoke", "disable", "close", "reroute"])
async def test_recheck_after_render(env, monkeypatch, reason):
    async def change():
        if reason == "revoke":
            env.db.set_state("access", "groups", [102])
        elif reason == "disable":
            env.db.set_state("features", "quiz", False)
        else:
            with env.db.transaction() as c:
                if reason == "close":
                    c.execute("UPDATE quiz_rounds SET status='closed'")
                else:
                    c.execute("UPDATE outbox SET target_id=102")

    monkeypatch.setattr(env.dispatcher, "_reserve_send", change)
    assert await dispatch(env) == ["cancelled"]
    assert not env.sent


async def test_text_fallback_preserves_quote_then_closed_and_settled(env, monkeypatch):
    def broken(event, q):
        raise OSError("missing font")

    with monkeypatch.context() as m:
        m.setattr(quiz_cards, "render", broken)
        assert await dispatch(env) == ["sent"]
    assert env.store.quoted(101, "-9988") == 1
    assert len(env.sent[0]["message"]) == 1 and "A. 南风" in env.sent[0]["message"][0]["data"]["text"]
    env.store.play(101, 301, "阿夏", "bet", 1, "A", 50, "bet")
    q = env.store.view(101, qid=1)["detail"]
    closed = env.store.manage(101, 201, "close", {"id": 1, "version": q["version"]}, "close")["round"]
    env.receipt["data"]["message_id"] = 22
    env.dispatcher.next_send = 0
    assert await dispatch(env) == ["sent", "sent"]
    assert len(env.sent[1]["message"]) == 1 and "已封盘" in env.sent[1]["message"][0]["data"]["text"]
    preview = env.store.manage(101, 201, "settle", {"id": 1, "version": closed["version"], "answer": "A"},
                               "settle")
    env.store.manage(101, 201, "confirm", {"token": preview["token"]}, "confirm-settle")
    env.receipt["data"]["message_id"] = 33
    env.dispatcher.next_send = 0
    assert await dispatch(env) == ["sent", "sent", "sent"]
    assert len(env.sent) == 3
    _check_image(env.sent[2]["message"])
    assert env.store.quoted(101, 22) is None and env.store.quoted(101, 33) is None


@pytest.mark.parametrize("mutation", [
    "body='{}'",
    "message_format='text'",
    "target_kind='private'",
    "target_id=102",
    "dedupe_key='quiz:801:101:1:open'",
])
async def test_tampered_notice_is_cancelled_before_preparation(env, mutation):
    with env.db.transaction() as c:
        c.execute("UPDATE outbox SET " + mutation)
    assert await dispatch(env) == ["cancelled"]
    assert not env.sent
