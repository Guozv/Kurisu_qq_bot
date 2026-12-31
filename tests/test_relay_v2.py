"""Comprehensive offline regression & benchmark tests for Kurisu Relay V2 (Parts A-G)."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.relay_ai import RelayAIError
from packages.core.relay_cache import TTL, RelayCache
from packages.core.relay_engine import RelayRuntime
from packages.core.relay_preferences import MAX_PREF_CHARS, RelayPreferences
from packages.core.relay_pipeline import sync_delivery_statuses
from packages.core.relay_prompts_v2 import build_intake_request, build_outbound_request, decode_intake_batch, decode_outbound_batch
from packages.core.relay_quota import RelayQuota
from packages.core.relay_v2 import (
    BJ,
    PROMPT_VERSION,
    bj_day_and_hour,
    build_cache_key,
    can_reuse_intake_as_outbound,
    default_v2_config,
    next_bj_midnight,
    standard_version,
    validate_intake_assessment,
    validate_outbound_assessment,
)
from packages.core.reply_blacklist import GroupReplyBlacklist


class FakeV2AI:
    """Deterministic offline stand-in for both Qwen and GPT V2 endpoints."""

    def __init__(self, clock):
        self.clock = clock
        self.vision_ready = True
        self.intake_calls = []
        self.outbound_calls = []
        self.intake_fn = None
        self.outbound_fn = None
        self.fail_intake = None
        self.fail_outbound = None
        self.hook_intake = None
        self.hook_outbound = None

    async def probe(self):
        return dict(available=True, vision=True, detail="mock ok")

    async def review(self, rows, allowed, *, image_ocr):
        return {}, {}

    async def evaluate_intake(
        self, model, rows, allowed, *, standard="", vision=True, image_ocr=True,
        preview_limit=5, preferences="", reasoning_effort="medium", timeout=90,
        prompt_version=PROMPT_VERSION,
    ):
        assert allowed()
        self.intake_calls.append(dict(model=model, ids=[r["id"] for r in rows], preview_limit=preview_limit, preferences=preferences))
        if self.hook_intake:
            self.hook_intake()
        if self.fail_intake:
            raise self.fail_intake
        out = {}
        for r in rows:
            if self.intake_fn:
                out[r["id"]] = self.intake_fn(r, model)
            else:
                out[r["id"]] = dict(
                    stage="intake", model=model, model_version=f"{model}-mock",
                    prompt_version=prompt_version, category="聊天截图",
                    primary_category="聊天记录", description=f"内容 {r['mid']}",
                    humor_score=85, art_score=10, quality_score=80, score=85,
                    context_required=False, context_reason="", tags=["神回复"],
                    reason="反转不错", confidence=0.9, status="completed", views=1, at=self.clock(),
                )
        return out, {}, dict(ms=120.0, input_tokens=400, output_tokens=150, views=len(rows), model_version=f"{model}-mock")

    async def evaluate_outbound(
        self, model, rows, allowed, *, lane="fun", standard="", vision=True, image_ocr=True,
        preview_limit=5, preferences="", reasoning_effort="medium", timeout=90,
        prompt_version=PROMPT_VERSION, intake_hints=None,
    ):
        assert allowed()
        self.outbound_calls.append(dict(
            model=model, ids=[r["id"] for r in rows], lane=lane,
            reasoning_effort=reasoning_effort, timeout=timeout,
            intake_hints=intake_hints, preferences=preferences,
        ))
        if self.hook_outbound:
            self.hook_outbound()
        if self.fail_outbound:
            raise self.fail_outbound
        out = {}
        for r in rows:
            if self.outbound_fn:
                out[r["id"]] = self.outbound_fn(r, model)
            else:
                out[r["id"]] = dict(
                    stage="outbound", model=model, model_version=f"{model}-mock",
                    prompt_version=prompt_version, category="聊天截图",
                    primary_category="聊天记录", score=88, recommend=True,
                    reason="确实好笑", confidence=0.92, status="completed", views=1, at=self.clock(),
                )
        return out, {}, dict(ms=350.0, input_tokens=600, output_tokens=120, views=len(rows), model_version=f"{model}-mock")


class V2Lab:
    def __init__(self, tmp_path):
        self.now = datetime(2026, 12, 30, 12, 0, 0, tzinfo=BJ).timestamp()
        self.settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900, allowed_groups="202,303")
        self.db = Database(self.settings.database_path)
        self.blacklist = GroupReplyBlacklist(self.db, 800)
        self.db.set_state(
            "admin_workspace", "800:groups",
            dict(at=self.now, items=[
                dict(id="101", name="来源群A"),
                dict(id="102", name="来源群B"),
                dict(id="202", name="目标群A"),
                dict(id="303", name="目标群B"),
            ]),
        )
        self.ai = FakeV2AI(lambda: self.now)
        self.mid = 0
        self.restart()

    def restart(self):
        self.rt = RelayRuntime(self, clock=lambda: self.now)
        self.rt.ai = self.ai
        self.rt.capture.napcat = AsyncMock()
        self.rt.capture.napcat.call = AsyncMock(return_value={"messages": []})

    def act(self, action, **params):
        return self.rt.action(action, dict(operation_id=uuid.uuid4().hex, confirmed=True, **params))

    def add_source(self, gid="101", *, models=True, images=True):
        before = self.rt.source(int(gid)) or {}
        self.act("source", gid=gid, enabled=True, models=models, images=images, rev=before.get("rev", 0))

    def enable_v2(self, **overrides):
        settings = {**default_v2_config(), "enabled": True, **overrides}
        self.act("v2_settings", settings=settings)

    def add_rule(self, *, name="精选", sources=None, targets=None, model="qwen", outbound_model="gpt", lane="fun", threshold=75, intake_threshold=50, hourly=6, delay=60, enabled=True, max_auto_age_hours=6, domains=None, repeats=0, start="00:00", end="00:00"):
        cfg = self.db.get_state("relay", self.rt.key)
        cfg["blind"] = dict(model=model)
        self.db.set_state("relay", self.rt.key, cfg)
        self.act("rule", rule=dict(
            name=name, sources=sources or ["101"], targets=targets or ["202"],
            model=model, outbound_model=outbound_model, lane=lane, rev=0,
            threshold=threshold, intake_threshold=intake_threshold,
            hourly=hourly, delay=delay, enabled=enabled, gpt_images=False,
            standard="喜欢好笑的内容", max_auto_age_hours=max_auto_age_hours,
            domains=domains or [], repeats=repeats, start=start, end=end,
        ))
        return self.rt.view()["rules"][-1]

    def add_item(self, text="有趣聊天", *, gid="101", age=120, historical=False, kind="forward", uid="1024", context_required=False):
        self.mid += 1
        mid = str(self.mid)
        img_key = f"img_{mid}"
        item = dict(
            gid=gid, mid=mid, at=self.now - age, uid=uid, name="测试群友",
            reply="", kind=kind,
            nodes=[dict(speaker="u1", text="" if kind == "image" else text, images=[img_key] if kind == "image" else [])],
            historical=historical, incomplete=False,
        )
        if context_required:
            item["context_required"] = True
        imgs = {img_key: (b"\x89PNG\r\n\x1a\n" + mid.encode(), "image/png", f"{self.mid:016x}")} if kind == "image" else {}
        assert self.rt.cache.save(item, imgs, lambda: True, collected=self.now - age) == "saved"
        return self.rt.cache.list(gid, query=mid)[0][0]["id"]

    def advance_new_item(self, text="新素材", **kw):
        """Create an item strictly AFTER rule.since / v2.enabled_at (with delay elapsed)."""
        self.now += 120
        return self.add_item(text, age=65, **kw)

    def outbox(self):
        with closing(self.db.connect()) as c:
            return [
                dict(r)
                for r in c.execute(
                    "SELECT o.*, d.ids FROM outbox o JOIN relay_deliveries d ON o.dedupe_key='relay:'||d.id ORDER BY o.id"
                )
            ]

    def job_statuses(self, item_id):
        with self.rt.cache._db() as conn:
            return [dict(r) for r in conn.execute("SELECT stage,rule_id,status,skip_reason,attempts,next_attempt_at FROM relay_evaluation_jobs WHERE item_id=?", (item_id,))]


@pytest.fixture
def lab(tmp_path):
    return V2Lab(tmp_path)


# ---------- Part A: Strict Validation & Legacy Migration ----------

def test_strict_validation_constraints():
    good = validate_intake_assessment(
        {
            "category": "聊天截图", "description": "群友讨论考试", "humor_score": 86,
            "art_score": 12, "quality_score": 82, "context_required": False,
            "context_reason": "", "tags": ["神回复", "反转"], "reason": "最后一句反转",
            "confidence": 0.91,
        },
        model="qwen",
    )
    assert good["primary_category"] == "聊天记录" and good["status"] == "completed"

    # Invalid score types / ranges / enums / lengths MUST raise ValueError (never convert to 0).
    for patch in (
        {"humor_score": 101}, {"humor_score": -1}, {"humor_score": 80.5}, {"humor_score": True},
        {"confidence": 1.2}, {"confidence": -0.1}, {"category": "未知分类"},
        {"tags": ["a", "b", "c", "d", "e", "f"]}, {"description": "字" * 151},
        {"reason": "理" * 101}, {"context_required": "yes"},
    ):
        base = {
            "category": "聊天截图", "description": "desc", "humor_score": 50,
            "art_score": 10, "quality_score": 70, "context_required": False,
            "context_reason": "", "tags": [], "reason": "ok", "confidence": 0.5,
        }
        with pytest.raises(ValueError):
            validate_intake_assessment({**base, **patch}, model="qwen")

    # Outbound strict validation & missing-item rejection (forbids 4-choose-1).
    out_ok = validate_outbound_assessment(
        {"category": "聊天截图", "score": 89, "recommend": True, "reason": "反转", "confidence": 0.93},
        model="gpt",
    )
    assert out_ok["recommend"] is True
    with pytest.raises(ValueError):
        decode_outbound_batch(
            json.dumps({"items": [{"id": "1", "category": "聊天截图", "score": 90, "recommend": True, "reason": "好", "confidence": 0.9}]}),
            {"1": "k1", "2": "k2"}, {"1": 0, "2": 0}, model="gpt",
        )
    with pytest.raises(ValueError):
        decode_intake_batch(
            json.dumps({"items": [{"id": "1", "category": "聊天截图", "description": "d", "humor_score": 90, "art_score": 0, "quality_score": 80, "context_required": False, "context_reason": "", "tags": [], "reason": "r", "confidence": 0.9}]}),
            {"1": "k1", "2": "k2"}, {"1": 0, "2": 0}, model="qwen",
        )


def test_legacy_db_migration_preserves_data_and_is_idempotent(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900)
    db_path = settings.data_dir / "relay" / "800.sqlite3"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # Seed a legacy V1 schema without any V2 tables.
    with sqlite3.connect(db_path) as conn:
        conn.executescript("""
            CREATE TABLE items(id TEXT PRIMARY KEY, gid TEXT NOT NULL, mid TEXT NOT NULL, at REAL NOT NULL,
              kind TEXT NOT NULL, reply TEXT NOT NULL, excluded INTEGER NOT NULL DEFAULT 0,
              collected REAL NOT NULL, payload TEXT NOT NULL, size INTEGER NOT NULL, UNIQUE(gid,mid));
            CREATE TABLE images(item_id TEXT NOT NULL, id TEXT PRIMARY KEY, mime TEXT NOT NULL, body BLOB NOT NULL);
            CREATE TABLE attachments(item_id TEXT PRIMARY KEY, body TEXT, expires REAL NOT NULL, deps TEXT NOT NULL);
            CREATE TABLE reviews(item_id TEXT PRIMARY KEY, owner TEXT NOT NULL, body TEXT NOT NULL);
            CREATE TABLE removed(key TEXT PRIMARY KEY, expires REAL NOT NULL);
            CREATE TABLE usage(id INTEGER PRIMARY KEY, bytes INTEGER NOT NULL);
            INSERT INTO usage VALUES (1, 100);
        """)
        now = time.time()
        payload = json.dumps({"id": "old1", "gid": "101", "mid": "m1", "at": now, "kind": "forward", "uid": "1024", "name": "n", "nodes": [{"speaker": "u", "text": "旧段子", "images": []}], "historical": False})
        conn.execute("INSERT INTO items VALUES('old1','101','m1',?,'forward','',1,?,?,100)", (now, now, payload))
        conn.execute("INSERT INTO reviews VALUES('old1','900',?)", (json.dumps({"score": 77, "category": "原生记录", "reason": "巧", "at": now, "views": 0, "status": "scored"}),))

    # Open twice — must be completely idempotent and mark old review as legacy=1.
    for _ in range(2):
        cache = RelayCache(settings)
        item = cache.get("old1")
        assert item and item["excluded"] is True
        items, total, reviewed = cache.review_items(["101"])
        assert total == 1 and reviewed == 1
        assert items[0]["intake"]["legacy"] is True
        assert items[0]["intake"]["stage"] == "legacy"
        assert items[0]["intake"]["score"] == 77
        with cache._db() as conn:
            assert conn.execute("SELECT count(*) FROM relay_assessments WHERE id='legacy:old1'").fetchone()[0] == 1


# ---------- Part B/C/D: Dual-Stage Pipeline, Multi-Select, >15min Window ----------

async def test_batch_four_items_all_scored_and_all_enter_candidates(lab):
    lab.add_source()
    lab.enable_v2()
    lab.add_rule(outbound_model="gpt")
    lab.now += 300
    ids = [lab.add_item(f"段子{i}", age=180 + i) for i in range(4)]

    assert await lab.rt.v2.step_intake()
    assert len(lab.ai.intake_calls) == 1
    assert set(lab.ai.intake_calls[0]["ids"]) == set(ids)
    # ALL 4 high-scoring items must advance to outbound (no 4-choose-1!).
    for iid in ids:
        assert lab.rt.cache.latest_assessment(iid, "intake")["score"] == 85
        assert any(j["stage"] == "outbound" and j["status"] == "pending_outbound" for j in lab.job_statuses(iid))

    assert await lab.rt.v2.step_outbound()
    assert len(lab.ai.outbound_calls) == 1
    # Independent review: GPT MUST NOT receive Qwen intake hints by default!
    assert lab.ai.outbound_calls[0]["intake_hints"] is None
    assert lab.ai.outbound_calls[0]["reasoning_effort"] == "medium"
    for iid in ids:
        assert any(j["stage"] == "delivery" and j["status"] == "pending_delivery" for j in lab.job_statuses(iid))


async def test_shared_intake_across_multiple_rules_and_backlogged_item_over_15_min(lab):
    lab.add_source()
    lab.enable_v2()
    lab.add_rule(name="规则A", targets=["202"], outbound_model="local")
    lab.add_rule(name="规则B", targets=["303"], outbound_model="local")
    lab.now += 50 * 60
    iid = lab.add_item("积压段子", age=45 * 60)

    await lab.rt.v2.step_intake()
    assert len(lab.ai.intake_calls) == 1  # ONE call shared by both rules!
    jobs = lab.job_statuses(iid)
    out_jobs = [j for j in jobs if j["stage"] == "outbound"]
    assert len(out_jobs) == 2
    assert await lab.rt.v2.step_outbound()
    assert len(lab.ai.outbound_calls) == 0  # local mode uses intake directly!


async def test_model_failure_and_invalid_output_never_produce_zero_score_and_backoff(lab):
    lab.add_source()
    lab.enable_v2(max_retries=3, retry_backoff=[60, 300, 900])
    lab.add_rule(outbound_model="gpt")
    iid = lab.add_item("正常内容")

    lab.ai.fail_intake = RelayAIError("模型返回的编号、评分或分类格式无效。")
    await lab.rt.v2.step_intake()
    a = lab.rt.cache.latest_assessment(iid, "intake")
    assert a["status"] == "invalid_output" and a["score"] is None
    j = lab.job_statuses(iid)[0]
    assert j["attempts"] == 1 and j["next_attempt_at"] == pytest.approx(lab.now + 60, abs=2)

    # Second failure -> 5 min backoff
    lab.now += 61
    lab.ai.fail_intake = RelayAIError("网络超时")
    await lab.rt.v2.step_intake()
    j = lab.job_statuses(iid)[0]
    assert j["attempts"] == 2 and j["next_attempt_at"] == pytest.approx(lab.now + 300, abs=2)

    # Third failure -> terminal model_unavailable (still never score=0!)
    lab.now += 301
    await lab.rt.v2.step_intake()
    j = lab.job_statuses(iid)[0]
    assert j["status"] == "model_unavailable" and j["attempts"] == 3
    assert lab.rt.cache.latest_assessment(iid, "intake")["score"] is None


async def test_gpt_rejection_reason_saved_and_all_model_combos(lab):
    lab.add_source()
    lab.enable_v2()
    # qwen -> gpt reject
    lab.add_rule(name="GPT规则", targets=["202"], outbound_model="gpt")
    iid = lab.advance_new_item("平淡内容")
    lab.ai.outbound_fn = lambda r, m: dict(
        stage="outbound", model=m, model_version="gpt-mock", prompt_version=PROMPT_VERSION,
        category="聊天截图", primary_category="聊天记录", score=40, recommend=False,
        reason="笑点平淡缺少反转", confidence=0.95, status="completed", views=1, at=lab.now,
    )
    await lab.rt.v2.step_intake()
    await lab.rt.v2.step_outbound()
    j = [x for x in lab.job_statuses(iid) if x["stage"] == "outbound"][0]
    assert j["status"] == "outbound_below"
    assert "笑点平淡" in j["skip_reason"]
    assert not lab.outbox()

    # manual outbound combo
    lab.add_rule(name="人工规则", targets=["303"], outbound_model="manual")
    iid2 = lab.advance_new_item("待人工看")
    await lab.rt.v2.step_intake()
    assert any(x["status"] == "waiting_manual" for x in lab.job_statuses(iid2))


async def test_same_model_reuse_and_cache_hit_and_threshold_change_no_recall(lab):
    lab.add_source()
    lab.enable_v2(intake_model="gpt")
    r = lab.add_rule(name="双GPT", model="gpt", outbound_model="gpt", threshold=75)
    lab.add_item("高质量梗")
    await lab.rt.v2.step_intake()
    assert len(lab.ai.intake_calls) == 1
    assert lab.ai.intake_calls[0]["model"] == "gpt"

    # Changing threshold / hourly / targets / hours MUST NOT re-call models!
    lab.act("rule", rule={**r, "threshold": 80, "hourly": 3, "start": "08:00", "end": "23:00"})
    assert len(lab.ai.intake_calls) == 1 and len(lab.ai.outbound_calls) == 0

    # Cache key invariance check
    base_kw = dict(
        content_fp="abc", model="qwen", stage="intake", prompt_version=PROMPT_VERSION,
        rule_standard_ver=standard_version("fun", ""), preview_limit=5,
        image_ocr=True, context_fp="", preference_version=0, auth_scope="800:900:101",
    )
    assert build_cache_key(**base_kw) == build_cache_key(**base_kw)
    assert build_cache_key(**base_kw) != build_cache_key(**{**base_kw, "auth_scope": "800:900:102"})
    assert build_cache_key(**base_kw) != build_cache_key(**{**base_kw, "auth_scope": "800:901:101"})
    assert can_reuse_intake_as_outbound(
        {"status": "completed", "model": "gpt", "prompt_version": PROMPT_VERSION},
        outbound_model="gpt", prompt_version=PROMPT_VERSION,
        input_cache_key="k1", intake_cache_key="k1",
    )


async def test_context_required_not_eliminated_and_missing_context_skips_honestly(lab):
    lab.add_source()
    lab.enable_v2()
    lab.add_rule(outbound_model="gpt")
    iid = lab.advance_new_item("", kind="image", context_required=True)
    # Low humor score (20) on raw screenshot, but context_required=True!
    lab.ai.intake_fn = lambda r, m: dict(
        stage="intake", model=m, model_version="qwen-mock", prompt_version=PROMPT_VERSION,
        category="文书截图", primary_category="上下文依赖", description="判决书截图",
        humor_score=20, art_score=5, quality_score=85, score=20,
        context_required=True, context_reason="缺少群友讨论前因", tags=["文书"],
        reason="需要关联讨论", confidence=0.88, status="completed", views=1, at=lab.now,
    )
    await lab.rt.v2.step_intake()
    assert any(j["stage"] == "context" and j["status"] == "pending_context" for j in lab.job_statuses(iid))

    # No context available -> missing_context with explicit skip reason (no fabrication!)
    await lab.rt.v2.step_context()
    ctx_job = [j for j in lab.job_statuses(iid) if j["stage"] == "context"][0]
    assert ctx_job["status"] == "missing_context"
    assert "关联讨论" in ctx_job["skip_reason"]
    assert not lab.outbox()


async def test_quota_daily_hourly_concurrent_and_beijing_midnight(lab):
    q = RelayQuota(lab.rt.cache, clock=lambda: lab.now)
    v2 = {**default_v2_config(), "gpt_daily_limit": 5, "gpt_hourly_limit": 3}

    # Concurrent reservations must NEVER exceed hourly limit of 3!
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: q.reserve(model="gpt", stage="outbound", gid="101", v2=v2), range(10)))
    assert sum(r.allowed for r in results) == 3
    blocked = [r for r in results if not r.allowed][0]
    assert blocked.reason == "gpt_hourly_limit" and blocked.recover_at > lab.now

    # Next hour allows 2 more (daily limit = 5)
    lab.now += 3600
    assert q.reserve(model="gpt", stage="outbound", gid="101", v2=v2).allowed
    assert q.reserve(model="gpt", stage="outbound", gid="101", v2=v2).allowed
    d_block = q.reserve(model="gpt", stage="outbound", gid="101", v2=v2)
    assert not d_block.allowed and d_block.reason == "gpt_daily_limit"

    # Cross Beijing midnight -> resets cleanly!
    day_before, _ = bj_day_and_hour(lab.now)
    lab.now = next_bj_midnight(lab.now) + 5
    day_after, _ = bj_day_and_hour(lab.now)
    assert day_before != day_after
    assert q.reserve(model="gpt", stage="outbound", gid="101", v2=v2).allowed

    # Never fabricates provider remaining percentage!
    assert q.summary(v2)["gpt"]["account_remaining_pct"] is None


async def test_historical_backfill_rescore_exclusion_and_revocation_safety(lab):
    lab.add_source()
    lab.enable_v2()
    lab.add_rule(outbound_model="local")
    hist = lab.add_item("补拉历史", historical=True)
    excl = lab.add_item("排除素材")
    lab.act("exclude", ids=[excl], excluded=True)

    await lab.rt.v2.step_intake()
    assert any(j["status"] == "review_only" for j in lab.job_statuses(hist))
    assert any(j["status"] == "excluded" for j in lab.job_statuses(excl))
    assert not lab.outbox()

    # Manual rescore NEVER auto-sends!
    res = lab.act("rescore", ids=[hist], stage="compare", model="gpt")
    assert res["queued"] == 1
    await lab.rt.v2.step_intake()
    await lab.rt.v2.step_outbound()
    assert not lab.outbox()

    # Config change in-flight discards stale result!
    live_id = lab.add_item("在途变更")
    def bump():
        lab.act("pause_scoring", paused=True)
    lab.ai.hook_intake = bump
    await lab.rt.v2.step_intake()
    lab.ai.hook_intake = None
    assert lab.rt.cache.latest_assessment(live_id, "intake") is None


async def test_restart_lease_recovery(lab):
    lab.add_source()
    lab.enable_v2()
    iid = lab.add_item("重启恢复")
    jid = lab.rt.cache.enqueue_job(iid, "101", "intake", status="pending_intake")
    lab.rt.cache.update_job(jid, lease_owner="dead_worker", lease_until=lab.now - 10)
    lab.restart()
    leased = lab.rt.cache.lease_jobs("intake", ("pending_intake",), limit=4)
    assert any(j["id"] == jid for j in leased)


async def test_aesthetic_preferences_bounded_examples_and_privacy_expiry(lab):
    lab.add_source()
    prefs = RelayPreferences(lab.rt.cache, clock=lambda: lab.now)
    for i in range(4):
        iid = lab.add_item(f"正样本{i}")
        prefs.record(item_id=iid, gid="101", signal="top_tier" if i == 0 else "like", category="聊天截图", tags=["反转"], sample_summary=f"超级好笑的反转例子{i}")
    for i in range(4):
        iid = lab.add_item(f"负样本{i}")
        prefs.record(item_id=iid, gid="101", signal="dislike", category="反应表情", tags=["情绪"], sample_summary=f"无聊反应表情{i}")
    ctx = prefs.retrieve_examples(category="聊天截图", tags=["反转"], gid="101")
    assert ctx.count("- 喜欢") <= 2
    assert ctx.count("- 不喜欢") <= 2
    assert len(ctx) <= MAX_PREF_CHARS

    # After 72h expiry, raw summary text is scrubbed while anonymous statistics remain!
    lab.now += TTL + 10
    lab.rt.cache.prune()
    with lab.rt.cache._db() as conn:
        rows = conn.execute("SELECT item_id, sample_summary, category, signal FROM relay_feedback WHERE active=1").fetchall()
        assert len(rows) == 8
        assert all(r["item_id"] is None and r["sample_summary"] == "" for r in rows)


async def test_shared_target_hourly_limit_and_priority_dispatch(lab):
    lab.add_source()
    lab.enable_v2()
    r1 = lab.add_rule(name="规则1", targets=["202"], outbound_model="local", hourly=6)
    r2 = lab.add_rule(name="规则2", targets=["202"], outbound_model="local", hourly=6)
    lab.now += 300
    ids = [lab.add_item(f"优质{i}", age=120 + i) for i in range(8)]
    for idx, iid in enumerate(ids):
        aid = lab.rt.cache.save_assessment(iid, "101", dict(stage="intake", model="qwen", category="聊天截图", score=75 + idx, status="completed"))
        lab.rt.cache.upsert_candidate(iid, "101", r1["id"] if idx < 4 else r2["id"], status="pending_delivery", priority_score=75 + idx, intake_assessment_id=aid)

    sent = 0
    for _ in range(8):
        if await lab.rt.v2.step_delivery():
            sent += 1
    assert sent == 6  # Shared 6/hr target group limit across both rules!
    assert len(lab.outbox()) == 6
    sent_ids = [json.loads(r["ids"])[0] for r in lab.outbox()]
    assert sent_ids[0] == ids[-1]


# ---------- Round-2 Codex Review Regression Tests (P0 / P1 / P2 / Dynamic Budget) ----------

async def test_p0_image_consent_enforced_everywhere(lab):
    """P0-1: Unauthorized images must NEVER reach GPT or Qwen (intake, outbound, manual rescore)."""
    from packages.core.profile_memory import ProfileError

    lab.add_source(models=True, images=False)
    lab.enable_v2()
    lab.add_rule(outbound_model="gpt")
    iid = lab.advance_new_item("", kind="image")

    with pytest.raises(ProfileError):
        lab.act("rescore", ids=[iid], stage="outbound", model="gpt")

    lab.rt.cache.enqueue_job(iid, "101", "outbound", rule_id="manual:outbound:gpt", model="gpt", status="pending_outbound")
    await lab.rt.v2.step_intake()
    await lab.rt.v2.step_outbound()
    assert not lab.ai.intake_calls and not lab.ai.outbound_calls
    assert all(j["status"] == "revoked" for j in lab.job_statuses(iid))


async def test_p0_revoking_image_consent_cancels_pending_jobs(lab):
    lab.add_source(models=True, images=True)
    lab.enable_v2()
    iid = lab.add_item("", kind="image")
    jid = lab.rt.cache.enqueue_job(iid, "101", "intake", model="qwen", status="pending_intake")
    assert jid
    lab.add_source(models=True, images=False)
    assert all(j["status"] == "revoked" for j in lab.job_statuses(iid))


async def test_p0_v2_cutover_and_rule_since_block_old_autodelivery(lab):
    """P0-2: Items collected before V2 enable or rule creation MUST stay review_only."""
    lab.add_source()
    lab.enable_v2()
    assert lab.rt.view()["v2"]["enabled_at"] > 0
    old_id = lab.add_item("规则创建前5分钟的旧素材", age=300)
    lab.add_rule(outbound_model="gpt")

    await lab.rt.v2.step_intake()
    await lab.rt.v2.step_outbound()
    await lab.rt.v2.step_delivery()
    assert not lab.outbox()
    assert any(j["status"] == "review_only" for j in lab.job_statuses(old_id))


async def test_p1_qwen_vision_auto_probe_and_recovery(lab):
    """P1-1: Unverified Qwen vision enters waiting_vision, auto-probes, and recovers."""
    lab.add_source(models=True, images=True)
    lab.enable_v2()
    lab.add_rule(outbound_model="local")
    lab.ai.vision_ready = False
    lab.ai.probe = AsyncMock(return_value=dict(available=False, vision=False, detail="busy"))
    iid = lab.advance_new_item("", kind="image")

    await lab.rt.v2.step_intake()
    assert lab.ai.probe.await_count == 1
    assert any(j["status"] == "waiting_vision" for j in lab.job_statuses(iid))

    async def recovered():
        lab.ai.vision_ready = True
        return dict(available=True, vision=True, detail="ok")

    lab.ai.probe = AsyncMock(side_effect=recovered)
    lab.now += 120
    assert await lab.rt.v2.step_intake()
    assert lab.rt.cache.latest_assessment(iid, "intake")["status"] == "completed"


async def test_p1_gpt_intake_quota_and_target_hourly_recovery(lab):
    """P1-2: Tasks blocked by GPT intake quota or target hourly cap recover after window rolls."""
    lab.add_source()
    lab.enable_v2(intake_model="gpt", gpt_daily_limit=10, gpt_hourly_limit=1, intake_batch_size=1)
    rid = lab.add_rule(model="gpt", outbound_model="local", hourly=1)["id"]
    lab.advance_new_item("第1条")
    id2 = lab.advance_new_item("第2条")

    assert await lab.rt.v2.step_intake()
    assert await lab.rt.v2.step_intake()
    assert any(j["status"] == "waiting_intake_quota" for j in lab.job_statuses(id2))

    lab.now += 3700
    assert await lab.rt.v2.step_intake()
    assert lab.rt.cache.latest_assessment(id2, "intake")["status"] == "completed"

    id3 = lab.advance_new_item("限流1")
    id4 = lab.advance_new_item("限流2")
    lab.rt.cache.save_assessment(id3, "101", dict(stage="intake", model="gpt", prompt_version=PROMPT_VERSION, category="聊天截图", humor_score=90, score=90, status="completed"))
    lab.rt.cache.save_assessment(id4, "101", dict(stage="intake", model="gpt", prompt_version=PROMPT_VERSION, category="聊天截图", humor_score=85, score=85, status="completed"))
    lab.rt.cache.upsert_candidate(id3, "101", rid, status="pending_delivery", priority_score=90)
    lab.rt.cache.upsert_candidate(id4, "101", rid, status="pending_delivery", priority_score=85)

    assert await lab.rt.v2.step_delivery()
    assert len(lab.outbox()) == 1
    assert not await lab.rt.v2.step_delivery()
    with lab.rt.cache._db() as conn:
        assert conn.execute("SELECT status FROM relay_candidates WHERE item_id=?", (id4,)).fetchone()[0] == "waiting_delivery_quota"

    lab.now += 3700
    cfg = lab.db.get_state("relay", lab.rt.key)
    cfg["rules"][rid]["since"] = lab.now - 7200
    cfg["rules"][rid]["max_auto_age_hours"] = 12
    lab.db.set_state("relay", lab.rt.key, cfg)
    assert await lab.rt.v2.step_delivery()
    assert len(lab.outbox()) == 2


async def test_p1_outbox_receipt_sync_truthful_states(lab):
    """P1-3: Enqueueing is `in_outbox`, NOT `sent`, until Outbox records a real receipt."""
    lab.add_source()
    lab.enable_v2()
    r = lab.add_rule(outbound_model="local")
    iid = lab.advance_new_item("真实回执测试")
    aid = lab.rt.cache.save_assessment(iid, "101", dict(stage="intake", model="qwen", category="聊天截图", score=90, status="completed"))
    lab.rt.cache.upsert_candidate(iid, "101", r["id"], status="pending_delivery", priority_score=90, intake_assessment_id=aid)

    assert await lab.rt.v2.step_delivery()
    with lab.rt.cache._db() as conn:
        assert conn.execute("SELECT status FROM relay_candidates WHERE item_id=?", (iid,)).fetchone()[0] == "in_outbox"

    with lab.db.transaction() as c:
        c.execute("UPDATE outbox SET status='sending'")
    sync_delivery_statuses(lab.db, lab.rt.cache, lab.rt.key)
    with lab.rt.cache._db() as conn:
        assert conn.execute("SELECT status FROM relay_candidates WHERE item_id=?", (iid,)).fetchone()[0] == "sending"

    with lab.db.transaction() as c:
        c.execute("UPDATE outbox SET status='sent'")
        c.execute("UPDATE relay_deliveries SET receipt='123456'")
    sync_delivery_statuses(lab.db, lab.rt.cache, lab.rt.key)
    with lab.rt.cache._db() as conn:
        assert conn.execute("SELECT status FROM relay_candidates WHERE item_id=?", (iid,)).fetchone()[0] == "sent"


async def test_p1_manual_rescore_honors_selected_model_and_dedupes(lab):
    """P1-4: Default intake=Qwen, manual rescore=GPT must actually invoke GPT, and reject/dedupe duplicate IDs."""
    from packages.core.profile_memory import ProfileError

    lab.add_source()
    lab.enable_v2(intake_model="qwen")
    iid = lab.add_item("人工指定GPT重评")
    with pytest.raises(ProfileError):
        lab.act("rescore", ids=[iid, iid], stage="intake", model="gpt")

    lab.act("rescore", ids=[iid], stage="intake", model="gpt")
    await lab.rt.v2.step_intake()
    gpt_calls = [c for c in lab.ai.intake_calls if c["model"] == "gpt"]
    assert len(gpt_calls) == 1
    assert gpt_calls[0]["ids"] == [iid]
    assert not lab.outbox()


async def test_p1_legacy_filter_parity_and_rule_rev_check(lab):
    """P1-5: Domain/repeat/hours parity and rule.rev validation in-flight."""
    lab.add_source()
    lab.enable_v2()
    lab.add_rule(outbound_model="gpt", domains=["example.com"], repeats=2)
    miss = lab.advance_new_item("没有目标域名也没有重复")
    await lab.rt.v2.step_intake()
    assert any(j["status"] == "category_mismatch" for j in lab.job_statuses(miss))

    r2 = lab.add_rule(name="版本测试", targets=["303"], outbound_model="gpt")
    live_id = lab.advance_new_item("版本变更素材")
    lab.rt.cache.save_assessment(live_id, "101", dict(
        stage="intake", model="qwen", category="屎", score=90, status="completed",
    ))
    lab.rt.cache.enqueue_job(live_id, "101", "outbound", rule_id=r2["id"], rule_rev=r2["rev"], model="gpt", status="pending_outbound")

    def bump_rev():
        cfg = lab.db.get_state("relay", lab.rt.key)
        cfg["rules"][r2["id"]]["rev"] += 1
        lab.db.set_state("relay", lab.rt.key, cfg)

    lab.ai.hook_outbound = bump_rev
    await lab.rt.v2.step_outbound()
    lab.ai.hook_outbound = None
    assert lab.rt.cache.latest_assessment(live_id, "outbound") is None


async def test_dynamic_output_budget_and_truncation_split(lab):
    """Dynamic max_tokens (512*n intake / 384*n outbound) + truncation auto-split recovery."""
    lab.add_source()
    lab.enable_v2(intake_batch_size=4)
    lab.add_rule(outbound_model="gpt")
    lab.now += 300
    rows = []
    for i in range(4):
        iid = lab.add_item(f"长文素材{i}", age=120 + i)
        rows.append(lab.rt.cache.get(iid))
    for n in (1, 2, 3, 4):
        c_in, *_ = build_intake_request(lab, lab.rt.cache, rows[:n], model="qwen")
        c_out, *_ = build_outbound_request(lab, lab.rt.cache, rows[:n], model="gpt")
        assert c_in.max_tokens == 512 * n
        assert c_out.max_tokens == 384 * n

    lab.ai.fail_intake = RelayAIError("Qwen 返回的内容不完整，本次筛选已停止。")
    await lab.rt.v2.step_intake()
    statuses = [lab.job_statuses(r["id"])[0] for r in rows]
    assert all(s["attempts"] == 0 and s["status"] == "pending_intake" for s in statuses)


async def test_p2_server_side_review_queue_filter_and_pagination(lab):
    """P2-2: Server filters low-score waiting_manual items accurately across pages."""
    lab.add_source()
    for i in range(25):
        iid = lab.add_item(f"待审{i}")
        lab.rt.cache.save_assessment(iid, "101", dict(stage="intake", model="qwen", category="聊天截图", score=20 + i, status="completed"))
        lab.rt.cache.enqueue_job(iid, "101", "outbound", rule_id="r_man", model="manual", status="waiting_manual")
    for i in range(10):
        iid = lab.add_item(f"不相关{i}")
        lab.rt.cache.enqueue_job(iid, "101", "intake", status="intake_below")

    p1, total, _ = lab.rt.cache.review_items(["101"], queue_statuses=["waiting_manual"], sort="intake_desc", offset=0, limit=20)
    p2, total2, _ = lab.rt.cache.review_items(["101"], queue_statuses=["waiting_manual"], sort="intake_desc", offset=20, limit=20)
    assert total == 25 and total2 == 25
    assert len(p1) == 20 and len(p2) == 5
    assert min(x["intake"]["score"] for x in p2) == 20


# ---------- Round-3 Codex Review Regression Tests (Full tick() End-to-End) ----------

async def test_r3_p0_gpt_outbound_quota_never_bypasses_gpt_review(lab):
    """P0-1: GPT outbound quota exhaustion MUST NOT allow delivery without GPT review."""
    lab.add_source()
    lab.enable_v2(gpt_hourly_limit=1, gpt_daily_limit=10, outbound_batch_size=1, intake_batch_size=1)
    lab.add_rule(outbound_model="gpt", threshold=75)
    id1 = lab.advance_new_item("第1条通过")
    id2 = lab.advance_new_item("第2条等待GPT额度")

    # Drive full tick() loop through intake + outbound + delivery for both items.
    for _ in range(10):
        await lab.rt.tick()

    assert lab.rt.cache.latest_assessment(id1, "outbound") is not None
    assert lab.rt.cache.latest_assessment(id2, "outbound") is None
    assert len(lab.outbox()) == 1
    assert any(j["status"] == "waiting_outbound_quota" for j in lab.job_statuses(id2))

    # Advance past 1 hour -> full tick() MUST run GPT outbound review for id2 BEFORE delivery!
    lab.now += 3700
    cfg = lab.db.get_state("relay", lab.rt.key)
    for r in cfg["rules"].values():
        r["since"] = lab.now - 7200
        r["max_auto_age_hours"] = 12
    lab.db.set_state("relay", lab.rt.key, cfg)
    for _ in range(8):
        await lab.rt.tick()

    assert len(lab.ai.outbound_calls) == 2
    assert lab.rt.cache.latest_assessment(id2, "outbound") is not None
    assert len(lab.outbox()) == 2


async def test_r3_p0_cancel_syncs_candidate_and_blocks_send_across_restart(lab):
    """P0-2: Cancelling a waiting/pending job cancels candidate & prevents send even after restart."""
    lab.add_source()
    lab.enable_v2(gpt_hourly_limit=1, gpt_daily_limit=10, outbound_batch_size=1, intake_batch_size=1)
    lab.add_rule(outbound_model="gpt", threshold=75)
    lab.advance_new_item("第1条消耗额度")
    id2 = lab.advance_new_item("第2条将被取消")

    for _ in range(10):
        await lab.rt.tick()
    assert len(lab.outbox()) == 1

    with lab.rt.cache._db() as conn:
        job_id = conn.execute(
            "SELECT id FROM relay_evaluation_jobs WHERE item_id=? AND stage='outbound'", (id2,)
        ).fetchone()[0]
    lab.act("queue_action", id=job_id, op="cancel")

    # Restart + advance clock + run full tick() -> cancelled item MUST NEVER enter Outbox!
    lab.restart()
    lab.now += 3700
    cfg = lab.db.get_state("relay", lab.rt.key)
    for r in cfg["rules"].values():
        r["since"] = lab.now - 7200
        r["max_auto_age_hours"] = 12
    lab.db.set_state("relay", lab.rt.key, cfg)
    for _ in range(8):
        await lab.rt.tick()

    assert len(lab.outbox()) == 1
    assert all(j["status"] == "cancelled" for j in lab.job_statuses(id2) if j["stage"] in ("outbound", "delivery"))


async def test_r3_p1_reenable_v2_refreshes_cutover_boundary(lab):
    """P1-1: Disabling V2, collecting items, then re-enabling V2 MUST NOT auto-send those items."""
    lab.add_source()
    lab.enable_v2()
    lab.add_rule(outbound_model="local")
    first_enabled = lab.rt.view()["v2"]["enabled_at"]

    # Disable V2
    lab.act("v2_settings", settings={**lab.rt.view()["v2"], "enabled": False})
    lab.now += 120
    offline_id = lab.add_item("关闭期间采集的素材", age=10)
    lab.now += 120

    # Re-enable V2 -> enabled_at MUST advance and block offline_id from auto-send!
    lab.act("v2_settings", settings={**lab.rt.view()["v2"], "enabled": True})
    second_enabled = lab.rt.view()["v2"]["enabled_at"]
    assert second_enabled > first_enabled

    lab.now += 120
    for _ in range(10):
        await lab.rt.tick()
    assert not lab.outbox()
    assert any(j["status"] == "review_only" for j in lab.job_statuses(offline_id))


async def test_r3_p1_retry_restores_stage_specific_status(lab):
    """P1-2: Retrying a job restores pending_<stage>, never always pending_intake."""
    lab.add_source()
    lab.enable_v2()
    r = lab.add_rule(outbound_model="gpt")
    iid = lab.advance_new_item("各阶段重试测试")

    for stage, expected in (
        ("intake", "pending_intake"),
        ("context", "pending_context"),
        ("outbound", "pending_outbound"),
        ("delivery", "pending_delivery"),
    ):
        jid = lab.rt.cache.enqueue_job(iid, "101", stage, rule_id=r["id"] if stage != "intake" else "", status="model_unavailable")
        lab.rt.cache.update_job(jid, status="model_unavailable", attempts=3)
        lab.act("queue_action", id=jid, op="retry")
        with lab.rt.cache._db() as conn:
            st = conn.execute("SELECT status FROM relay_evaluation_jobs WHERE id=?", (jid,)).fetchone()[0]
        assert st == expected, f"stage={stage} expected {expected}, got {st}"


async def test_r3_p1_truncation_splits_persistently_even_after_20s_delay(lab):
    """P1-3: Truncated 4-item batch MUST shrink 4 -> 2 -> 1 even with 20s between ticks."""
    lab.add_source()
    lab.enable_v2(intake_batch_size=4, max_retries=3)
    lab.add_rule(outbound_model="local")
    lab.now += 300
    for i in range(4):
        lab.add_item(f"超长素材{i}", age=120 + i)

    lab.ai.fail_intake = RelayAIError("Qwen 返回的内容不完整，本次筛选已停止。")
    batch_sizes = []
    for _ in range(3):
        await lab.rt.v2.step_intake()
        if lab.ai.intake_calls:
            batch_sizes.append(len(lab.ai.intake_calls[-1]["ids"]))
        lab.now += 20  # Scheduler busy for 20s — MUST NOT re-merge halves!

    assert batch_sizes == [4, 2, 1], f"expected [4, 2, 1], got {batch_sizes}"


async def test_r3_p1_manual_approve_enters_delivery_and_reject_blocks(lab):
    """P1-4: Approving a waiting_manual candidate moves it to pending_delivery and Outbox."""
    lab.add_source()
    lab.enable_v2()
    r = lab.add_rule(outbound_model="manual")
    ok_id = lab.advance_new_item("人工批准素材")
    no_id = lab.advance_new_item("人工拒绝素材")

    for _ in range(8):
        await lab.rt.tick()
    assert not lab.outbox()

    with lab.rt.cache._db() as conn:
        cv_ok = conn.execute(
            "SELECT candidate_version FROM relay_candidates WHERE item_id=? AND rule_id=?", (ok_id, r["id"])
        ).fetchone()[0]
    lab.act("manual_decision", item_id=ok_id, rule_id=r["id"], rule_rev=r["rev"], candidate_version=cv_ok, targets=r["targets"], decision="approve_send")
    lab.act("manual_decision", item_id=no_id, rule_id=r["id"], decision="reject")

    for _ in range(8):
        await lab.rt.tick()
    assert len(lab.outbox()) == 1
    assert json.loads(lab.outbox()[0]["ids"]) == [ok_id]


async def test_r3_p1_multi_target_independent_delivery_states(lab):
    """P1-5: 3 targets independently record in_outbox / waiting_delivery_quota / duplicate."""
    groups = lab.db.get_state("admin_workspace", "800:groups")
    groups["items"].append(dict(id="404", name="目标群C"))
    lab.db.set_state("admin_workspace", "800:groups", groups)
    lab.db.set_state("access", "groups", [202, 303, 404])

    lab.add_source()
    lab.enable_v2()
    r = lab.add_rule(targets=["202", "303", "404"], outbound_model="local", hourly=1)

    # Pre-seed target 303 as hourly-limited (1 item in Outbox already)
    seed_b = lab.advance_new_item("占位B")
    with lab.db.transaction() as c:
        from packages.core.relay_delivery import enqueue
        cfg = lab.db.get_state("relay", lab.rt.key)
        enqueue(c, lab.settings, lab.db, cfg, [lab.rt.cache.get(seed_b)], ["303"], lab.now, rule=r)

    # Pre-seed target 404 as duplicate sent 2 hours ago (past 1h quota, still within 7-day duplicate window!)
    dup_id = lab.advance_new_item("重复内容X")
    with lab.db.transaction() as c:
        from packages.core.relay_delivery import enqueue
        cfg = lab.db.get_state("relay", lab.rt.key)
        queued_404 = enqueue(c, lab.settings, lab.db, cfg, [lab.rt.cache.get(dup_id)], ["404"], lab.now - 7200, rule=r)
        assert queued_404
        c.execute("UPDATE relay_deliveries SET at=?, attempted=? WHERE id=?", (lab.now - 7200, lab.now - 7200, queued_404[0]))

    # Wait: target item needs same text as dup_id for duplicate detection on 404.
    lab.now += 120
    # Bypass unique mid by putting identical text in a new message ID.
    cand_id = lab.add_item("重复内容X", age=65)
    for _ in range(10):
        await lab.rt.tick()

    with lab.rt.cache._db() as conn:
        raw_ts = conn.execute(
            "SELECT target_statuses FROM relay_candidates WHERE item_id=? AND rule_id=?", (cand_id, r["id"])
        ).fetchone()[0]
    ts = json.loads(raw_ts)
    assert ts["202"] == "in_outbox", ts
    assert ts["303"] == "waiting_delivery_quota", ts
    assert ts["404"] == "duplicate", ts


# ---------- Round-4 Codex Review Regression Tests ----------

async def test_r4_p0_cancel_during_context_fetch_blocks_outbound_and_outbox(lab):
    """P0-1: Cancelling while related() is in flight MUST prevent context write, GPT call & Outbox."""
    lab.add_source(models=True, images=True)
    lab.enable_v2()
    lab.add_rule(outbound_model="gpt")
    iid = lab.advance_new_item("", kind="image", context_required=True)

    lab.ai.intake_fn = lambda r, m: dict(
        stage="intake", model=m, model_version="qwen-mock", prompt_version=PROMPT_VERSION,
        category="文书截图", primary_category="上下文依赖", description="需要上下文",
        humor_score=30, art_score=5, quality_score=85, score=30,
        context_required=True, context_reason="缺前因", tags=["文书"],
        reason="需要关联讨论", confidence=0.9, status="completed", views=1, at=lab.now,
    )
    # Run intake so item enters pending_context.
    await lab.rt.v2.step_intake()
    with lab.rt.cache._db() as conn:
        ctx_job_id = conn.execute(
            "SELECT id FROM relay_evaluation_jobs WHERE item_id=? AND stage='context'", (iid,)
        ).fetchone()[0]

    # Simulate related() returning valid context while owner clicks cancel mid-flight!
    import packages.core.relay_pipeline as rp

    async def fake_related(capture, item, guard, *, rule=None):
        lab.act("queue_action", id=ctx_job_id, op="cancel")
        return {"author": "群友 A", "before": [{"mid": "900", "speaker": "群友 B", "text": "前文"}], "after": []}

    orig_related = rp.related
    rp.related = fake_related
    try:
        for _ in range(8):
            await lab.rt.tick()
    finally:
        rp.related = orig_related

    assert not lab.ai.outbound_calls, "cancelled context item MUST NOT invoke GPT outbound!"
    assert not lab.outbox(), "cancelled context item MUST NOT enter Outbox!"
    assert not lab.rt.cache.get(iid).get("context"), "cancelled context MUST NOT be attached!"

    # Must survive restart!
    lab.restart()
    for _ in range(4):
        await lab.rt.tick()
    assert not lab.outbox()


async def test_r4_p1_multi_rule_manual_approval_requires_explicit_rule(lab):
    """P1-1: Multi-rule approval MUST require explicit rule_id/rule_rev/targets; never guess."""
    from packages.core.profile_memory import ProfileError

    lab.add_source()
    lab.enable_v2()
    r_a = lab.add_rule(name="规则A", targets=["202"], outbound_model="manual")
    r_b = lab.add_rule(name="规则B", targets=["303"], outbound_model="manual")
    iid = lab.advance_new_item("双规则人工素材")
    for _ in range(8):
        await lab.rt.tick()

    # Missing rule_id MUST be rejected instead of guessing the latest rule!
    with pytest.raises(ProfileError):
        lab.act("manual_decision", item_id=iid, decision="approve_send")

    # Explicitly approving rule A queues ONLY target 202, NEVER rule B (target 303)!
    with lab.rt.cache._db() as conn:
        cv_a = conn.execute(
            "SELECT candidate_version FROM relay_candidates WHERE item_id=? AND rule_id=?", (iid, r_a["id"])
        ).fetchone()[0]
    lab.act(
        "manual_decision",
        item_id=iid, rule_id=r_a["id"], rule_rev=r_a["rev"], candidate_version=cv_a, targets=r_a["targets"],
        decision="approve_send",
    )
    for _ in range(6):
        await lab.rt.tick()
    out = lab.outbox()
    assert len(out) == 1 and out[0]["target_id"] == 202
    with lab.rt.cache._db() as conn:
        st_b = conn.execute(
            "SELECT status FROM relay_candidates WHERE item_id=? AND rule_id=?", (iid, r_b["id"])
        ).fetchone()[0]
    assert st_b == "waiting_manual"


async def test_r4_p1_delivery_retry_creates_new_outbox_after_failed(lab):
    """P1-2: Explicit Outbox failure retry MUST actually create a new Outbox entry on tick()."""
    lab.add_source()
    lab.enable_v2()
    r = lab.add_rule(outbound_model="local", targets=["202"])
    iid = lab.advance_new_item("投递失败重试素材")
    for _ in range(8):
        await lab.rt.tick()
    assert len(lab.outbox()) == 1

    # Simulate definitive QQ rejection (failed, NOT uncertain/sent).
    with lab.db.transaction() as c:
        c.execute("UPDATE outbox SET status='failed', last_error='onebot_rejected'")
    lab.now += 10
    await lab.rt.tick()
    with lab.rt.cache._db() as conn:
        st, jid = conn.execute(
            "SELECT status, id FROM relay_evaluation_jobs WHERE item_id=? AND stage='delivery' AND rule_id=?",
            (iid, r["id"]),
        ).fetchone()
    assert st == "delivery_failed"

    # Owner retries -> new tick() MUST enqueue a SECOND fresh Outbox record!
    lab.now += 5
    lab.act("queue_action", id=jid, op="retry", target="202")
    for _ in range(4):
        await lab.rt.tick()
    assert len(lab.outbox()) == 2
    assert lab.outbox()[-1]["status"] == "pending"


async def test_r4_p1_revoke_image_consent_cancels_all_new_quota_wait_states(lab):
    """P1-3: Revoking image consent MUST revoke waiting_intake/outbound/delivery_quota jobs."""
    lab.add_source(models=True, images=True)
    lab.enable_v2()
    r = lab.add_rule(outbound_model="gpt")
    ids = [lab.advance_new_item("", kind="image") for _ in range(3)]
    statuses = ("waiting_intake_quota", "waiting_outbound_quota", "waiting_delivery_quota")
    stages = ("intake", "outbound", "delivery")
    for iid, stg, st in zip(ids, stages, statuses, strict=True):
        lab.rt.cache.enqueue_job(iid, "101", stg, rule_id=r["id"] if stg != "intake" else "", status=st)
        if stg != "intake":
            lab.rt.cache.upsert_candidate(iid, "101", r["id"], status=st)

    # Refresh synthetic group directory timestamp after advancing clock (+360s > 300s freshness guard).
    gdir = lab.db.get_state("admin_workspace", "800:groups")
    gdir["at"] = lab.now
    lab.db.set_state("admin_workspace", "800:groups", gdir)

    lab.add_source(models=True, images=False)
    for iid, stg in zip(ids, stages, strict=True):
        assert any(j["stage"] == stg and j["status"] == "revoked" for j in lab.job_statuses(iid)), (iid, stg)
    with lab.rt.cache._db() as conn:
        for iid in ids[1:]:
            assert conn.execute("SELECT status FROM relay_candidates WHERE item_id=?", (iid,)).fetchone()[0] == "revoked"


async def test_r4_p1_multi_target_partial_sent_and_retry_failed_only(lab):
    """P1-4: 1 sent + 1 failed + 1 duplicate => partial_sent; retry ONLY the failed target."""
    groups = lab.db.get_state("admin_workspace", "800:groups")
    groups["items"].append(dict(id="404", name="目标群C"))
    lab.db.set_state("admin_workspace", "800:groups", groups)
    lab.db.set_state("access", "groups", [202, 303, 404])

    lab.add_source()
    lab.enable_v2()
    r = lab.add_rule(targets=["202", "303", "404"], outbound_model="local", hourly=6)
    dup_id = lab.advance_new_item("部分失败测试X")
    with lab.db.transaction() as c:
        from packages.core.relay_delivery import enqueue
        cfg = lab.db.get_state("relay", lab.rt.key)
        q404 = enqueue(c, lab.settings, lab.db, cfg, [lab.rt.cache.get(dup_id)], ["404"], lab.now - 7200, rule=r)
        c.execute("UPDATE relay_deliveries SET at=?, attempted=? WHERE id=?", (lab.now - 7200, lab.now - 7200, q404[0]))

    lab.now += 120
    cand_id = lab.add_item("部分失败测试X", age=65)
    for _ in range(8):
        await lab.rt.tick()

    # Mark 202 as sent (with receipt) and 303 as failed.
    with lab.db.transaction() as c:
        c.execute("UPDATE outbox SET status='sent' WHERE target_id=202")
        c.execute("UPDATE relay_deliveries SET receipt='999' WHERE target='202'")
        c.execute("UPDATE outbox SET status='failed', last_error='onebot_rejected' WHERE target_id=303")
    lab.now += 10
    await lab.rt.tick()

    with lab.rt.cache._db() as conn:
        st, ts_raw = conn.execute(
            "SELECT status, target_statuses FROM relay_candidates WHERE item_id=? AND rule_id=?", (cand_id, r["id"])
        ).fetchone()
        dj = conn.execute(
            "SELECT id FROM relay_evaluation_jobs WHERE item_id=? AND stage='delivery' AND rule_id=?", (cand_id, r["id"])
        ).fetchone()[0]
    ts = json.loads(ts_raw)
    assert st == "partial_sent", (st, ts)
    assert ts == {"202": "sent", "303": "delivery_failed", "404": "duplicate"}

    # Retry ONLY target 303 -> must enqueue target 303 and NOT re-send 202 or 404!
    before_202 = sum(1 for o in lab.outbox() if o["target_id"] == 202)
    before_303 = sum(1 for o in lab.outbox() if o["target_id"] == 303)
    lab.now += 5
    lab.act("queue_action", id=dj, op="retry", target="303")
    for _ in range(4):
        await lab.rt.tick()
    assert sum(1 for o in lab.outbox() if o["target_id"] == 202) == before_202
    assert sum(1 for o in lab.outbox() if o["target_id"] == 303) == before_303 + 1


# ---------- Round-5 Codex Review Regression Tests ----------

async def test_r5_p0_two_failed_targets_retry_only_selected_target(lab):
    """P0-1: Both 202 and 303 failed -> retry ONLY 303 leaves 202 untouched."""
    lab.add_source()
    lab.enable_v2()
    r = lab.add_rule(targets=["202", "303"], outbound_model="local", hourly=6)
    iid = lab.advance_new_item("双目标失败素材")
    for _ in range(8):
        await lab.rt.tick()
    assert sorted(o["target_id"] for o in lab.outbox()) == [202, 303]

    with lab.db.transaction() as c:
        c.execute("UPDATE outbox SET status='failed', last_error='onebot_rejected'")
    lab.now += 10
    await lab.rt.tick()
    with lab.rt.cache._db() as conn:
        dj = conn.execute(
            "SELECT id FROM relay_evaluation_jobs WHERE item_id=? AND stage='delivery' AND rule_id=?",
            (iid, r["id"]),
        ).fetchone()[0]
    lab.now += 5
    lab.act("queue_action", id=dj, op="retry", target="303")
    for _ in range(6):
        await lab.rt.tick()

    assert sum(1 for o in lab.outbox() if o["target_id"] == 202) == 1
    assert sum(1 for o in lab.outbox() if o["target_id"] == 303) == 2
    with lab.rt.cache._db() as conn:
        ts = json.loads(
            conn.execute("SELECT target_statuses FROM relay_candidates WHERE item_id=? AND rule_id=?", (iid, r["id"])).fetchone()[0]
        )
    assert ts["202"] == "delivery_failed"
    assert ts["303"] == "in_outbox"


async def test_r5_p1_reject_rule_b_does_not_cancel_approved_rule_a(lab):
    """P1-1: Approve rule A, reject rule B -> A's Outbox stays pending, item NOT globally excluded."""
    lab.add_source()
    lab.enable_v2()
    r_a = lab.add_rule(name="规则A", targets=["202"], outbound_model="manual")
    r_b = lab.add_rule(name="规则B", targets=["303"], outbound_model="manual")
    iid = lab.advance_new_item("跨规则批准拒绝")
    for _ in range(8):
        await lab.rt.tick()

    with lab.rt.cache._db() as conn:
        cv_a = conn.execute("SELECT candidate_version FROM relay_candidates WHERE item_id=? AND rule_id=?", (iid, r_a["id"])).fetchone()[0]
    lab.act("manual_decision", item_id=iid, rule_id=r_a["id"], rule_rev=r_a["rev"], candidate_version=cv_a, targets=r_a["targets"], decision="approve_send")
    for _ in range(6):
        await lab.rt.tick()
    assert len(lab.outbox()) == 1 and lab.outbox()[0]["status"] == "pending" and lab.outbox()[0]["target_id"] == 202

    lab.act("manual_decision", item_id=iid, rule_id=r_b["id"], decision="reject")
    assert lab.outbox()[0]["status"] == "pending"
    assert lab.rt.cache.get(iid)["excluded"] is False


