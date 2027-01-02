"""The admin projection mirrors installed choices without opening provider connections."""

from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import pytest

from deploy.qoder_compose import TARGET, render
from packages.core.model_center import catalog
from packages.core.model_center.routing import dashboard
from packages.core.model_center.tasks import TASKS
from test_console_system import ORIGIN, login, console_app, system as system, env as env

URL = "/console/api/workspace/models"


def lookup(info, key):
    return next(item for item in info["tasks"] if item["id"] == key)


def test_read_only_projection_and_masked_catalog(system):
    system.db.set_state(
        "model_catalog",
        "800:qoder_cn",
        {
            "at": 1798836000.33,
            "key": "never_return",
            "models": [
                {
                    "id": "QTest",
                    "name": "Model 1",
                    "vision": True,
                    "context_length": 96000,
                    "credit_multiplier": 0.2,
                    "secret": "never_return",
                },
                {"id": "Bearer never_return"},
                {"id": "bad/example?key=never_return"},
            ],
        },
    )
    with TestClient(console_app(system), base_url=ORIGIN) as client:
        assert client.get(URL).status_code == 401
        login(client)
        with closing(system.db.connect()) as c:
            before = c.execute("select count(*) from state").fetchone()[0]
            before_jobs = c.execute("select count(*) from admin_jobs").fetchone()[0]
            result = client.get(URL)
            assert result.status_code == 200 and "never_return" not in result.text
            d = result.json()
            assert {r["id"] for r in d["tasks"]} == set(TASKS)
            assert len({item["id"] for item in d["tasks"]}) == len(d["tasks"])
            assert not any(item["provider"] == "qoder_cn" for item in d["tasks"])
            row = next(r for r in d["providers"] if r["id"] == "qoder_cn")
            assert row["at"] > 0 and row["models"] == [
                dict(
                    id="QTest",
                    name="Model 1",
                    vision=True,
                    verified=[],
                    context_length=96000,
                    credit_multiplier=0.2,
                )
            ]
            assert {s["id"] for s in d["scopes"] if s["kind"] == "group"} == {"group:101", "group:102"}
            assert client.get(URL + "?scope=group:103").status_code == 403
            assert client.get(URL + "?days=500").status_code == 400
            assert not any(lookup(d, key)["override"] for key in ("chat.direct", "chat.judge"))
            assert c.execute("select count(*) from state").fetchone()[0] == before
            assert c.execute("select count(*) from admin_jobs").fetchone()[0] == before_jobs
            assert not c.execute("select * from model_reservations").fetchall()


def test_mixed_legacy_group_and_private_policies(system):
    s = system.s.model_copy(
        update={
            "hybrid_enabled": True,
            "local_llm_model": "Qwen-One",
            "llm_base_url": "https://example.org/v1",
            "llm_model": "ds-one",
            "llm_summary_model": "ds-two",
            "vision_model": "vision",
        }
    )
    db = system.db
    db.set_state("chat_backend", "default", "gpt")
    db.set_state("chat_backend", "group:102", "deepseek")
    db.set_state("gpt_reasoning", "800", dict(direct="max", automatic="high", seconds=300))
    db.set_state("gpt_tiering", "800", dict(mode="original"))
    db.set_state("gpt_tiering", "800:private:900", dict(mode="smart"))
    db.set_state("agent_autonomous", "800:private:900", dict(enabled=True, revision=1))
    db.set_state(
        "hybrid", "800:group:101", dict(mode="hybrid", tasks={"judge": True, "url": True}, revision="x")
    )
    db.set_state("hybrid", "800:runtime", dict(available=True, configured=True, model="Qwen-One"))
    group = dashboard(s, db, "group:101")
    assert lookup(group, "chat.judge")["provider"] == "qwen"
    assert (
        lookup(group, "chat.direct")["provider"] == "gpt" and lookup(group, "chat.direct")["effort"] == "max"
    )
    assert lookup(group, "chat.automatic")["effort"] == "high"
    assert lookup(group, "memory.compaction")["model"] == "ds-two"
    assert lookup(group, "sticker.choose")["model"] == "ds-one"
    other = dashboard(s, db, "group:102")
    assert lookup(other, "chat.direct")["model"] == "ds-one"
    assert lookup(other, "chat.vision")["model"] == "vision"
    assert lookup(other, "link.summary")["model"] == "ds-two"
    assert lookup(dashboard(s, db), "chat.judge")["overrides"] == 2
    assert lookup(dashboard(s, db, "private"), "private.agent")["effort"] == "smart"
    db.set_state("hybrid", "800", dict(enabled=False))
    disabled = dashboard(s, db, "group:101")
    assert lookup(disabled, "chat.judge")["provider"] == "gpt" and group["revision"] != disabled["revision"]


async def test_directory_failure_keeps_previous_model_ids_no_completion(system):
    from packages.core.model_center.qoder import QoderError

    client = AsyncMock()
    client.configured = True
    client.catalog.return_value = [dict(id="local-example", name="Example")]
    assert await catalog.refresh(system.router, "qoder_cn", client=client)
    before = dashboard(system.s, system.db)
    client.catalog.side_effect = QoderError("auth_error")
    assert not await catalog.refresh(system.router, "qoder_cn", client=client)

    def provider(d):
        return next(r for r in d["providers"] if r["id"] == "qoder_cn")

    after = provider(dashboard(system.s, system.db))
    assert after["models"] == provider(before)["models"] and after["status"] == "unavailable"
    assert not client.complete.called and not client.complete_message.called


def test_optional_compose_binds_only_approved_roles(tmp_path):
    key = tmp_path / "client-key"
    key.write_text("not-a-real-credential")
    key.chmod(0o600)
    base = Path("compose.yaml").read_text()
    for roles in (["qqbot"], ["qqbot", "gmail"]):
        out = render(base, key, roles)
        assert "not-a-real-credential" not in out and out.count(TARGET) == len(roles)
        assert all(
            '"read_only": true' in line and '"create_host_path": false' in line
            for line in out.splitlines()
            if TARGET in line
        )
        assert "\n".join(line for line in out.splitlines() if TARGET not in line) == base.rstrip("\n")
        with pytest.raises(ValueError):
            render(out, key)
    with pytest.raises(ValueError):
        render(base, key, ("worker",))
    key.chmod(0o644)
    with pytest.raises(ValueError):
        render(base, key)
