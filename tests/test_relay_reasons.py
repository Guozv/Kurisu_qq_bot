"""Offline relay decisions, independent of the sendable picks and blind ballots."""

import json
import re
from unittest.mock import AsyncMock

import pytest

from packages.core.profile_memory import ProfileError
from test_relay_runtime import lab as lab


def verdict(lab, **fields):
    original = lab.models.pick

    async def pick(*args, **kwargs):
        result = await original(*args, **kwargs)
        return {**result, **fields}

    lab.models.pick = pick


@pytest.mark.parametrize(
    "fields,code,score",
    [
        (dict(skip_code="category_mismatch", reported_score=85), "category_mismatch", 85),
        (dict(skip_code="model_skip"), "model_skip", None),
        (dict(reason="没有可安全筛选的材料", skip_code="privacy"), "privacy", None),
        (dict(reason="没有可安全筛选的材料", skip_code="precheck"), "precheck", None),
    ],
)
async def test_rejected_image_explains_the_veto_without_exposing_content(lab, fields, code, score):
    lab.source()
    rule = lab.live()
    key = lab.add("", image=True)
    verdict(lab, ids=[], score=0, category="跳过", **({"reason": "不推荐"} | fields))
    await lab.tick(60)
    view = lab.runtime.view()
    [row] = view["decisions"]
    assert row == dict(
        id=row["id"],
        at=lab.now,
        rule_id=rule["id"],
        rule=rule["name"],
        lane="fun",
        gid="101",
        count=1,
        status="skipped",
        code=code,
        reason=row["reason"],
        score=score,
        threshold=75,
        model="" if code in ("privacy", "precheck") else "qwen",
    )
    assert row["id"] and re.search("[一-龥]", row["reason"])
    assert key not in json.dumps(row) and not view["picks"] and not lab.outbox()
    with pytest.raises(ProfileError):
        lab.action("preview", ids=[key], targets=["202"], pick_id=row["id"])


@pytest.mark.parametrize(
    "category,score,code",
    [
        ("聊天截图", 74, "below_threshold"),
        ("聊天截图", 75, "queued"),
        ("聊天截图", 85, "queued"),
        ("上下文截图", 85, "missing_context"),
    ],
)
async def test_screenshot_threshold_and_context_remain_independent(lab, category, score, code):
    lab.source()
    assert lab.live()["threshold"] == 75
    lab.runtime.capture.napcat.call = history = AsyncMock(return_value={"messages": []})
    key = lab.add("", image=True)
    verdict(lab, category=category, score=score, reason="需要上下文" if category == "上下文截图" else "反转")
    await lab.tick(60)
    view = lab.runtime.view()
    [row] = view["decisions"]
    assert (row["code"], row["score"], row["threshold"]) == (code, score, 75)
    assert bool(history.await_count) == (code == "missing_context")
    if code == "queued":
        [pick] = view["picks"]
        [outbound] = lab.outbox()
        assert row["status"] == "queued" and pick["id"] == row["id"]
        assert json.loads(outbound["ids"]) == pick["ids"] == [key]
    else:
        assert row["status"] == "skipped" and not view["picks"] and not lab.outbox()


@pytest.mark.parametrize("unauthorized_code", ["任意文本", "queued"])
async def test_only_whitelisted_diagnostics_survive_a_model_veto(lab, unauthorized_code):
    lab.source()
    lab.live()
    lab.add("不应写入筛选原因的对话")
    marker = "不应保存的任意模型输出"
    verdict(lab, ids=[], score=0, category=marker, reason=marker, skip_code=unauthorized_code, extra=marker)
    await lab.tick(60)
    [row] = lab.runtime.view()["decisions"]
    assert row["status"] == "skipped" and row["reason"] and not lab.outbox()
    assert row["code"] == "model_skip"
    assert marker not in str(row) and "不应写入筛选原因的对话" not in str(row)
    with lab.db.transaction() as c:
        record = c.execute(
            "SELECT * FROM relay_decisions JOIN relay_decision_details USING(scope,id) WHERE id=?",
            (row["id"],),
        ).fetchone()
        assert marker not in str(dict(record)) and unauthorized_code not in str(dict(record))


@pytest.mark.parametrize("model", ["qwen", "gpt"])
async def test_failed_trial_is_invisible_and_does_not_consume_a_live_batch(lab, model):
    lab.source()
    rule = lab.live(model=model, lane="art")
    lab.add("", image=True)
    lab.models.fail = model
    lab.action("trial", id=rule["id"], rev=rule["rev"])
    await lab.tick()
    assert not lab.runtime.view()["decisions"]
    await lab.tick(60)
    view = lab.runtime.view()
    [row] = view["decisions"]
    assert len(lab.models.calls) == 2
    assert (row["status"], row["model"], row["lane"]) == (model + "_error", model, "art")
    assert row["code"] == "model_error" and row["score"] is None and row["reason"]
    assert not view["picks"] and not lab.outbox()