async def test_r5_p1_approve_send_requires_all_four_snapshot_fields_and_atomic_once(lab):
    """P1-2: approve_send rejects missing rule_rev/candidate_version/targets and prevents double-approve."""
    from packages.core.profile_memory import ProfileError

    lab.add_source()
    lab.enable_v2()
    r = lab.add_rule(name="人工规则", targets=["202"], outbound_model="manual")
    iid = lab.advance_new_item("快照必填测试")
    for _ in range(8):
        await lab.rt.tick()

    with lab.rt.cache._db() as conn:
        cv = conn.execute("SELECT candidate_version FROM relay_candidates WHERE item_id=? AND rule_id=?", (iid, r["id"])).fetchone()[0]

    full = dict(item_id=iid, rule_id=r["id"], rule_rev=r["rev"], candidate_version=cv, targets=r["targets"], decision="approve_send")
    for missing in ("rule_id", "rule_rev", "candidate_version", "targets"):
        bad = {k: v for k, v in full.items() if k != missing}
        with pytest.raises(ProfileError):
            lab.act("manual_decision", **bad)

    # Valid complete snapshot succeeds ONCE, second replay with stale candidate_version MUST fail!
    lab.act("manual_decision", **full)
    with pytest.raises(ProfileError):
        lab.act("manual_decision", **full)


