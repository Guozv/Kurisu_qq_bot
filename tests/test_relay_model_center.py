"""Offline relay model routing, with the real on-disk queue and synthetic providers."""
import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from packages.core import relay_ai, relay_models, relay_precheck
from packages.core.model_center import pins
from packages.core.model_center.routing import ModelPolicy
from packages.core.relay_ai import RelayAIError
from packages.core import relay_prescreen_queue as queue
from test_relay_ai import env as env, item
from test_relay_capture import picture
from test_relay_precheck import staged as staged
from test_relay_prescreen_queue import capture, pending, row
from test_relay_purpose import REACTION, _purposes
from test_relay_qwen_text import NAME, enable
from test_relay_retry22 import current_rule, job, lab as lab
from test_relay_two_prompts import INTAKE, OUTBOUND, response


@pytest.fixture
def routes(monkeypatch):
    records, policies = [], {}
    client = SimpleNamespace(complete=AsyncMock())

    def override(task, *, scope):
        return policies.get((pins.current(), task, scope))

    def bind(original, task, *, scope):
        records.append((pins.current(), task, scope))
        choice = override(task, scope=scope)
        if choice and choice.provider == "qoder_cn":
            assert original is None
            return client
        return original

    monkeypatch.setattr(relay_models.runtime, "override", override)
    monkeypatch.setattr(relay_models.runtime, "bind", bind)
    return SimpleNamespace(records=records, policies=policies, client=client)


def save(lab, revision, *, body="同一段公开材料"):
    lab.mid += 1
    data = dict(
        gid="101", mid=str(lab.mid), uid="1024", at=lab.now - 90, name="群友", kind="forward",
        reply="", historical=False, incomplete=False, nodes=[dict(speaker="u1", text=body, images=[])],
    )
    if revision:
        data["model_revision"] = revision
    assert lab.rt.cache.save(data, {}, lambda: True, enqueue_intake=True) == "saved"
    iid = lab.rt.cache.list("101", query=data["mid"])[0][0]["id"]
    lab.now += 1
    return iid


def publish(lab):
    with lab.db.transaction() as c:
        return c.execute(
            "INSERT INTO model_changes(bot,operation,changed_at,changes) VALUES (?,?,?,?)",
            (lab.settings.bot_qq, str(lab.now), lab.now, "[]"),
        ).lastrowid


async def test_legacy_items_revision_batches_and_cache_separation(lab, routes):
    current_rule(lab)
    old, first, second = (save(lab, i) for i in (0, 1, 2))
    for i in (1, 2):
        routes.policies[i, "relay.intake", "source:101"] = ModelPolicy("qoder_cn", "same-model")
    lab.restart()
    for _ in range(3):
        assert await lab.rt.v2.step_intake()
        assert pins.current() is None
    calls = lab.ai.intake_calls
    assert [(c["model"], c["ids"]) for c in calls] == [
        ("qwen", [old]), ("qoder_cn", [first]), ("qoder_cn", [second]),
    ]
    with lab.rt.cache._db() as c:
        assert c.execute("SELECT count(DISTINCT cache_key) FROM relay_assessments").fetchone()[0] == 3
        counts = dict(c.execute("SELECT model,sum(requests) FROM relay_model_usage GROUP BY model"))
        assert counts == {"qwen": 1, "qoder_cn": 2}


async def test_retry_and_approval_keep_snapshot_after_restart(lab, routes):
    rule = current_rule(lab)
    routes.policies[7, "relay.intake", "source:101"] = ModelPolicy("qoder_cn", "intake-model")
    routes.policies[7, "relay.outbound", "rule:" + rule["id"]] = ModelPolicy("qoder_cn", "out-model")
    iid = save(lab, 7)

    async def fail(*args, **kwargs):
        raise RelayAIError("模拟繁忙", error_code="busy", deferred=True)

    lab.ai.intake_handler = fail
    assert await lab.rt.v2.step_intake()
    assert job(lab, iid)["attempts"] == 0
    lab.now += 3
    lab.restart()
    lab.ai.intake_handler = None
    with pins.pinned(99):
        assert await lab.rt.v2.step_intake()
        assert await lab.rt.v2.step_outbound()
        assert pins.current() == 99
        assert await lab.rt.v2.step_delivery()
        await lab.rt.v2.step_delivery()
    assert [c["model"] for c in lab.ai.intake_calls + lab.ai.outbound_calls] == ["qoder_cn"] * 3
    assert len(lab.outbox()) == 1


