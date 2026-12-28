"""Synthetic copy-only calculations; fake model, sandbox and delivery."""

import base64
from contextlib import closing
import json
from unittest.mock import AsyncMock

import pytest

from packages.core import artifact_view, owner_tools, personal_delivery, workflow_private, workflow_state
from packages.core.profile_memory import ProfileError, packed
from scripts import sandbox_host
from test_admin_management import env as env
from test_private_documents import archive
from test_workflow import agent as agent, q, scripted, reply, claim
from test_workflow_private import document, program, result

AID = "e" * 24
GOAL = "再用 Python 计算这一份的总计并生成 CSV"
CONCLUSION = "共有五个样本且分类总计正确"


async def copy(agent, ext="csv", parents=1):
    docs = []
    for i in range(parents):
        row = await document(agent, f"secret{i}.csv", b"private_original_header,hidden\na,500")
        docs.append({"id": row["id"], "version": row["version"]})
    payload = b"category,count\na,2\nb,3\n"
    if ext == "xlsx":
        payload = archive(
            {
                "xl/workbook.xml": '<workbook xmlns:r="rel"><sheets><sheet name="数量" r:id="R1"/></sheets></workbook>',
                "xl/_rels/workbook.xml.rels": '<rels><r Id="R1" Target="worksheets/sheet1.xml"/></rels>',
                "xl/worksheets/sheet1.xml": '<sheet><row r="3"><c r="D3"><v>5</v></c></row></sheet>',
            }
        )
    lib = agent.memory.library
    now = lib.clock()
    with agent.db.transaction() as c:
        c.execute(
            "INSERT INTO owner_artifacts VALUES(?,?,?,?,?,?,?)",
            (AID, lib.scope, "copy." + ext, now, now + 900, packed(docs), payload),
        )
    view, item = await artifact_view.open_artifact(lib, AID, 0)
    return view, item, payload


def submit(agent, view, item):
    text = workflow_private.calculate_artifact(agent, q(GOAL), view, item)
    assert "后台队列" in text
    assert text == workflow_private.calculate_artifact(agent, q(GOAL), view, item)
    return agent.store.claim()


def generated():
    return {
        "text": CONCLUSION,
        "files": [{"name": "result.csv", "data": base64.b64encode(b"total\n5").decode()}],
    }


@pytest.mark.parametrize(("ext", "parents"), [("csv", 2), ("xlsx", 0)])
async def test_copy_only_evidence_and_sandbox(agent, monkeypatch, ext, parents):
    view, item, data = await copy(agent, ext, parents)
    lib = agent.memory.library

    def reject(*args, **kw):
        raise AssertionError("must not touch the original")

    monkeypatch.setattr(lib, "raw", reject)
    monkeypatch.setattr(lib, "_get", reject)
    monkeypatch.setattr(lib, "resolve", reject)
    service = AsyncMock(return_value=generated())
    monkeypatch.setattr(sandbox_host, "request", service)
    model = scripted(
        agent,
        [
            program(f"print(open('/input/input1.{ext}').read())"),
            reply(claims=[claim(1, "共五个样本", "已核实计算输出为 " + CONCLUSION)]),
            reply(accepted=[1]),
        ],
    )
    job = submit(agent, view, item)
    await agent.run(job)
    assert service.await_count == 1
    assert service.await_args.args[-1] == {"input1." + ext: data}
    assert "private_original_header" not in str(model.await_args_list)
    assert "/input/input2" not in str(model.await_args_list)
    assert all(not call.kwargs["web_search"] for call in model.await_args_list)
    row, answer = result(agent, job)
    assert "result.csv" in answer
    with closing(agent.db.connect()) as c:
        plan, _, report = workflow_state.load(c, agent.settings, job["id"])
        assert plan.docs == item["sources"] and plan.artifact == view.artifact_context
        assert len(report["artifacts"]) == 1
        aid = report["artifacts"][0]
        assert aid != AID and aid not in answer
        output = c.execute("select * from owner_artifacts where id=?", (aid,)).fetchone()
        assert json.loads(output["docs"]) == item["sources"] and output["expires"] == item["expires"]
        assert output["body"] == b"total\n5"
    with agent.db.transaction() as c:
        c.execute("DELETE FROM owner_artifacts WHERE id=?", (AID,))
        assert not c.execute("select * from workflow_inputs").fetchone()
    assert not personal_delivery.allowed(agent.settings, agent.db, row)


@pytest.mark.parametrize("action", ["expired", "version", "deleted", "policy", "replaced", "switched"])
async def test_stale_dequeued_job_has_no_model_calls(agent, monkeypatch, action):
    view, item, _ = await copy(agent)
    job = submit(agent, view, item)
    if action == "version":
        agent.memory.library.change(1, 1, "save")
    elif action == "policy":
        agent.db.set_state(owner_tools.POLICY, view.scope, {"python": False, "revision": 1})
    elif action == "switched":
        agent.memory.project("create", name="学业")
        agent.memory.project("switch", project=1)
    else:
        with agent.db.transaction() as c:
            c.execute(
                {
                    "expired": "UPDATE owner_artifacts SET expires=1",
                    "deleted": "DELETE FROM owner_artifacts",
                    "replaced": "UPDATE owner_artifacts SET body=zeroblob(length(body))",
                }[action]
            )
    service = AsyncMock()
    monkeypatch.setattr(sandbox_host, "request", service)
    model = scripted(agent, [])
    await agent.run(job)
    service.assert_not_awaited()
    model.assert_not_awaited()
    assert agent.store.get(job["id"])["state"] == "paused"


async def test_revoked_while_sandbox_running(agent, monkeypatch):
    view, item, _ = await copy(agent)
    job = submit(agent, view, item)

    async def service(*args):
        with agent.db.transaction() as c:
            c.execute("DELETE FROM owner_artifacts WHERE id=?", (AID,))
        return generated()

    monkeypatch.setattr(sandbox_host, "request", service)
    model = scripted(agent, [program("print('/input/input1.csv')")])
    await agent.run(job)
    assert model.await_count == 1
    with closing(agent.db.connect()) as c:
        for table in ("workflow_inputs", "workflow_outputs", "owner_artifacts"):
            assert not c.execute(f"select 1 from {table}").fetchone()


async def test_only_authorized_table(agent):
    view, item, _ = await copy(agent)
    for text in ["不要计算", "定时统计", "再和文件 #1 比较", "根据这个表查 https://example.org 并计算"]:
        with pytest.raises(ProfileError):
            workflow_private.calculate_artifact(agent, q(text), view, item)
    invalid = q(GOAL)
    invalid.kind = "group"
    with pytest.raises(ProfileError):
        workflow_private.calculate_artifact(agent, invalid, view, item)
    with pytest.raises(ProfileError):
        workflow_private.calculate_artifact(agent, q(GOAL), view, dict(item, artifact="abc"))
    assert not agent.store.claim()


async def test_output_ids_available_after_commit_only(agent, monkeypatch):
    monkeypatch.setattr(sandbox_host, "request", AsyncMock(return_value=generated()))
    req = q("用 Python 分析数据，生成表格")
    tools = owner_tools.OwnerTools(agent, req, None)
    response = await tools.call("analyze_files", {"code": "print(5)"}, "cid")
    assert response["ok"]
    with closing(agent.db.connect()) as c:
        assert req._generated_outputs == [c.execute("SELECT id FROM owner_artifacts").fetchone()[0]]
        assert req._generated_outputs[0] not in str(response)