async def test_blind_failures_and_local_trials_stay_out_of_live_decisions(lab):
    lab.source()
    rule = lab.rule()
    lab.add("盲测素材")
    lab.action("trial", id=rule["id"], rev=rule["rev"])
    await lab.tick()
    lab.action("blind_start")
    lab.models.fail = "gpt"
    await lab.tick(35)
    view = lab.runtime.view()
    assert len(lab.models.calls) == 2 and view["picks"][0]["status"] == "trial"
    assert not view["decisions"] and not lab.outbox()


async def test_prefilter_counts_batch_without_a_model_verdict(lab):
    lab.source()
    lab.live(keywords=["需要命中的词"])
    lab.add("第一份合并转发")
    lab.add("另一份合并转发")
    await lab.tick(60)
    [row] = lab.runtime.view()["decisions"]
    assert (row["status"], row["count"], row["score"]) == ("prefiltered", 2, None)
    assert row["code"] == "trigger" and row["reason"] and not lab.models.calls and not lab.outbox()


async def test_legacy_skip_stays_consumed_and_only_fresh_material_is_enqueued(lab):
    lab.source()
    rule = lab.live()
    old = lab.add("", image=True)
    with lab.db.transaction() as c:
        c.execute(
            "INSERT INTO relay_decisions(scope,id,gid,at,rule,batch,pick,status) "
            "VALUES(?, 'old', '101', ?, ?, ?, '', 'skipped')",
            (lab.runtime.key, lab.now, rule["id"], json.dumps([old])),
        )
    await lab.runtime.capture.close()
    lab.restart()
    lab.add("补拉的旧记录", historical=True)
    fresh = lab.add("只有这份新消息允许自动转发")
    await lab.tick(60)
    await lab.tick(60)
    assert [call[1] for call in lab.models.calls] == [((fresh,),)]
    [outbound] = lab.outbox()
    assert json.loads(outbound["ids"]) == [fresh]
    current, previous = lab.runtime.view()["decisions"]
    assert current["code"] == "queued" and previous["code"] == "legacy"
    assert previous["reason"] and previous["score"] is None


async def test_upgrade_skips_unprocessed_old_image_but_next_restart_keeps_new_image(lab):
    lab.source()
    lab.live()
    scope = lab.runtime.key
    lab.add("", image=True)
    # Emulate a running installation before this version recorded a cutoff.
    with lab.db.transaction() as c:
        c.execute("DELETE FROM state WHERE namespace='relay_cutover' AND key=?", (scope,))
    await lab.runtime.capture.close()
    lab.now += 90
    lab.restart()
    cutoff = lab.db.get_state("relay_cutover", scope)
    assert cutoff is not None
    await lab.tick()
    assert not lab.models.calls and not lab.outbox()

    lab.now += 1
    fresh = lab.add("", image=True)
    await lab.runtime.capture.close()
    lab.now += 30
    lab.restart()
    assert lab.db.get_state("relay_cutover", scope) == cutoff
    verdict(lab, category="聊天截图", score=85)
    await lab.tick(29)
    assert not lab.models.calls
    await lab.tick(1)
    assert [call[1] for call in lab.models.calls] == [((fresh,),)]
    [outbound] = lab.outbox()
    assert json.loads(outbound["ids"]) == [fresh]


async def test_recent_skips_do_not_evict_an_older_usable_pick(lab):
    lab.source()
    lab.live()
    chosen = lab.add("仍能预览的精选")
    await lab.tick(60)
    lab.models.score = 74
    lab.add("未达到阈值")
    await lab.tick(60)
    [skip, queued] = lab.runtime.view()["decisions"]
    with lab.db.transaction() as c:
        c.executemany(
            "INSERT INTO relay_decisions(scope,id,gid,at,rule,batch,pick,status) "
            "SELECT scope,?,gid,?,rule,batch,pick,status FROM relay_decisions WHERE id=?",
            [(f"copy-{n}", lab.now + n, skip["id"]) for n in range(1, 101)],
        )
    lab.now += 100
    view = lab.runtime.view()
    assert [row["at"] for row in view["decisions"]] == list(range(lab.now, lab.now - 100, -1))
    [pick] = view["picks"]
    assert pick["id"] == queued["id"]
    preview = lab.action("preview", ids=[chosen], targets=["202"], pick_id=pick["id"])
    assert preview["items"] and len(lab.outbox()) == 1