@pytest.mark.parametrize("mode", ["local", "manual"])
async def test_non_model_outbound_cannot_be_replaced(lab, routes, mode):
    rule = current_rule(lab, outbound_model=mode)
    routes.policies[5, "relay.outbound", "rule:" + rule["id"]] = ModelPolicy("qoder_cn", "ignored")
    iid = save(lab, 5)
    await lab.rt.v2.step_intake()
    await lab.rt.v2.step_outbound()
    assert not lab.ai.outbound_calls
    assert job(lab, iid, "outbound")["model"] == mode
    assert not lab.outbox()


async def test_prescreen_checkpoint_ignores_qq_supplied_revision(lab, monkeypatch):
    first = publish(lab)
    message = row(lab)
    message["_model_revision"] = first + 123
    assert await capture(lab, message, _defer=True) == "deferred"
    with lab.rt.cache._db() as c:
        assert c.execute("SELECT model_revision FROM relay_prescreen_models").fetchone()[0] == first
    lab.now += 40
    assert publish(lab) > first
    lab.restart()
    lab.rt.capture.napcat.call.return_value = message
    lab.rt.capture.media._image_bytes = AsyncMock(return_value=picture())
    vote = AsyncMock(return_value="standalone")
    monkeypatch.setattr(relay_precheck, "screen", vote)
    assert await lab.rt.capture.retry_prescreen()
    assert vote.await_args.args[1]["model_revision"] == first
    assert lab.rt.cache.list()[0][0]["model_revision"] == first
    assert not pending(lab)
    with lab.rt.cache._db() as c:
        assert not c.execute("SELECT 1 FROM relay_prescreen_models").fetchone()


async def test_old_prescreen_references_pin_zero(lab):
    assert await capture(lab, row(lab), _defer=True) == "deferred"
    publish(lab)
    lab.restart()
    assert queue.claim(lab.rt.cache, 3600)["model_revision"] == 0


@pytest.mark.parametrize("stage,entry", [("intake", INTAKE), ("outbound", OUTBOUND)])
async def test_qoder_receives_only_redacted_projection(env, routes, stage, entry):
    enable(env)
    source = item(4, NAME, model_revision=6)
    scope = "source:" + source["gid"] if stage == "intake" else "rule:abc"
    task = "relay." + stage
    routes.policies[6, task, scope] = ModelPolicy("qoder_cn", "review-model")
    routes.client.complete.return_value = response(entry)
    with relay_models.select(task, scope, 6):
        result, rejected, _ = await getattr(env.ai, "evaluate_" + stage)(
            "qoder_cn", [source], lambda: True, vision=False
        )
    assert not rejected
    assessment = result[source["id"]]
    assert (assessment["model"], assessment["model_version"]) == ("qoder_cn", "review-model")
    assert routes.records == [(6, task, scope)]
    sent = json.dumps(routes.client.complete.await_args.args[0], ensure_ascii=False)
    assert "问待遇" in sent and not any(x in sent for x in ("名字甲", source["uid"], source["gid"], source["id"]))
    assert not env.requests
    env.gpt.complete.assert_not_awaited()


async def test_qwen_plain_grant_cannot_cross_to_independent_reaction_model(env, routes):
    enable(env)
    source = item(7, NAME)
    scope = "source:" + source["gid"]
    routes.policies[2, "relay.reaction", scope] = ModelPolicy("qoder_cn", "model")
    env.answers = [response(REACTION)]
    with relay_models.select("relay.intake", scope, 2):
        results, _, _ = await env.ai.evaluate_intake("qwen", [source], lambda: True, vision=False)
    assert NAME in str(env.requests[0])
    assert results[source["id"]]["reaction_check"] == "unavailable"
    routes.client.complete.assert_not_awaited()