async def test_r5_p1_review_queue_returns_delivery_job_id_beyond_40_jobs(lab):
    """P1-3: review_queue includes delivery_job_id directly even when >60 newer jobs exist."""
    lab.add_source()
    lab.enable_v2()
    lab.add_rule(targets=["202"], outbound_model="local", hourly=6)
    old_id = lab.advance_new_item("旧失败素材")
    for _ in range(8):
        await lab.rt.tick()
    with lab.db.transaction() as c:
        c.execute("UPDATE outbox SET status='failed', last_error='onebot_rejected'")
    lab.now += 10
    await lab.rt.tick()

    # Add 60 newer jobs so old_id is pushed out of view().queue.items (limit 40).
    for i in range(60):
        nid = lab.add_item(f"新任务{i}", age=1)
        lab.rt.cache.enqueue_job(nid, "101", "intake", status="pending_intake")
    assert all(j["item_id"] != old_id for j in lab.rt.view()["queue"]["items"])

    rq = lab.rt.review_queue(offset=0, limit=20)
    match = [row for row in rq["items"] if row["item_id"] == old_id]
    assert len(match) == 1
    assert match[0].get("delivery_job_id")


# ---------- Round-6 Codex Review Regression Tests ----------

async def test_r6_p0_reject_during_quota_wait_never_resends_after_restart(lab):
    """P0: 202 pending + 303 waiting_delivery_quota -> reject -> tick + restart + 3700s => zero new Outbox."""
    lab.add_source()
    lab.enable_v2()
    r = lab.add_rule(targets=["202", "303"], outbound_model="local", hourly=1)
    # Seed target 303 as hourly-limited.
    seed = lab.advance_new_item("占位303")
    with lab.db.transaction() as c:
        from packages.core.relay_delivery import enqueue
        cfg = lab.db.get_state("relay", lab.rt.key)
        enqueue(c, lab.settings, lab.db, cfg, [lab.rt.cache.get(seed)], ["303"], lab.now, rule=r)

    iid = lab.advance_new_item("限流拒绝素材")
    for _ in range(8):
        await lab.rt.tick()
    out_before = [o for o in lab.outbox() if json.loads(o["ids"]) == [iid]]
    assert len(out_before) == 1 and out_before[0]["target_id"] == 202 and out_before[0]["status"] == "pending"

    lab.act("manual_decision", item_id=iid, rule_id=r["id"], decision="reject")
    # Run tick() to trigger sync_delivery_statuses()!
    await lab.rt.tick()
    with lab.rt.cache._db() as conn:
        st, ts_raw = conn.execute(
            "SELECT status, target_statuses FROM relay_candidates WHERE item_id=? AND rule_id=?", (iid, r["id"])
        ).fetchone()
    assert st == "excluded", (st, ts_raw)

    # Restart + advance past hourly limit -> MUST NOT re-send to 303!
    lab.restart()
    lab.now += 3700
    cfg = lab.db.get_state("relay", lab.rt.key)
    cfg["rules"][r["id"]]["since"] = lab.now - 7200
    cfg["rules"][r["id"]]["max_auto_age_hours"] = 12
    lab.db.set_state("relay", lab.rt.key, cfg)
    for _ in range(8):
        await lab.rt.tick()
    out_after = [o for o in lab.outbox() if json.loads(o["ids"]) == [iid]]
    assert len(out_after) == 1 and out_after[0]["status"] == "cancelled"