@pytest.mark.parametrize("code", ["hourly_limit", "duplicate"])
async def test_destination_veto_preserves_the_qualifying_score(lab, code):
    lab.source()
    lab.live(hourly=1)
    verdict(lab, category="合并转发", score=85)
    first = lab.add("第一份素材")
    await lab.tick(60)
    if code == "duplicate":
        # Outside the hourly quota and candidate window, still inside delivery deduplication.
        lab.now += 3601
        lab.add("第一份素材")
    else:
        lab.add("完全不同的新素材")
    await lab.tick(60)
    rejected, queued = lab.runtime.view()["decisions"]
    assert queued["code"] == "queued"
    assert (rejected["status"], rejected["code"], rejected["score"]) == ("skipped", code, 85)
    [outbound] = lab.outbox()
    assert json.loads(outbound["ids"]) == [first]


async def test_threshold_is_a_snapshot_and_clearing_a_source_removes_diagnostics(lab):
    lab.source()
    rule = lab.live()
    lab.models.score = 74
    lab.add("按当时的规则低于门槛")
    await lab.tick(60)
    lab.rule(previous=rule, threshold=90)
    [row] = lab.runtime.view()["decisions"]
    assert (row["score"], row["threshold"]) == (74, 75)
    lab.action("clear", gid="101", rev=lab.runtime.source(101)["rev"])
    assert not lab.runtime.view()["decisions"]
    with lab.db.transaction() as c:
        assert not c.execute("SELECT 1 FROM relay_decision_details WHERE id=?", (row["id"],)).fetchone()


async def test_busy_startup_probe_recovers_without_marking_the_image_used(lab):
    lab.source()
    lab.live(gpt_images=True)
    lab.models.available = False
    key = lab.add("", image=True)
    verdict(lab, category="聊天截图", score=85)
    await lab.tick(60)
    assert not lab.models.calls and not lab.outbox()
    assert lab.models.probes == 1
    view = lab.runtime.view()
    assert view["decisions"][0]["code"] == "vision"
    assert view["probe"]["retry_at"] == lab.now + 30
    lab.models.available = True
    await lab.tick(29)
    assert lab.models.probes == 1 and not lab.outbox()
    await lab.tick(1)
    assert lab.models.probes == 2
    assert [(model, groups, vision) for model, groups, vision, _ in lab.models.calls] == [
        ("qwen", ((key,),), True)
    ]
    assert lab.runtime.view()["decisions"][0]["code"] == "queued"
    assert len(lab.outbox()) == 1
    await lab.tick(600)
    assert lab.models.probes == 2 and len(lab.outbox()) == 1


async def test_probe_respects_provider_retry_time_without_falling_back(lab):
    lab.source()
    lab.live(gpt_images=True)
    lab.add("", image=True)
    original = lab.models.probe
    retry_at = lab.now + 150
    lab.models.probe = AsyncMock(
        return_value=dict(available=False, vision=False, detail="稍后重试", retry_at=retry_at)
    )
    await lab.tick(60)
    await lab.tick(89)
    lab.models.probe.assert_awaited_once()
    assert not lab.models.calls and not lab.outbox()
    lab.models.probe = original
    await lab.tick(1)
    assert len(lab.models.calls) == 1 and lab.models.calls[0][0] == "qwen"


async def test_probe_failure_does_not_relabel_an_already_scored_image(lab):
    lab.source()
    rule = lab.live()
    old = lab.add("", image=True)
    lab.models.score = 70
    verdict(lab, category="聊天截图")
    await lab.tick(60)
    before = lab.runtime.view()
    assert [d["code"] for d in before["decisions"]] == ["below_threshold"]

    await lab.runtime.capture.close()
    lab.restart()
    lab.models.available = False
    lab.models.vision_ready = False
    await lab.tick(10)
    after = lab.runtime.view()
    assert after["decisions"] == before["decisions"]
    assert after["stats"]["prefiltered"] == 0
    assert not lab.outbox()
    # Previously persisted duplicates should not make a historical veto look like a new one.
    with lab.db.transaction() as c:
        assert c.execute("SELECT count(*) FROM relay_decisions").fetchone()[0] == 1
        lab.runtime._record(c, "101", rule["id"], [old], None, "prefiltered", rule=rule, code="vision")
    assert lab.runtime.view()["decisions"] == before["decisions"]
    assert lab.runtime.view()["stats"]["prefiltered"] == 0
    new = lab.add("", image=True)
    with lab.db.transaction() as c:
        lab.runtime._record(c, "101", rule["id"], [old, new], None, "prefiltered", rule=rule, code="vision")
    assert lab.runtime.view()["decisions"][0]["count"] == 1
    assert lab.runtime.view()["stats"]["prefiltered"] == 1


