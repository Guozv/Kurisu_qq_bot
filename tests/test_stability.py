import json
from unittest.mock import AsyncMock, Mock
import pytest

from apps.qqbot.router import Request
from apps.qqbot.transport import send_reply
from packages.core import ai_egress, personal_delivery, stability
from packages.core.agent_metrics import Metrics, RUN
from packages.core.chat import ConversationScope
from packages.core.chat_delivery import DeliveryLog
from packages.core.config import Settings
from packages.core.db import Database


@pytest.fixture
def env(tmp_path, monkeypatch):
    s = Settings(_env_file=None, bot_qq=800, owner_qq=900, allowed_groups="101", data_dir=tmp_path)
    db = Database(s.database_path)
    personal_delivery.install(s, db)
    monkeypatch.setattr(ai_egress, "_db", None)
    monkeypatch.setattr(ai_egress, "_required", False)
    ai_egress.configure(db, tmp_path)
    return s, db


@pytest.mark.parametrize("mode", ["ok", "revoked", "offline", "missing", "timeout", "disabled", "superseded"])
async def test_retry_before_submission_only(env, mode):
    s, db = env
    send = AsyncMock(return_value={"message_id": 7} if mode != "missing" else {})
    send.available = Mock(side_effect=[mode in ("missing", "timeout"), mode != "offline"])
    if mode == "timeout":
        send.side_effect = TimeoutError
    allowed = Mock(side_effect=[True, mode != "revoked"])
    log = DeliveryLog(db)
    scope = ConversationScope(800, "private", 900)
    req = Request(800, 900, "private", 900, "secret", message_id=1)
    report = await send_reply(log, scope, req, "private-body", send, allowed, retry_text=mode!="disabled",
                              retry_current=lambda: mode != "superseded")
    assert report.state == ("sent" if mode=="ok" else "uncertain" if mode in ("missing","timeout") else "failed")
    assert send.await_count == int(mode in ("ok","timeout","missing"))
    assert log.seen(scope, req)
    assert await send_reply(log, scope, req, "duplicate", send, lambda: True, retry_text=True) is None
    stats = stability.dashboard(s, db)
    assert stats["chat"]["counts"]["duplicates"] == 1
    assert stats["chat"]["counts"]["retry"] == int(mode in ("ok","offline"))
    assert "private-body" not in json.dumps(stats)
    assert "secret" not in json.dumps(stats)


def test_network_telemetry_boundaries(env):
    s, db = env
    m = Metrics(s, db)
    with m.track("auto"):
        ai_egress.observe(ok=True, reused=True, first_ms=22, total_ms=79)
    job = RUN.set({"kind":"patrol"})
    try:
        ai_egress.observe(ok=False, reused=False, kind="quota", tcp_ms=9)
        ai_egress.observe(ok=False, reused=False, kind="secret error")
    finally:
        RUN.reset(job)
    stats = stability.dashboard(s, db)
    a, b = stats["network"]
    assert a["source"] == "auto" and a["reused"] == 1
    assert a["timing"]["total_ms"]["p95"] == 79 and a["timing"]["tls_ms"] is None
    assert b["source"] == "patrol" and b["errors"] == {"quota":1, "unknown":1}
    db.set_state("personal_delivery","active",{"bot":800,"owner":901})
    assert stability.dashboard(s, db) == {}


def test_only_valid_owner_references_recoverable(env):
    s, db = env
    with db.transaction() as c:
        personal_delivery.queue_report(s,db,c,key="internal",title="private-subject",summary="private",body="")
        c.execute("UPDATE outbox SET status='uncertain'")
    stats = stability.dashboard(s,db)
    assert len(stats["outbox"]["issues"]) == 1
    assert "private-subject" not in str(stats)
    with db.transaction() as c:
        c.execute("UPDATE personal_packages SET expires=0")
    assert not stability.dashboard(s,db)["outbox"]["issues"]