async def test_r6_p0_reject_preserves_sent_receipt_and_blocks_quota_target(lab):
    """P0: 202 already sent + 303 waiting_delivery_quota -> reject keeps 202 receipt, blocks 303."""
    lab.add_source()
    lab.enable_v2()
    r = lab.add_rule(targets=["202", "303"], outbound_model="local", hourly=1)
    seed = lab.advance_new_item("占位B")
    with lab.db.transaction() as c:
        from packages.core.relay_delivery import enqueue
        cfg = lab.db.get_state("relay", lab.rt.key)
        enqueue(c, lab.settings, lab.db, cfg, [lab.rt.cache.get(seed)], ["303"], lab.now, rule=r)

    iid = lab.advance_new_item("部分已发拒绝素材")
    for _ in range(8):
        await lab.rt.tick()
    with lab.db.transaction() as c:
        c.execute("UPDATE outbox SET status='sent' WHERE target_id=202")
        c.execute("UPDATE relay_deliveries SET receipt='777' WHERE target='202'")
    lab.now += 5
    await lab.rt.tick()

    lab.act("manual_decision", item_id=iid, rule_id=r["id"], decision="reject")
    lab.now += 3700
    cfg = lab.db.get_state("relay", lab.rt.key)
    cfg["rules"][r["id"]]["since"] = lab.now - 7200
    cfg["rules"][r["id"]]["max_auto_age_hours"] = 12
    lab.db.set_state("relay", lab.rt.key, cfg)
    for _ in range(8):
        await lab.rt.tick()

    out_item = [o for o in lab.outbox() if json.loads(o["ids"]) == [iid]]
    assert len(out_item) == 1 and out_item[0]["target_id"] == 202 and out_item[0]["status"] == "sent"
    with lab.rt.cache._db() as conn:
        st, ts_raw = conn.execute(
            "SELECT status, target_statuses FROM relay_candidates WHERE item_id=? AND rule_id=?", (iid, r["id"])
        ).fetchone()
    ts = json.loads(ts_raw)
    assert st == "excluded"
    assert ts["202"] == "sent"
    assert ts["303"] == "excluded"