@pytest.mark.parametrize("selected", [True, False])
async def test_live_decisions_only_consume_projected_or_explicitly_rejected_material(lab, selected):
    lab.source()
    lab.live()
    seen, unsafe, broken, deferred = [lab.add(f"第{i}份合并转发") for i in range(4)]
    original = lab.models.pick
    verdict(
        lab,
        _screened=[seen],
        _rejected={unsafe: "privacy", broken: "media"},
        ids=[seen] if selected else [],
        reason="反转" if selected else "不推荐",
    )
    await lab.tick(60)
    view = lab.runtime.view()
    outcome = "queued" if selected else "model_skip"
    assert {(d["code"], d["model"], d["count"]) for d in view["decisions"]} == {
        (outcome, "qwen", 1),
        ("privacy", "", 1),
        ("media", "", 1),
    }
    with lab.db.transaction() as c:
        rows = c.execute(
            "SELECT code,batch,pick FROM relay_decisions JOIN relay_decision_details USING(scope,id)"
        ).fetchall()
    assert {row["code"]: json.loads(row["batch"]) for row in rows} == {
        outcome: [seen],
        "privacy": [unsafe],
        "media": [broken],
    }
    assert all("_screened" not in row["pick"] and "_rejected" not in row["pick"] for row in rows)
    lab.models.pick = original
    await lab.tick(5)
    await lab.tick(5)
    assert len(lab.models.calls) == 2 and lab.models.calls[-1][1] == ((deferred,),)
    assert [json.loads(row["ids"]) for row in lab.outbox()] == ([[seen]] if selected else []) + [[deferred]]


async def test_live_local_rejections_are_grouped_without_an_empty_model_decision(lab):
    lab.source()
    lab.live()
    a, b, c, d = [lab.add(f"第{i}份打包记录") for i in range(4)]
    verdict(
        lab,
        _screened=[],
        _rejected={a: "privacy", b: "input_limit", c: "privacy", d: "precheck"},
        ids=[],
        reason="没有可安全筛选的材料",
    )
    await lab.tick(60)
    await lab.tick(5)
    rows = lab.runtime.view()["decisions"]
    assert len(rows) == 3 and len(lab.models.calls) == 1 and not lab.outbox()
    assert {row["code"]: row["count"] for row in rows} == {"privacy": 2, "input_limit": 1, "precheck": 1}
    assert all(not row["model"] and row["score"] is None and row["status"] == "skipped" for row in rows)


@pytest.mark.parametrize(
    "invalid", ["unseen", "foreign", "overlap", "duplicate", "unknown", "foreign_reject"]
)
async def test_invalid_projection_cannot_consume_material_or_queue_a_pick(lab, invalid):
    lab.source()
    lab.live()
    seen, other = lab.add("第一份合并转发"), lab.add("另一份合并转发")
    screened, rejected = {
        "unseen": ([other], {}),
        "foreign": ([seen, "foreign"], {}),
        "overlap": ([seen], {seen: "privacy"}),
        "duplicate": ([seen, seen], {}),
        "unknown": ([seen], {other: "queued"}),
        "foreign_reject": ([seen], {"foreign": "privacy"}),
    }[invalid]
    original = lab.models.pick
    verdict(lab, _screened=screened, _rejected=rejected, ids=[seen])
    await lab.tick(60)
    assert not lab.runtime.view()["decisions"] and not lab.outbox()
    lab.models.pick = original
    await lab.tick(60)
    assert len(lab.models.calls) == 2 and lab.models.calls[0][1] == lab.models.calls[1][1]
    assert len(lab.outbox()) == 1


@pytest.mark.parametrize("mode", ["blind", "trial"])
async def test_projection_metadata_is_private_to_automatic_screening(lab, mode):
    lab.source()
    if mode == "blind":
        lab.action("blind_start")
    else:
        rule = lab.live()
        lab.action("trial", id=rule["id"], rev=rule["rev"])
    seen = lab.add("一份打包记录")
    other = lab.add("另一份打包记录")
    verdict(lab, ids=[seen], _screened=[seen], _rejected={other: "privacy"})
    await lab.tick(60)
    assert not lab.runtime.view()["decisions"] and not lab.outbox()
    with lab.db.transaction() as c:
        if mode == "blind":
            [row] = c.execute("SELECT first,second FROM relay_trials").fetchall()
        else:
            [row] = c.execute("SELECT pick FROM relay_decisions WHERE status='trial'").fetchall()
    for encoded in row:
        result = json.loads(encoded)
        assert result["ids"] == [seen] and "_screened" not in result and "_rejected" not in result