async def test_independent_precheck_rechecks_permission_and_uses_own_ledger(staged, routes):
    staged.item["model_revision"] = 9
    routes.policies[9, "relay.precheck", "source:101"] = ModelPolicy("qoder_cn", "vision")
    routes.client.complete.side_effect = [_purposes("reaction"), _purposes("standalone")]
    assert await relay_precheck.screen(staged.rt, staged.item, staged.images, lambda: True) == "disputed"
    assert routes.records == [(9, "relay.precheck", "source:101")] * 2
    assert "名字甲" not in str(routes.client.complete.await_args.args)
    with staged.rt.cache._db() as c:
        assert dict(c.execute("SELECT model,requests FROM relay_model_usage WHERE stage='precheck'")) == {"qoder_cn": 2}
    assert await relay_precheck.screen(staged.rt, staged.item, staged.images, lambda: False) == "skipped"
    assert routes.client.complete.await_count == 2 and not staged.calls


async def test_local_limits_and_meter(env, routes, monkeypatch):
    source = item(1, "公开记录")
    scope = "source:" + source["gid"]
    routes.policies[4, "relay.intake", scope] = ModelPolicy("qwen", "Qwen-test", output_limit=177)
    entries = []

    @contextmanager
    def record(*args):
        fields = {}
        entries.append((args, fields))
        yield fields

    monkeypatch.setattr(relay_ai, "track", record)
    env.answers = [response(INTAKE)]
    with relay_models.select("relay.intake", scope, 4):
        await env.ai.evaluate_intake("qwen", [source], lambda: True, vision=False)
    assert env.bodies[0]["max_tokens"] == 177
    assert entries == [(("relay.intake", scope, "qwen", "Qwen-test"), {"input_tokens": 110, "output_tokens": 30})]


async def test_real_router_pins_model_but_rechecks_scope_and_qoder_limit(env):
    from packages.core.model_center import runtime

    store = enable(env)
    db, bot = env.db, env.settings.bot_qq
    scope = "source:71829343"
    models = ["first-vision", "second-vision"]
    db.set_state("model_catalog", f"{bot}:qoder_cn", {
        "at": 1, "models": [{"id": name, "vision": True} for name in models],
    })
    db.set_state("model_probes", f"{bot}:qoder_cn", {name: {"json": True} for name in models})
    db.set_state("model_limits", str(bot), {"daily": 1, "hourly": 1})
    previous = None
    for revision, name in enumerate(models, 1):
        policy = {"provider": "qoder_cn", "model": name, "fallback": "wait"}
        record = {"routes": [{"scope": scope, "task": "relay.intake", "before": previous, "after": policy}]}
        with db.transaction() as c:
            c.execute(
                "INSERT INTO model_changes(revision,bot,operation,changed_at,changes) VALUES(?,?,?,?,?)",
                (revision, bot, name, 101 + revision, json.dumps(record)),
            )
            c.execute("INSERT OR REPLACE INTO model_routes VALUES(?,?,?,?,?)",
                      (bot, scope, "relay.intake", json.dumps(policy), revision))
        previous = policy

    qoder = SimpleNamespace(configured=True, complete=AsyncMock(return_value=response(INTAKE)))
    router = runtime.ModelRouter(env.settings, db, app=env, qoder=qoder)
    with router.activate(), relay_models.select("relay.intake", scope, 1) as route:
        assert route.provider("qwen") == "qoder_cn"
        rows = [item(1, NAME)]
        result, _, _ = await env.ai.evaluate_intake("qoder_cn", rows, lambda: True, vision=False)
        assert result[rows[0]["id"]]["model_version"] == models[0]
        assert qoder.complete.await_args.kwargs["model"] == models[0]
        with pytest.raises(RelayAIError) as failure:
            await env.ai.evaluate_intake("qoder_cn", rows, lambda: True, vision=False)
        assert failure.value.error_code == "rate_limit"
        db.set_state("model_limits", str(bot), {"daily": 2, "hourly": 2})
        config = db.get_state("relay", store.key)
        config["sources"]["71829343"]["models"] = False
        db.set_state("relay", store.key, config)
        with pytest.raises(RelayAIError):
            await env.ai.evaluate_intake("qoder_cn", rows, lambda: True, vision=False)

    qoder.complete.assert_awaited_once()
    with db.transaction() as c:
        assert c.execute("SELECT COUNT(*) FROM model_reservations WHERE provider='qoder_cn'").fetchone()[0] == 1
        row = c.execute("SELECT task,scope,provider,model,revision FROM model_calls WHERE outcome='ok'").fetchone()
        assert tuple(row) == ("relay.intake", scope, "qoder_cn", models[0], 1)
    assert not env.requests
    env.gpt.complete.assert_not_awaited()