async def test_r6_p0_reject_after_failed_blocks_sync_and_retry(lab):
    """P0: After delivery_failed, reject prevents sync from restoring delivery_failed or retrying."""
    from packages.core.profile_memory import ProfileError

    lab.add_source()
    lab.enable_v2()
    r = lab.add_rule(targets=["202"], outbound_model="local", hourly=6)
    iid = lab.advance_new_item("失败后拒绝素材")
    for _ in range(8):
        await lab.rt.tick()
    with lab.db.transaction() as c:
        c.execute("UPDATE outbox SET status='failed', last_error='onebot_rejected'")
    lab.now += 5
    await lab.rt.tick()

    lab.act("manual_decision", item_id=iid, rule_id=r["id"], decision="reject")
    await lab.rt.tick()
    with lab.rt.cache._db() as conn:
        st = conn.execute("SELECT status FROM relay_candidates WHERE item_id=? AND rule_id=?", (iid, r["id"])).fetchone()[0]
        dj = conn.execute("SELECT id FROM relay_evaluation_jobs WHERE item_id=? AND stage='delivery' AND rule_id=?", (iid, r["id"])).fetchone()[0]
    assert st == "excluded"
    with pytest.raises(ProfileError):
        lab.act("queue_action", id=dj, op="retry", target="202")


