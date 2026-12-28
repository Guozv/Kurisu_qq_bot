"""Owner-only confirmations, metrics and expiry checks for verified deliverables."""

from contextlib import closing
import pytest

from apps.qqbot.document_chat import answer
from packages.core import personal_delivery
from test_document_agent import doc as doc, out
from test_admin_management import client, login, env as env
from test_private_documents import req


@pytest.mark.parametrize("status", ["failed", "uncertain", "sent", "pending", "sending"])
async def test_resolve_missing_once(doc, status):
    await answer(doc.router, req("只保留第 2 到 4 页", reply_message_id=99))
    row = out(doc.db)[0]
    with doc.db.transaction() as c:
        c.execute("UPDATE outbox SET attempts=1,status=? WHERE id=?", (status, row["id"]))
    path = "/api/workspace/agent/exports/" + row["body"][:24] + "/retry"
    body = {"confirmed_missing": True, "attempts": 1}
    async with client(doc) as c:
        assert (await c.post(path, json=body)).status_code in {401, 403}
        headers = await login(c)
        assert (await c.post(path, json=body)).status_code == 403
        assert (await c.post(path, headers=headers, json={"attempts": 1})).status_code == 422
        response = await c.post(path, headers=headers, json=body)
        if status in {"failed", "uncertain"}:
            assert response.status_code == 200
            assert out(doc.db)[0]["status"] == "pending"
            assert personal_delivery.allowed(doc.s, doc.db, out(doc.db)[0])
        else:
            assert response.status_code == 409
        assert (await c.post(path, headers=headers, json=body)).status_code == 409
        assert len(out(doc.db)) == 1


async def test_execution_record_and_feedback_no_raw_values(doc):
    await answer(doc.router, req("只保留第 2 到 4 页", reply_message_id=99))
    aid = out(doc.db)[0]["body"][:24]
    async with client(doc) as c:
        h = await login(c)
        path = "/api/workspace/agent/"
        file = (await c.get(path + "overview?view=jobs")).json()["exports"][0]
        assert file["count"] == 3 and file["total"] == 8 and file["requests"] == 0
        assert file["tools"][-1]["name"] == "verify_artifact" and file["tools"][-1]["ok"]
        vote = dict(kind="pdf", ref=aid, choice="wrong_scope")
        assert (await c.post(path + "feedback", headers=h, json=vote)).is_success
        vote["choice"] = "This raw answer must not be stored"
        assert (await c.post(path + "feedback", headers=h, json=vote)).status_code == 422
        doc.lib.change(1, 1, "delete")
        assert not (await c.get(path + "overview?view=jobs")).json()["exports"]
        with closing(doc.db.connect()) as db:
            assert not db.execute("SELECT 1 FROM agent_pdf_checks").fetchone()
            assert db.execute("SELECT choice FROM agent_task_votes").fetchone()[0] == "wrong_scope"