async def test_independent_reaction_uses_its_own_model_and_does_not_copy_verdict(env, routes):
    source = item(4, "已匿名的公开内容")
    scope = "source:" + source["gid"]
    routes.policies[3, "relay.intake", scope] = ModelPolicy("qoder_cn", "first")
    routes.policies[3, "relay.reaction", scope] = ModelPolicy("qoder_cn", "second")
    routes.client.complete.side_effect = [response(REACTION), _purposes("standalone")]
    with relay_models.select("relay.intake", scope, 3):
        result, _, meta = await env.ai.evaluate_intake("qoder_cn", [source], lambda: True, vision=False)
    assert result[source["id"]]["reaction_check"] == "disputed"
    assert routes.records == [(3, "relay.intake", scope), (3, "relay.reaction", scope)]
    assert "来自首轮" not in str(routes.client.complete.await_args.args)
    assert meta["reaction_usage"]["model"] == "qoder_cn"


async def test_library_review_respects_separate_provider_and_anonymity(env, routes):
    enable(env)
    source = item(4, NAME, model_revision=8)
    scope = "source:" + source["gid"]
    routes.policies[8, "relay.review", scope] = ModelPolicy("qoder_cn", "review")
    routes.client.complete.return_value = json.dumps({"1": {"score": 80, "tag": "剧情反转"}})
    with relay_models.source("review", source):
        result, _ = await env.ai.review([source], lambda: True, image_ocr=True)
    assert result[source["id"]]["score"] == 80
    assert routes.records == [(8, "relay.review", scope)]
    assert "名字甲" not in str(routes.client.complete.await_args.args)


async def test_explicit_manual_model_and_disabled_source_win(lab, routes):
    current_rule(lab)
    routes.policies[1, "relay.intake", "source:101"] = ModelPolicy("qoder_cn", "ignored")
    iid = save(lab, 1)
    lab.rt.cache.enqueue_job(iid, "101", "intake", model="gpt", rule_id="manual:intake:gpt")
    assert await lab.rt.v2.step_intake()
    assert [c["model"] for c in lab.ai.intake_calls] == ["gpt"]
    lab.add_source(models=False, images=False)
    await lab.rt.v2.step_intake()
    assert len(lab.ai.intake_calls) == 1
    assert not lab.outbox()


async def test_gpt_override_does_not_bypass_gpt_quota(lab, routes):
    lab.enable_v2(gpt_daily_limit=0)
    current_rule(lab)
    routes.policies[7, "relay.intake", "source:101"] = ModelPolicy("gpt", "scorer")
    iid = save(lab, 7)
    assert await lab.rt.v2.step_intake()
    assert job(lab, iid)["status"] == "waiting_intake_quota"
    assert not lab.ai.intake_calls and not lab.outbox()


async def test_reassessment_splits_versions_and_never_writes_live_ratings(tmp_path, routes):
    from packages.core.relay_reassessment import start_reassessment
    from packages.core.relay_stages.reassessment import step_reassessment
    from test_relay_reassessment import rejected
    from test_relay_two_routes import first, history, ready
    from test_relay_v2 import V2Lab

    service = V2Lab(tmp_path)
    ready(service)
    old, new = rejected(service), rejected(service, age=62)
    with service.rt.cache._db(write=True) as conn:
        conn.execute("UPDATE items SET payload=json_set(payload, '$.model_revision', 6) WHERE id=?", (new,))
    routes.policies[6, "relay.reassessment", "source:101"] = ModelPolicy("qoder_cn", "auditor")
    service.ai.intake_fn = lambda *args: first("屎", share_score=12)
    before = history(service.rt.cache)
    assert start_reassessment(service.rt, "isolated")
    assert await step_reassessment(service.rt.v2)
    service.restart()
    assert await step_reassessment(service.rt.v2)
    assert {c["model"]: c["ids"] for c in service.ai.intake_calls} == {"qwen": [old], "qoder_cn": [new]}
    assert history(service.rt.cache) == before
    assert not service.outbox()