async def test_r6_p1_reject_without_rule_id_or_missing_rule_fails_safely(lab):
    """P1: reject without rule_id or unknown rule MUST fail without touching Outbox or excluded."""
    from packages.core.profile_memory import ProfileError

    lab.add_source()
    lab.enable_v2()
    r_a = lab.add_rule(name="规则A", targets=["202"], outbound_model="manual")
    iid = lab.advance_new_item("误伤防护素材")
    for _ in range(8):
        await lab.rt.tick()
    with lab.rt.cache._db() as conn:
        cv = conn.execute("SELECT candidate_version FROM relay_candidates WHERE item_id=? AND rule_id=?", (iid, r_a["id"])).fetchone()[0]
    lab.act("manual_decision", item_id=iid, rule_id=r_a["id"], rule_rev=r_a["rev"], candidate_version=cv, targets=r_a["targets"], decision="approve_send")
    for _ in range(6):
        await lab.rt.tick()
    assert len(lab.outbox()) == 1 and lab.outbox()[0]["status"] == "pending"

    with pytest.raises(ProfileError):
        lab.act("manual_decision", item_id=iid, decision="reject")
    with pytest.raises(ProfileError):
        lab.act("manual_decision", item_id=iid, rule_id="nonexistent_rule", decision="reject")

    assert lab.outbox()[0]["status"] == "pending"
    assert lab.rt.cache.get(iid)["excluded"] is False


async def test_r6_p1_explicit_exclude_global_works(lab):
    """P1: Explicit exclude_global cancels pending Outbox and marks item excluded=True."""
    lab.add_source()
    lab.enable_v2()
    r_a = lab.add_rule(name="规则A", targets=["202"], outbound_model="manual")
    iid = lab.advance_new_item("显式全局排除")
    for _ in range(8):
        await lab.rt.tick()
    with lab.rt.cache._db() as conn:
        cv = conn.execute("SELECT candidate_version FROM relay_candidates WHERE item_id=? AND rule_id=?", (iid, r_a["id"])).fetchone()[0]
    lab.act("manual_decision", item_id=iid, rule_id=r_a["id"], rule_rev=r_a["rev"], candidate_version=cv, targets=r_a["targets"], decision="approve_send")
    for _ in range(6):
        await lab.rt.tick()
    assert lab.outbox()[0]["status"] == "pending"

    lab.act("manual_decision", item_id=iid, decision="exclude_global")
    assert lab.outbox()[0]["status"] == "cancelled"
    assert lab.rt.cache.get(iid)["excluded"] is True


# ---------- Round-7 Codex Review Deterministic Concurrency Race Tests ----------

async def test_r7_p0_reject_committed_before_enqueue_blocks_new_outbox(lab, monkeypatch):
    """P0 race: Admin rejects on a separate RelayStore/connection right after credential check & before enqueue."""
    import threading
    import packages.core.relay_pipeline as rp
    from packages.core.relay import RelayStore

    lab.add_source()
    lab.enable_v2()
    r = lab.add_rule(targets=["202", "303"], outbound_model="local", hourly=1)
    # Seed 303 as hourly-limited so 202 enters Outbox and 303 waits.
    seed = lab.advance_new_item("占位303")
    with lab.db.transaction() as c:
        cfg = lab.db.get_state("relay", lab.rt.key)
        from packages.core.relay_delivery import enqueue
        enqueue(c, lab.settings, lab.db, cfg, [lab.rt.cache.get(seed)], ["303"], lab.now, rule=r)

    iid = lab.advance_new_item("竞态素材")
    for _ in range(8):
        await lab.rt.tick()

    # Roll past hourly limit so 303 becomes eligible again!
    lab.now += 3700
    cfg = lab.db.get_state("relay", lab.rt.key)
    cfg["rules"][r["id"]]["since"] = lab.now - 7200
    cfg["rules"][r["id"]]["max_auto_age_hours"] = 12
    lab.db.set_state("relay", lab.rt.key, cfg)

    # Independent admin RelayStore on its own DB connection!
    admin_db = Database(lab.settings.database_path)
    admin_store = RelayStore(lab.settings, admin_db, clock=lambda: lab.now)

    reached_gate = threading.Event()
    admin_done = threading.Event()
    orig_verify = rp.RelayPipelineV2._verify_delivery_credential

    def gated_verify(self, cand, item, rule, v2):
        res = orig_verify(self, cand, item, rule, v2)
        if item["id"] == iid and not reached_gate.is_set():
            reached_gate.set()
            # Run admin rejection in another thread while worker is paused right before transaction/enqueue!
            def reject_worker():
                admin_store.action(
                    "manual_decision",
                    {"operation_id": uuid.uuid4().hex, "item_id": iid, "rule_id": r["id"], "decision": "reject"},
                )
                admin_done.set()

            t = threading.Thread(target=reject_worker)
            t.start()
            assert admin_done.wait(timeout=5)
            t.join(timeout=5)
        return res

    monkeypatch.setattr(rp.RelayPipelineV2, "_verify_delivery_credential", gated_verify)
    await lab.rt.v2.step_delivery()

    out_for_303 = [o for o in lab.outbox() if json.loads(o["ids"]) == [iid] and o["target_id"] == 303]
    assert not out_for_303, f"Rejected item MUST NOT be enqueued to 303 after admin reject! got={out_for_303}"
    with lab.rt.cache._db() as conn:
        assert conn.execute(
            "SELECT status FROM relay_candidates WHERE item_id=? AND rule_id=?", (iid, r["id"])
        ).fetchone()[0] == "excluded"


async def test_r7_p0_enqueue_first_then_reject_cancels_pending_and_fetch_blocks(lab):
    """If worker enqueues first and admin rejects after, pending is cancelled & _fetch rejects."""
    from packages.core.relay_delivery import permitted

    lab.add_source()
    lab.enable_v2()
    r = lab.add_rule(targets=["202"], outbound_model="local", hourly=6)
    iid = lab.advance_new_item("先入队后拒绝")
    for _ in range(8):
        await lab.rt.tick()
    out_row = lab.outbox()[0]
    assert out_row["status"] == "pending"
    assert permitted(lab.settings, lab.db, lab.rt.cache, out_row) is True

    # Simulate candidate marked excluded directly (e.g. stale Outbox row still pending)!
    lab.rt.cache.upsert_candidate(iid, "101", r["id"], status="excluded", skip_reason="人工拒绝")
    assert permitted(lab.settings, lab.db, lab.rt.cache, out_row) is False

    # Now restore candidate to pending_delivery and test normal admin reject cancels pending Outbox!
    with lab.rt.cache._db(write=True) as conn:
        conn.execute("UPDATE relay_candidates SET status='in_outbox' WHERE item_id=? AND rule_id=?", (iid, r["id"]))
    lab.act("manual_decision", item_id=iid, rule_id=r["id"], decision="reject")
    assert lab.outbox()[0]["status"] == "cancelled"
    assert permitted(lab.settings, lab.db, lab.rt.cache, lab.outbox()[0]) is False


async def test_r7_p0_quota_recovery_race_with_sent_target_preserves_receipt_and_blocks_quota(lab, monkeypatch):
    """Target 202 already sent + 303 waiting quota; reject races with quota recovery -> 202 stays sent, 303 NOT sent."""
    import threading
    import packages.core.relay_pipeline as rp
    from packages.core.relay import RelayStore

    lab.add_source()
    lab.enable_v2()
    r = lab.add_rule(targets=["202", "303"], outbound_model="local", hourly=1)
    seed = lab.advance_new_item("占位Race")
    with lab.db.transaction() as c:
        from packages.core.relay_delivery import enqueue
        cfg = lab.db.get_state("relay", lab.rt.key)
        enqueue(c, lab.settings, lab.db, cfg, [lab.rt.cache.get(seed)], ["303"], lab.now, rule=r)

    iid = lab.advance_new_item("部分已发竞态")
    for _ in range(8):
        await lab.rt.tick()
    with lab.db.transaction() as c:
        c.execute("UPDATE outbox SET status='sent' WHERE target_id=202")
        c.execute("UPDATE relay_deliveries SET receipt='888' WHERE target='202'")
    lab.now += 5
    await lab.rt.tick()

    lab.now += 3700
    cfg = lab.db.get_state("relay", lab.rt.key)
    cfg["rules"][r["id"]]["since"] = lab.now - 7200
    cfg["rules"][r["id"]]["max_auto_age_hours"] = 12
    lab.db.set_state("relay", lab.rt.key, cfg)

    admin_store = RelayStore(lab.settings, Database(lab.settings.database_path), clock=lambda: lab.now)
    orig_verify = rp.RelayPipelineV2._verify_delivery_credential
    fired = False

    def race_verify(self, cand, item, rule, v2):
        nonlocal fired
        res = orig_verify(self, cand, item, rule, v2)
        if item["id"] == iid and not fired:
            fired = True
            t = threading.Thread(
                target=lambda: admin_store.action(
                    "manual_decision",
                    {"operation_id": uuid.uuid4().hex, "item_id": iid, "rule_id": r["id"], "decision": "reject"},
                )
            )
            t.start()
            t.join(timeout=5)
        return res

    monkeypatch.setattr(rp.RelayPipelineV2, "_verify_delivery_credential", race_verify)
    await lab.rt.v2.step_delivery()

    out_item = [o for o in lab.outbox() if json.loads(o["ids"]) == [iid]]
    assert len(out_item) == 1 and out_item[0]["target_id"] == 202 and out_item[0]["status"] == "sent"
    with lab.rt.cache._db() as conn:
        st, ts_raw = conn.execute(
            "SELECT status, target_statuses FROM relay_candidates WHERE item_id=? AND rule_id=?", (iid, r["id"])
        ).fetchone()
    ts = json.loads(ts_raw)
    assert st == "excluded" and ts["202"] == "sent" and ts["303"] == "excluded"


async def test_r7_legacy_manual_send_remains_compatible(lab):
    """Legacy manual preview/send (no V2 rule / candidate) continues to pass _fetch()."""
    from packages.core.relay_delivery import enqueue, permitted

    lab.add_source()
    cfg = lab.db.get_state("relay", lab.rt.key)
    cfg["blind"] = {"model": "qwen"}
    lab.db.set_state("relay", lab.rt.key, cfg)
    iid = lab.add_item("人工发送兼容")
    with lab.db.transaction() as c:
        fresh = lab.db.get_state("relay", lab.rt.key)
        enqueue(c, lab.settings, lab.db, fresh, [lab.rt.cache.get(iid)], ["202"], lab.now)
    row = lab.outbox()[0]
    assert permitted(lab.settings, lab.db, lab.rt.cache, row) is True


# ---------- Round-8 Codex Review Final Boundary Test ----------

async def test_r8_closing_v2_never_lifts_rejection_on_sending_delivery(lab):
    """Closing V2 after rejecting a sending delivery MUST keep permitted() False; V1 & manual unaffected."""
    from packages.core.relay_delivery import enqueue, permitted

    lab.add_source()
    lab.enable_v2()
    r = lab.add_rule(targets=["202"], outbound_model="local", hourly=6)
    iid = lab.advance_new_item("在途拒绝关V2")
    for _ in range(8):
        await lab.rt.tick()
    out_row = lab.outbox()[0]
    assert out_row["status"] == "pending"

    # Sender claims row (sending), owner rejects rule, permitted() is False.
    with lab.db.transaction() as c:
        c.execute("UPDATE outbox SET status='sending' WHERE id=?", (out_row["id"],))
    out_row = lab.outbox()[0]
    lab.act("manual_decision", item_id=iid, rule_id=r["id"], decision="reject")
    assert permitted(lab.settings, lab.db, lab.rt.cache, out_row) is False

    # Owner turns V2 OFF -> permitted() MUST STILL return False!
    lab.act("v2_settings", settings={**lab.rt.view()["v2"], "enabled": False})
    assert permitted(lab.settings, lab.db, lab.rt.cache, out_row) is False

    # Original V1 automatic delivery (no V2 candidate/jobs) remains compatible while V2 is off.
    v1_id = lab.advance_new_item("V1兼容投递")
    with lab.db.transaction() as c:
        cfg = lab.db.get_state("relay", lab.rt.key)
        enqueue(c, lab.settings, lab.db, cfg, [lab.rt.cache.get(v1_id)], ["202"], lab.now, rule=r)
    v1_row = lab.outbox()[-1]
    assert permitted(lab.settings, lab.db, lab.rt.cache, v1_row) is True

    # Manual send (no rule) remains compatible while V2 is off.
    m_id = lab.advance_new_item("人工兼容投递")
    with lab.db.transaction() as c:
        cfg = lab.db.get_state("relay", lab.rt.key)
        enqueue(c, lab.settings, lab.db, cfg, [lab.rt.cache.get(m_id)], ["202"], lab.now)
    m_row = lab.outbox()[-1]
    assert permitted(lab.settings, lab.db, lab.rt.cache, m_row) is True


# ---------- Performance Benchmark: 100-item backlog ----------

async def test_performance_benchmark_100_items_v2_vs_naive(lab):
    lab.add_source()
    lab.enable_v2(intake_batch_size=4, outbound_batch_size=4, gpt_hourly_limit=50, gpt_daily_limit=100)
    lab.add_rule(name="规则1", targets=["202"], outbound_model="gpt")
    lab.add_rule(name="规则2", targets=["303"], outbound_model="local")
    lab.now += 600
    for i in range(100):
        lab.add_item(f"压测素材{i}", age=120 + i)

    def smart_intake(r, m):
        n = int(r["mid"])
        sc = 80 if n % 2 == 0 else 35
        return dict(
            stage="intake", model=m, model_version="qwen-bench", prompt_version=PROMPT_VERSION,
            category="聊天截图", primary_category="聊天记录", description=f"desc {n}",
            humor_score=sc, art_score=5, quality_score=80, score=sc,
            context_required=False, context_reason="", tags=["压测"],
            reason="ok", confidence=0.88, status="completed", views=1, at=lab.now,
        )

    lab.ai.intake_fn = smart_intake
    t0 = time.monotonic()
    for _ in range(30):
        await lab.rt.v2.step_intake()
    for _ in range(40):
        await lab.rt.v2.step_outbound()
    elapsed_ms = (time.monotonic() - t0) * 1000

    in_calls = len(lab.ai.intake_calls)
    out_calls = len(lab.ai.outbound_calls)
    total_calls = in_calls + out_calls
    assert in_calls == 25
    assert out_calls == 13
    assert all(c["model"] == "gpt" for c in lab.ai.outbound_calls)
    print(f"\n[BENCH-MOCK] 100 items | intake_qwen={in_calls} | outbound_gpt={out_calls} "
          f"| outbound_local=0 | total={total_calls} (vs 75 naive, -49.3%) "
          f"| local_sqlite_overhead={elapsed_ms:.1f}ms (mock model, not prod latency)")
