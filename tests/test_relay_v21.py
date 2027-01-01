"""Kurisu Relay V2.1 tests: event-driven parallel workers, priorities, migration,
failure recovery, timeout budget, queue controls & mock performance benchmarks.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import closing
from datetime import datetime
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import SecretStr

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.hybrid import BUDGET, AuxiliaryModelRouter, LocalCall
from packages.core.relay_ai import RelayAIError
from packages.core.relay_engine import RelayRuntime
from packages.core.relay_v2 import (
    BJ,
    PRIORITY_HISTORY,
    PRIORITY_LIVE,
    PRIORITY_MANUAL,
    PROMPT_VERSION,
    default_v2_config,
)
from packages.core.reply_blacklist import GroupReplyBlacklist


class FakeV21AI:
    def __init__(self, clock):
        self.clock = clock
        self.vision_ready = True
        self.intake_calls: list[dict] = []
        self.outbound_calls: list[dict] = []
        self.intake_handler = None
        self.outbound_handler = None
        self.probe_calls = 0

    async def probe(self):
        self.probe_calls += 1
        return dict(available=True, vision=True, detail="mock ok")

    async def review(self, rows, allowed, *, image_ocr):
        return {}, {}

    async def evaluate_intake(
        self, model, rows, allowed, *, standard="", vision=True, image_ocr=True,
        preview_limit=5, preferences="", reasoning_effort="medium", timeout=90,
        prompt_version=PROMPT_VERSION,
    ):
        assert allowed()
        rec = dict(model=model, gid=rows[0]["gid"], ids=[r["id"] for r in rows], timeout=timeout, at=time.monotonic())
        self.intake_calls.append(rec)
        if self.intake_handler:
            return await self.intake_handler(model, rows, allowed, timeout=timeout, prompt_version=prompt_version)
        out = {}
        for r in rows:
            out[r["id"]] = dict(
                stage="intake", model=model, model_version=f"{model}-mock",
                prompt_version=prompt_version, category="聊天截图",
                primary_category="聊天记录", description=f"内容 {r['mid']}",
                humor_score=82, art_score=5, quality_score=85, score=82,
                context_required=False, context_reason="", tags=["段子"],
                reason="好笑", confidence=0.9, status="completed", views=1, at=self.clock(),
            )
        return out, {}, dict(ms=15.0, input_tokens=300, output_tokens=100, views=len(rows), model_version=f"{model}-mock")

    async def evaluate_outbound(
        self, model, rows, allowed, *, lane="fun", standard="", vision=True, image_ocr=True,
        preview_limit=5, preferences="", reasoning_effort="medium", timeout=90,
        prompt_version=PROMPT_VERSION, intake_hints=None,
    ):
        assert allowed()
        rec = dict(model=model, gid=rows[0]["gid"], ids=[r["id"] for r in rows], timeout=timeout, at=time.monotonic())
        self.outbound_calls.append(rec)
        if self.outbound_handler:
            return await self.outbound_handler(model, rows, allowed, timeout=timeout, prompt_version=prompt_version)
        out = {}
        for r in rows:
            out[r["id"]] = dict(
                stage="outbound", model=model, model_version=f"{model}-mock",
                prompt_version=prompt_version, category="聊天截图",
                primary_category="聊天记录", score=86, recommend=True,
                reason="值得转发", confidence=0.92, status="completed", views=1, at=self.clock(),
            )
        return out, {}, dict(ms=25.0, input_tokens=450, output_tokens=90, views=len(rows), model_version=f"{model}-mock")


class V21Lab:
    def __init__(self, tmp_path):
        self.now = datetime(2026, 12, 30, 14, 0, 0, tzinfo=BJ).timestamp()
        self.settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900, allowed_groups="202,303")
        self.db = Database(self.settings.database_path)
        self.blacklist = GroupReplyBlacklist(self.db, 800)
        self.db.set_state(
            "admin_workspace", "800:groups",
            dict(at=self.now, items=[
                dict(id="101", name="来源群A"),
                dict(id="102", name="来源群B"),
                dict(id="103", name="来源群C"),
                dict(id="202", name="目标群A"),
                dict(id="303", name="目标群B"),
            ]),
        )
        self.ai = FakeV21AI(lambda: self.now)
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
        settings = {**default_v2_config(), "enabled": True, "intake_coalesce_seconds": 0, **overrides}
        self.act("v2_settings", settings=settings)

    def add_rule(self, *, name="精选", sources=None, targets=None, model="qwen", outbound_model="gpt", hourly=6, delay=60):
        cfg = self.db.get_state("relay", self.rt.key)
        cfg["blind"] = dict(model=model)
        self.db.set_state("relay", self.rt.key, cfg)
        self.act("rule", rule=dict(
            name=name, sources=sources or ["101"], targets=targets or ["202"],
            model=model, outbound_model=outbound_model, lane="fun", rev=0,
            threshold=75, intake_threshold=50, hourly=hourly, delay=delay,
            enabled=True, gpt_images=False, standard="搞笑优先",
        ))
        return self.rt.view()["rules"][-1]

    def add_item(self, text="段子", *, gid="101", age=120, historical=False, kind="forward", img_count=0, enqueue=True, priority_tier=None, source_kind=None):
        self.mid += 1
        mid = str(self.mid)
        img_keys = [f"img_{mid}_{k}" for k in range(img_count)]
        item = dict(
            gid=gid, mid=mid, at=self.now - age, uid="1024", name="群友",
            reply="", kind=kind,
            nodes=[dict(speaker="u1", text="" if (kind == "image" and not text) else text, images=img_keys)],
            historical=historical, incomplete=False,
        )
        imgs = {k: (b"\x89PNG\r\n\x1a\n" + k.encode(), "image/png", f"{self.mid:016x}") for k in img_keys}
        pol = self.rt.v2.intake_policy(gid) if enqueue else {"enqueue": False}
        assert self.rt.cache.save(
            item, imgs, lambda: True, collected=self.now - age,
            enqueue_intake=bool(pol.get("enqueue")),
            intake_model=pol.get("model", "qwen"),
            config_version=int(pol.get("config_version", 1)),
            priority_tier=priority_tier,
            source_kind=source_kind,
        ) == "saved"
        if enqueue and pol.get("enqueue"):
            self.rt.v2.notify_intake()
        return self.rt.cache.list(gid, query=mid)[0][0]["id"]

    def outbox(self):
        with closing(self.db.connect()) as c:
            return [dict(r) for r in c.execute("SELECT * FROM outbox ORDER BY id").fetchall()]


@pytest.fixture
def lab(tmp_path):
    return V21Lab(tmp_path)


# ---------- 1. Atomic enqueue & immediate wakeup (<1s) ----------

async def test_v21_new_item_atomic_enqueue_and_immediate_wakeup(lab):
    lab.add_source()
    lab.enable_v2(intake_coalesce_seconds=0, idle_poll_seconds=15)
    lab.add_rule(outbound_model="local")
    task = asyncio.create_task(lab.rt.v2.intake_worker())
    try:
        await asyncio.sleep(0.05)  # Worker now asleep waiting on idle_poll=15s
        t0 = time.monotonic()
        iid = lab.add_item("实时新素材")
        for _ in range(100):
            if lab.ai.intake_calls:
                break
            await asyncio.sleep(0.01)
        wakeup_ms = (time.monotonic() - t0) * 1000
        assert lab.ai.intake_calls and iid in lab.ai.intake_calls[0]["ids"]
        assert wakeup_ms < 1000.0
    finally:
        lab.rt.v2.request_stop()
        await asyncio.wait_for(task, timeout=2.0)


# ---------- 2. Continuous backlog drain without fixed delay (<500ms gap) ----------

async def test_v21_backlog_drains_continuously_without_fixed_delay(lab):
    lab.add_source()
    lab.enable_v2(intake_batch_size=4, intake_coalesce_seconds=0, idle_poll_seconds=15)
    lab.add_rule(outbound_model="local")
    for i in range(12):
        lab.add_item(f"积压{i}")
    task = asyncio.create_task(lab.rt.v2.intake_worker())
    try:
        for _ in range(200):
            if len(lab.ai.intake_calls) >= 3:
                break
            await asyncio.sleep(0.01)
        assert len(lab.ai.intake_calls) == 3
        gaps = [lab.ai.intake_calls[i]["at"] - lab.ai.intake_calls[i - 1]["at"] for i in range(1, 3)]
        assert all(g < 0.5 for g in gaps), f"Expected <500ms inter-batch gap, got {gaps}"
    finally:
        lab.rt.v2.request_stop()
        await asyncio.wait_for(task, timeout=2.0)


# ---------- 3. Idle state does not spin-loop or write SQLite ----------

async def test_v21_idle_worker_zero_writes_and_no_spin(lab):
    lab.add_source()
    lab.enable_v2(idle_poll_seconds=15)
    lab.rt.v2.startup_sync()
    lab.rt.v2.publish_runtime_state(force=True)
    # P2-2: Keep the SAME observer connection open across before/after checks!
    import sqlite3

    bot_obs = lab.db.connect()
    cache_obs = sqlite3.connect(lab.rt.cache.path, isolation_level=None)
    write_tx_count = 0
    cache_write_count = 0
    orig_db_tx = lab.db.transaction
    orig_cache_db = lab.rt.cache._db
    from contextlib import contextmanager

    @contextmanager
    def counted_tx(*a, **kw):
        nonlocal write_tx_count
        write_tx_count += 1
        with orig_db_tx(*a, **kw) as c:
            yield c

    @contextmanager
    def counted_cache_db(*, write=False):
        nonlocal cache_write_count
        if write:
            cache_write_count += 1
        with orig_cache_db(write=write) as c:
            yield c

    lab.db.transaction = counted_tx
    lab.rt.cache._db = counted_cache_db
    try:
        before_ver = bot_obs.execute("PRAGMA data_version").fetchone()[0]
        cache_ver_before = cache_obs.execute("PRAGMA data_version").fetchone()[0]
        task = asyncio.create_task(lab.rt.v2.intake_worker())
        try:
            await asyncio.sleep(0.25)
            assert len(lab.ai.intake_calls) == 0
            after_ver = bot_obs.execute("PRAGMA data_version").fetchone()[0]
            cache_ver_after = cache_obs.execute("PRAGMA data_version").fetchone()[0]
            assert after_ver == before_ver
            assert cache_ver_after == cache_ver_before
            assert write_tx_count == 0
            assert cache_write_count == 0
        finally:
            lab.rt.v2.request_stop()
            await asyncio.wait_for(task, timeout=2.0)
    finally:
        lab.db.transaction = orig_db_tx
        lab.rt.cache._db = orig_cache_db
        bot_obs.close()
        cache_obs.close()


# ---------- 4. 200 history items vs live arrival priority & starvation guard ----------

async def test_v21_live_priority_over_200_history_and_starvation_guard(lab):
    lab.add_source()
    lab.enable_v2(intake_batch_size=4)
    lab.add_rule(outbound_model="local")
    for i in range(200):
        lab.add_item(f"历史{i}", historical=True, age=3600 + i)
    live_id = lab.add_item("刚刚收到", historical=False, age=10)

    # First batch MUST pick the live P1 item ahead of all 200 P3 history items!
    await lab.rt.v2.step_intake(seed=False)
    assert lab.ai.intake_calls[0]["ids"] == [live_id]

    # Add 16 more live items (4 full live batches). On the 5th turn after 4 live batches,
    # starvation protection MUST give P3 history a turn!
    for i in range(16):
        lab.add_item(f"新图{i}", historical=False, age=5)
    for _ in range(4):
        await lab.rt.v2.step_intake(seed=False)
    tiers_picked = []
    for call in lab.ai.intake_calls[1:]:
        with lab.rt.cache._db() as rc:
            t = rc.execute(
                "SELECT priority_tier FROM relay_evaluation_jobs WHERE item_id=? AND stage='intake'",
                (call["ids"][0],),
            ).fetchone()[0]
        tiers_picked.append(t)
    assert PRIORITY_LIVE in tiers_picked[:3]
    assert PRIORITY_HISTORY in tiers_picked, f"Expected history turn after live streak, got {tiers_picked}"


# ---------- 5. V1 scored history never auto-requeued & idempotent migration ----------

async def test_v21_v1_scored_items_never_requeued_and_migration_idempotent(lab):
    lab.add_source()
    lab.enable_v2()
    # Class 1: item with V1 scored review + auto-migrated queued intake job (SHOULD BE CLEANED)
    c1 = lab.add_item("旧评分素材", enqueue=False)
    lab.rt.cache.save_review(
        lab.rt.cache.get(c1),
        {"score": 72, "category": "梗图", "reason": "还行", "at": lab.now - 600, "views": 1, "status": "scored"},
        lambda: True,
    )
    lab.rt.cache.enqueue_job(c1, "101", "intake", model="qwen", status="pending_intake", priority_tier=PRIORITY_HISTORY, source_kind="history")

    # Class 2: owner manual rescore job on scored item (MUST BE PRESERVED)
    lab.rt.cache.enqueue_job(c1, "101", "intake", rule_id="manual:intake:qwen", model="qwen", status="pending_intake", priority_tier=PRIORITY_MANUAL, source_kind="manual")

    # Class 3: real unscored item with queued intake job (MUST BE PRESERVED)
    c3 = lab.add_item("未评分真实素材", enqueue=True)

    # Class 4: scored item with currently leased in-flight job (MUST BE PRESERVED)
    c4 = lab.add_item("正在执行的旧评分", enqueue=False)
    lab.rt.cache.save_review(
        lab.rt.cache.get(c4),
        {"score": 60, "category": "梗图", "reason": "不错", "at": lab.now - 600, "views": 1, "status": "scored"},
        lambda: True,
    )
    j4 = lab.rt.cache.enqueue_job(c4, "101", "intake", model="qwen", status="pending_intake", priority_tier=PRIORITY_HISTORY, source_kind="history")
    lab.rt.cache.update_job(j4, lease_owner="intake", lease_until=lab.now + 120)

    # Also an untracked V1-scored item with NO job yet: seed_untracked_items MUST skip it!
    c5 = lab.add_item("无任务旧评分", enqueue=False)
    lab.rt.cache.save_review(
        lab.rt.cache.get(c5),
        {"score": 88, "category": "梗图", "reason": "很好笑", "at": lab.now - 600, "views": 1, "status": "scored"},
        lambda: True,
    )

    assert lab.rt.v2.startup_sync() == 0  # c5 skipped!
    # Verify Class 1 cleaned, Classes 2/3/4 preserved, items & reviews intact.
    with lab.rt.cache._db() as rc:
        remaining = {(r["item_id"], r["rule_id"]) for r in rc.execute("SELECT item_id, rule_id FROM relay_evaluation_jobs WHERE stage='intake'").fetchall()}
    assert (c1, "") not in remaining
    assert (c1, "manual:intake:qwen") in remaining
    assert (c3, "") in remaining
    assert (c4, "") in remaining
    assert (c5, "") not in remaining
    assert lab.rt.cache.get(c1) is not None
    # Idempotency: running migration a second time cleans 0 rows!
    assert lab.rt.cache.migrate_redundant_history_intake_jobs() == 0


# ---------- 6. Service restart recovers expired leases ----------

async def test_v21_restart_recovers_expired_lease_jobs(lab):
    lab.add_source()
    lab.enable_v2()
    iid = lab.add_item("重启恢复")
    with lab.rt.cache._db() as rc:
        jid = rc.execute("SELECT id FROM relay_evaluation_jobs WHERE item_id=?", (iid,)).fetchone()[0]
    lab.rt.cache.update_job(jid, lease_owner="dead-worker", lease_until=lab.now - 10)
    lab.restart()
    await lab.rt.v2.step_intake(seed=False)
    assert lab.ai.intake_calls and lab.ai.intake_calls[0]["ids"] == [iid]


# ---------- 7. Parallel Qwen intake & GPT outbound execution ----------

async def test_v21_qwen_intake_and_gpt_outbound_run_in_parallel(lab):
    lab.add_source()
    lab.enable_v2(intake_batch_size=1, outbound_batch_size=1)
    lab.add_rule(outbound_model="gpt")
    lab.now += 10
    id_out = lab.add_item("待复评", age=0)
    id_in = lab.add_item("待初评", age=0)
    # Put id_out directly into pending_outbound so both workers have work simultaneously.
    lab.rt.cache.save_assessment(id_out, "101", dict(
        stage="intake", model="qwen", category="屎", score=90, status="completed",
    ))
    lab.rt.cache.upsert_candidate(id_out, "101", lab.rt.view()["rules"][0]["id"], status="pending_outbound")
    with lab.rt.cache._db(write=True) as rc:
        rc.execute("UPDATE relay_evaluation_jobs SET status='intake_done' WHERE item_id=?", (id_out,))
    lab.rt.cache.enqueue_job(
        id_out, "101", "outbound", rule_id=lab.rt.view()["rules"][0]["id"],
        rule_rev=lab.rt.view()["rules"][0]["rev"], model="gpt", status="pending_outbound",
    )
    both_entered = asyncio.Event()
    in_flight = set()

    async def in_fn(model, rows, allowed, **kw):
        in_flight.add("intake")
        if in_flight == {"intake", "outbound"}:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=2.0)
        return {rows[0]["id"]: dict(
            stage="intake", model=model, model_version="qwen", prompt_version=PROMPT_VERSION,
            category="聊天截图", primary_category="聊天记录", description="d",
            humor_score=80, art_score=5, quality_score=80, score=80,
            context_required=False, context_reason="", tags=["a"],
            reason="ok", confidence=0.9, status="completed", views=1, at=lab.now,
        )}, {}, dict(ms=10.0, input_tokens=1, output_tokens=1, views=1, model_version="qwen")

    async def out_fn(model, rows, allowed, **kw):
        in_flight.add("outbound")
        if in_flight == {"intake", "outbound"}:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=2.0)
        return {rows[0]["id"]: dict(
            stage="outbound", model=model, model_version="gpt", prompt_version=PROMPT_VERSION,
            category="聊天截图", primary_category="聊天记录", score=88, recommend=True,
            reason="ok", confidence=0.9, status="completed", views=1, at=lab.now,
        )}, {}, dict(ms=10.0, input_tokens=1, output_tokens=1, views=1, model_version="gpt")

    lab.ai.intake_handler = in_fn
    lab.ai.outbound_handler = out_fn
    t1 = asyncio.create_task(lab.rt.v2.intake_worker())
    t2 = asyncio.create_task(lab.rt.v2.outbound_worker())
    try:
        await asyncio.wait_for(both_entered.wait(), timeout=2.0)
        assert both_entered.is_set()
        assert id_in
    finally:
        lab.rt.v2.request_stop()
        await asyncio.gather(t1, t2)


# ---------- 8. Same model (Qwen+Qwen) shares physical concurrency limit ----------

async def test_v21_same_model_respects_physical_concurrency(lab):
    lab.add_source()
    lab.enable_v2(intake_model="qwen", default_outbound_model="qwen", intake_batch_size=1, outbound_batch_size=1)
    r = lab.add_rule(outbound_model="qwen")
    id_out = lab.add_item("复评Qwen")
    lab.add_item("初评Qwen")
    with lab.rt.cache._db(write=True) as rc:
        rc.execute("UPDATE relay_evaluation_jobs SET status='intake_done' WHERE item_id=?", (id_out,))
    lab.rt.cache.save_assessment(id_out, "101", dict(
        stage="intake", model="qwen", category="屎", score=90, status="completed",
    ))
    lab.rt.cache.upsert_candidate(id_out, "101", r["id"], status="pending_outbound")
    lab.rt.cache.enqueue_job(id_out, "101", "outbound", rule_id=r["id"], rule_rev=r["rev"], model="qwen", status="pending_outbound")

    active = 0
    max_active = 0

    async def tracked(stage, model, rows, **kw):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.05)
        active -= 1
        if stage == "intake":
            return {rows[0]["id"]: dict(
                stage="intake", model=model, model_version="q", prompt_version=PROMPT_VERSION,
                category="聊天截图", primary_category="聊天记录", description="d",
                humor_score=80, art_score=5, quality_score=80, score=80,
                context_required=False, context_reason="", tags=["a"],
                reason="ok", confidence=0.9, status="completed", views=1, at=lab.now,
            )}, {}, dict(ms=50.0, input_tokens=1, output_tokens=1, views=1, model_version="q")
        return {rows[0]["id"]: dict(
            stage="outbound", model=model, model_version="q", prompt_version=PROMPT_VERSION,
            category="聊天截图", primary_category="聊天记录", score=88, recommend=True,
            reason="ok", confidence=0.9, status="completed", views=1, at=lab.now,
        )}, {}, dict(ms=50.0, input_tokens=1, output_tokens=1, views=1, model_version="q")

    lab.ai.intake_handler = lambda m, rs, a, **kw: tracked("intake", m, rs, **kw)
    lab.ai.outbound_handler = lambda m, rs, a, **kw: tracked("outbound", m, rs, **kw)
    t1 = asyncio.create_task(lab.rt.v2.intake_worker())
    t2 = asyncio.create_task(lab.rt.v2.outbound_worker())
    try:
        for _ in range(100):
            if lab.ai.intake_calls and lab.ai.outbound_calls:
                break
            await asyncio.sleep(0.01)
        assert max_active == 1, f"Expected physical Qwen concurrency=1, observed {max_active}"
    finally:
        lab.rt.v2.request_stop()
        await asyncio.gather(t1, t2)


# ---------- 9. GPT quota exhaustion does not block Qwen intake ----------

async def test_v21_gpt_quota_exhaustion_does_not_block_qwen_intake(lab):
    lab.add_source()
    lab.enable_v2(gpt_hourly_limit=0, gpt_daily_limit=0)
    r = lab.add_rule(outbound_model="gpt")
    lab.now += 10
    id_out = lab.add_item("卡额度", age=0)
    id_in = lab.add_item("Qwen继续", age=0)
    with lab.rt.cache._db(write=True) as rc:
        rc.execute("UPDATE relay_evaluation_jobs SET status='intake_done' WHERE item_id=?", (id_out,))
    lab.rt.cache.save_assessment(id_out, "101", dict(
        stage="intake", model="qwen", category="屎", score=90, status="completed",
    ))
    lab.rt.cache.upsert_candidate(id_out, "101", r["id"], status="pending_outbound")
    lab.rt.cache.enqueue_job(id_out, "101", "outbound", rule_id=r["id"], rule_rev=r["rev"], model="gpt", status="pending_outbound")

    await lab.rt.v2.step_outbound()
    assert await lab.rt.v2.step_intake(seed=False)
    assert any(id_in in c["ids"] for c in lab.ai.intake_calls)
    with lab.rt.cache._db() as rc:
        st = rc.execute("SELECT status FROM relay_evaluation_jobs WHERE item_id=? AND stage='outbound'", (id_out,)).fetchone()[0]
    assert st == "waiting_outbound_quota"


# ---------- 10. Qwen offline exponential backoff & recovery ----------

async def test_v21_qwen_offline_backoff_and_auto_recovery(lab):
    lab.add_source()
    lab.enable_v2(intake_batch_size=1)
    iid = lab.add_item("离线期间")

    async def fail_conn(*_a, **_kw):
        raise RelayAIError("Qwen 连接失败，本次筛选已停止。", error_code="connect_failed")

    lab.ai.intake_handler = fail_conn
    await lab.rt.v2.step_intake(seed=False)
    assert lab.rt.v2._qwen_offline_streak == 1
    assert lab.rt.v2._qwen_offline_until == pytest.approx(lab.now + 15)
    # Does NOT consume attempts!
    with lab.rt.cache._db() as rc:
        j = rc.execute("SELECT attempts, last_error_code FROM relay_evaluation_jobs WHERE item_id=?", (iid,)).fetchone()
    assert j["attempts"] == 0 and j["last_error_code"] == "connect_failed"
    # Second call while backed off skips without hitting Qwen.
    calls_before = len(lab.ai.intake_calls)
    assert not await lab.rt.v2.step_intake(seed=False)
    assert len(lab.ai.intake_calls) == calls_before
    # Advance past 15s backoff, fail again -> 30s backoff!
    lab.now += 16
    await lab.rt.v2.step_intake(seed=False)
    assert lab.rt.v2._qwen_offline_streak == 2
    assert lab.rt.v2._qwen_offline_until == pytest.approx(lab.now + 30)
    # Recover -> immediately scores queued task & resets offline streak!
    lab.now += 31
    lab.ai.intake_handler = None
    assert await lab.rt.v2.step_intake(seed=False)
    assert lab.rt.v2._qwen_offline_streak == 0
    assert lab.rt.cache.latest_assessment(iid, "intake")["status"] == "completed"


# ---------- 11. Underlying hybrid.py relay timeout > 30s ----------

async def test_v21_hybrid_relay_timeout_allows_90s_and_keeps_other_budgets(tmp_path):
    assert BUDGET["relay"] == 90
    assert BUDGET["judge"] == 10
    assert BUDGET["sticker"] == 20
    assert BUDGET["url"] == 15

    captured_timeout = {}

    class SlowHandler(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            captured_timeout["ext"] = request.extensions.get("timeout")
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok":true}'}, "finish_reason": "stop"}]})

    settings = Settings(
        _env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900,
        hybrid_enabled=True, local_llm_base_url="https://mock.local/v1",
        local_llm_api_key=SecretStr("sk-test-dummy"), local_llm_model="qwen-test",
    )
    db = Database(settings.database_path)
    router = AuxiliaryModelRouter(settings, db, transport=SlowHandler())
    try:
        call = LocalCall("sys", {"x": 1}, 64, lambda raw: json.loads(raw))
        res, reason, _, _ = await router._request("relay", call, call.messages(), config={"relay_seconds": 90})
        assert reason == "" and res == {"ok": True}
        assert captured_timeout["ext"]["read"] == 90
        # Non-relay task must stay capped at its own small BUDGET!
        await router._request("judge", call, call.messages(), config={"judge_seconds": 90})
        assert captured_timeout["ext"]["read"] == 10
    finally:
        await router.close()


# ---------- 12. Generation timeout & invalid JSON persistent split (4->2->1) ----------

@pytest.mark.parametrize("err_code,msg", [
    ("generation_timeout", "Qwen 请求超时，本次筛选已停止。"),
    ("invalid_json", "模型返回的编号、评分或分类格式无效。"),
])
async def test_v21_timeout_and_invalid_json_split_persistently(lab, err_code, msg):
    lab.add_source()
    lab.enable_v2(intake_batch_size=4)
    for i in range(4):
        lab.add_item(f"拆批{i}")

    async def always_fail(*_a, **_kw):
        raise RelayAIError(msg, error_code=err_code)

    lab.ai.intake_handler = always_fail
    await lab.rt.v2.step_intake(seed=False)
    lab.now += 25  # Delay 25s: halves MUST NOT re-merge!
    await lab.rt.v2.step_intake(seed=False)
    lab.now += 25
    await lab.rt.v2.step_intake(seed=False)
    sizes = [len(c["ids"]) for c in lab.ai.intake_calls]
    assert sizes == [4, 2, 1], f"Expected persistent split 4->2->1 for {err_code}, got {sizes}"


# ---------- 13. Fair round-robin across source groups (never mixes gids) ----------

async def test_v21_fair_round_robin_and_no_cross_group_batch(lab):
    lab.add_source("101")
    lab.add_source("102")
    lab.add_source("103")
    lab.enable_v2(intake_batch_size=4)
    for i in range(10):
        lab.add_item(f"A{i}", gid="101")
    for i in range(4):
        lab.add_item(f"B{i}", gid="102")
    for i in range(4):
        lab.add_item(f"C{i}", gid="103")
    for _ in range(3):
        await lab.rt.v2.step_intake(seed=False)
    gids = [c["gid"] for c in lab.ai.intake_calls]
    assert gids == ["101", "102", "103"], f"Expected round-robin across 3 groups, got {gids}"
    # Verify NO batch ever mixes items from different gids.
    for call in lab.ai.intake_calls:
        item_gids = {lab.rt.cache.get(iid)["gid"] for iid in call["ids"]}
        assert len(item_gids) == 1


# ---------- 14. Dynamic coalescing (single live waits; backlog skips) ----------

async def test_v21_dynamic_coalescing_wakes_early_for_second_item(lab):
    lab.add_source()
    lab.enable_v2(intake_batch_size=4, intake_coalesce_seconds=2, idle_poll_seconds=15)
    lab.add_item("第1条")
    task = asyncio.create_task(lab.rt.v2.intake_worker())
    try:
        await asyncio.sleep(0.08)
        assert len(lab.ai.intake_calls) == 0  # Still coalescing single item!
        t0 = time.monotonic()
        lab.add_item("第2条")  # Should wake early and dispatch batch of 2!
        for _ in range(100):
            if lab.ai.intake_calls:
                break
            await asyncio.sleep(0.01)
        assert len(lab.ai.intake_calls) == 1
        assert len(lab.ai.intake_calls[0]["ids"]) == 2
        assert (time.monotonic() - t0) < 1.0
    finally:
        lab.rt.v2.request_stop()
        await asyncio.wait_for(task, timeout=2.0)


# ---------- 15. queue_control & queue_view APIs + alerts ----------

async def test_v21_queue_control_and_view_filters_and_alerts(lab):
    lab.add_source("101")
    lab.add_source("102")
    lab.enable_v2()
    id_a = lab.add_item("A组", gid="101")
    lab.add_item("B组", gid="102", historical=True)
    res_p = lab.act("queue_control", op="pause_intake")
    assert "暂停" in res_p["message"]
    assert not await lab.rt.v2.step_intake(seed=False)
    lab.act("queue_control", op="resume_intake")
    lab.act("queue_control", op="pause_history")
    lab.act("queue_control", op="resume_history")
    lab.act("queue_control", op="pause_outbound")
    lab.act("queue_control", op="resume_outbound")

    qv = lab.rt.queue_view(gid="101", tier="1")
    assert len(qv["items"]) == 1 and qv["items"][0]["item_id"] == id_a
    assert len(qv["by_source"]) == 2
    assert "workers" in qv and "metrics" in qv and "alerts" in qv

    # Prioritize job to P0.
    jid = qv["items"][0]["id"]
    lab.act("queue_control", op="prioritize_job", id=jid)
    assert lab.rt.queue_view(tier="0")["items"][0]["id"] == jid

    # Mark failed -> retry_failed resets to P2.
    lab.rt.cache.update_job(jid, status="model_unavailable", attempts=3)
    res_r = lab.act("queue_control", op="retry_failed")
    assert res_r["retried"] == 1
    assert lab.rt.queue_view(tier="2")["items"][0]["status"] == "pending_intake"

    # Trigger alerts: backlog > 30 + Qwen offline >= 10 min.
    for i in range(32):
        lab.add_item(f"积压告警{i}", gid="101")
    lab.rt.db.set_state("relay_runtime_v2", lab.rt.key, {
        "workers": {"intake": {"state": "offline", "offline_since": lab.now - 700, "last_progress_at": lab.now - 400}},
    })
    alert_codes = {a["code"] for a in lab.rt.queue_view()["alerts"]}
    assert "live_backlog" in alert_codes
    assert "qwen_offline" in alert_codes


# ---------- 16. Mock Performance Benchmarks (Section 12.2) ----------

async def test_v21_mock_benchmarks_all_scenarios(lab, capsys):
    """Measured offline benchmarks with mock model (NOT real Qwen/GPT inference latency)."""
    lab.add_source("101")
    lab.add_source("102")
    lab.add_source("103")
    lab.enable_v2(intake_batch_size=4, intake_coalesce_seconds=0, idle_poll_seconds=15)
    lab.add_rule(sources=["101", "102", "103"], outbound_model="local")

    # Scenario A: 100 forwards
    t0 = time.monotonic()
    for i in range(100):
        lab.add_item(f"转发{i}", gid="101", kind="forward")
    while await lab.rt.v2.step_intake(seed=False):
        pass
    t_fwd = (time.monotonic() - t0) * 1000
    calls_fwd = len(lab.ai.intake_calls)

    # Scenario B: 100 single-image
    lab.ai.intake_calls.clear()
    t0 = time.monotonic()
    for _i in range(100):
        lab.add_item("", gid="101", kind="image", img_count=1)
    while await lab.rt.v2.step_intake(seed=False):
        pass
    t_img1 = (time.monotonic() - t0) * 1000
    calls_img1 = len(lab.ai.intake_calls)

    # Scenario C: 100 multi-image (3 real PNGs per item) through REAL build_intake_request() & 5-image budget!
    import io
    from PIL import Image
    from packages.core.relay_prompts_v2 import build_intake_request

    buf = io.BytesIO()
    Image.new("RGB", (120, 120), color=(90, 140, 200)).save(buf, format="PNG")
    real_png = buf.getvalue()
    multi_rows = []
    for i in range(100):
        mid = str(9000 + i)
        img_keys = [f"mimg_{i}_{k}" for k in range(3)]
        it = dict(
            gid="101", mid=mid, at=lab.now - 10, uid="1024", name="群友",
            reply="", kind="image",
            nodes=[dict(speaker="u1", text="", images=img_keys)],
            historical=False, incomplete=False,
        )
        imgs = {k: (real_png, "image/png", f"{i:08x}{idx:08x}") for idx, k in enumerate(img_keys)}
        assert lab.rt.cache.save(it, imgs, lambda: True, collected=lab.now - 10, enqueue_intake=False) == "saved"
        multi_rows.append(lab.rt.cache.list("101", query=mid)[0][0])

    # Run through real build_intake_request() with preview_limit=5 & intake_batch_size=4, mocking only model response.
    t0 = time.monotonic()
    pending_multi = list(multi_rows)
    real_batches = 0
    deferred_total = 0
    total_views = 0
    while pending_multi:
        window = pending_multi[:4]
        _call, _msgs, _fmt, keys, rejected, views = build_intake_request(
            lab,
            lab.rt.cache,
            window,
            model="qwen",
            model_version="qwen-mock",
            prompt_version=PROMPT_VERSION,
            vision=True,
            image_ocr=False,
            preview_limit=5,
        )
        assert not rejected, f"Unexpected projection rejections: {rejected}"
        accepted_ids = set(keys.values())
        assert accepted_ids, "Projection must accept at least one valid item"
        deferred_total += len(window) - len(accepted_ids)
        total_views += views
        real_batches += 1
        pending_multi = [r for r in pending_multi if r["id"] not in accepted_ids]
    t_imgm = (time.monotonic() - t0) * 1000
    calls_imgm = real_batches
    # With 5-image budget & 3 images/item, each batch fits at most 1 item (2 items would need 6 images > 5)!
    assert calls_imgm == 100 and deferred_total == 3 * 97 + 2 + 1 and total_views == 300

    # Scenario D: 200 history + 10 live arrival (fresh post-idle state)
    lab.ai.intake_calls.clear()
    for i in range(200):
        lab.add_item(f"H{i}", gid="101", historical=True, age=3600 + i)
    live_ids = {lab.add_item(f"L{i}", gid="101", historical=False, age=5) for i in range(10)}
    live_batches = 0
    for _ in range(3):
        await lab.rt.v2.step_intake(seed=False)
        live_batches += sum(1 for x in lab.ai.intake_calls[-1]["ids"] if x in live_ids)
    assert live_batches == 10

    assert calls_fwd == 25 and calls_img1 == 25
    with capsys.disabled():
        print(
            f"\n[V2.1 Mock Benchmark] 100-fwd: {calls_fwd} calls / {t_fwd:.1f}ms | "
            f"100-1img: {calls_img1} calls / {t_img1:.1f}ms | "
            f"100-3img (real build_intake_request, preview=5): {calls_imgm} calls / {t_imgm:.1f}ms "
            f"(deferred={deferred_total}, views={total_views}) | "
            f"200H+10L live-first: {live_batches}/10 in first 3 batches (mock model)"
        )


# ---------- 17. Codex V2.1 Round-1 Regressions ----------

async def test_v21_r1_p0_cancel_during_timeout_split_never_resurrects_or_sends(lab):
    """P0: Item A cancelled while in-flight + model generation_timeout split must NEVER resurrect A."""
    lab.add_source()
    lab.enable_v2(intake_batch_size=4, intake_coalesce_seconds=0, idle_poll_seconds=15)
    lab.add_rule(outbound_model="local", delay=60)
    lab.now += 10
    id_a = lab.add_item("会被取消A", age=0)
    id_b = lab.add_item("正常保留B", age=0)
    lab.now += 65

    first_call = asyncio.Event()
    release_fail = asyncio.Event()
    attempt = {"n": 0}

    async def handler(model, rows, allowed, **kw):
        attempt["n"] += 1
        if attempt["n"] == 1:
            first_call.set()
            await asyncio.wait_for(release_fail.wait(), timeout=2.0)
            raise RelayAIError("Qwen 请求超时，本次筛选已停止。", error_code="generation_timeout")
        return {
            r["id"]: dict(
                stage="intake", model=model, model_version="qwen-mock",
                prompt_version=PROMPT_VERSION, category="聊天截图",
                primary_category="聊天记录", description="d",
                humor_score=85, art_score=5, quality_score=85, score=85,
                context_required=False, context_reason="", tags=["梗"],
                reason="ok", confidence=0.9, status="completed", views=1, at=lab.now,
            )
            for r in rows
        }, {}, dict(ms=10.0, input_tokens=1, output_tokens=1, views=len(rows), model_version="qwen-mock")

    lab.ai.intake_handler = handler
    t_in = asyncio.create_task(lab.rt.v2.intake_worker())
    t_out = asyncio.create_task(lab.rt.v2.outbound_worker())
    t_del = asyncio.create_task(lab.rt.v2.delivery_worker())
    try:
        await asyncio.wait_for(first_call.wait(), timeout=2.0)
        with lab.rt.cache._db() as rc:
            jid_a = rc.execute("SELECT id FROM relay_evaluation_jobs WHERE item_id=? AND stage='intake'", (id_a,)).fetchone()[0]
        lab.act("queue_action", op="cancel", id=jid_a)
        release_fail.set()
        for _ in range(50):
            if attempt["n"] == 1:
                with lab.rt.cache._db() as rc:
                    jb_st = rc.execute("SELECT next_attempt_at, batch_limit FROM relay_evaluation_jobs WHERE item_id=? AND stage='intake'", (id_b,)).fetchone()
                if jb_st and jb_st["batch_limit"] == 1:
                    break
            await asyncio.sleep(0.01)
        # Advance frozen fake clock past the 1s split retry delay and wake intake worker.
        lab.now += 2
        lab.rt.v2.notify_intake()
        for _ in range(150):
            if len(lab.outbox()) >= 1:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.05)
        # Assert A stayed cancelled, NEVER re-entered intake, and NEVER reached Outbox!
        with lab.rt.cache._db() as rc:
            rows_a = [dict(r) for r in rc.execute("SELECT stage, status FROM relay_evaluation_jobs WHERE item_id=?", (id_a,)).fetchall()]
            cands_a = [dict(r) for r in rc.execute("SELECT status FROM relay_candidates WHERE item_id=?", (id_a,)).fetchall()]
        assert rows_a == [{"stage": "intake", "status": "cancelled"}]
        assert not cands_a
        assert all(id_a not in c["ids"] for c in lab.ai.intake_calls[1:])
        assert len(lab.outbox()) == 1
        with closing(lab.db.connect()) as c:
            deliv = c.execute("SELECT ids FROM relay_deliveries").fetchone()
        assert json.loads(deliv[0]) == [id_b]
    finally:
        lab.rt.v2.request_stop()
        await asyncio.gather(t_in, t_out, t_del)


async def test_v21_r1_p1_pause_outbound_does_not_revoke_inflight_intake(lab):
    """P1-1: Pausing GPT outbound review while Qwen intake is in-flight must NOT revoke Qwen's result."""
    lab.add_source()
    lab.enable_v2(intake_batch_size=1, intake_coalesce_seconds=0)
    lab.add_rule(outbound_model="gpt", delay=60)
    lab.now += 10
    iid = lab.add_item("在途初评", age=0)
    lab.now += 65

    started = asyncio.Event()
    finish = asyncio.Event()

    async def in_fn(model, rows, allowed, **kw):
        started.set()
        await asyncio.wait_for(finish.wait(), timeout=2.0)
        assert allowed(), "Pausing outbound MUST NOT invalidate in-flight intake allowed()"
        return {rows[0]["id"]: dict(
            stage="intake", model=model, model_version="qwen-mock",
            prompt_version=PROMPT_VERSION, category="聊天截图",
            primary_category="聊天记录", description="d",
            humor_score=84, art_score=5, quality_score=85, score=84,
            context_required=False, context_reason="", tags=["梗"],
            reason="好笑", confidence=0.92, status="completed", views=1, at=lab.now,
        )}, {}, dict(ms=10.0, input_tokens=1, output_tokens=1, views=1, model_version="qwen-mock")

    lab.ai.intake_handler = in_fn
    step_task = asyncio.create_task(lab.rt.v2.step_intake(seed=False))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    lab.act("queue_control", op="pause_outbound")
    finish.set()
    assert await step_task

    with lab.rt.cache._db() as rc:
        in_st = rc.execute("SELECT status FROM relay_evaluation_jobs WHERE item_id=? AND stage='intake'", (iid,)).fetchone()[0]
        out_st = rc.execute("SELECT status FROM relay_evaluation_jobs WHERE item_id=? AND stage='outbound'", (iid,)).fetchone()[0]
    assert in_st == "intake_done"
    assert out_st == "pending_outbound"
    # While outbound paused, outbound does nothing.
    assert not await lab.rt.v2.step_outbound()
    # Resume outbound -> proceeds cleanly to GPT & delivery!
    lab.act("queue_control", op="resume_outbound")
    assert await lab.rt.v2.step_outbound()
    assert await lab.rt.v2.step_delivery()
    assert len(lab.outbox()) == 1


async def test_v21_r1_p1_startup_migration_backlog_is_p3_behind_live(lab):
    """P1-2: 200 pre-startup unscored items with historical=False MUST migrate as P3 behind live P1."""
    lab.add_source()
    lab.enable_v2(intake_batch_size=4)
    for i in range(200):
        lab.add_item(f"启动前未评分{i}", historical=False, age=300 + i, enqueue=False)
    assert lab.rt.v2.startup_sync() == 200
    with lab.rt.cache._db() as rc:
        tiers = {r[0] for r in rc.execute("SELECT priority_tier FROM relay_evaluation_jobs WHERE stage='intake'").fetchall()}
    assert tiers == {PRIORITY_HISTORY}

    live_ids = {lab.add_item(f"启动后实时{i}", historical=False, age=1, enqueue=True) for i in range(10)}
    picked_live = 0
    for _ in range(3):
        assert await lab.rt.v2.step_intake(seed=False)
        picked_live += sum(1 for x in lab.ai.intake_calls[-1]["ids"] if x in live_ids)
    assert picked_live == 10


async def test_v21_r1_p1_paused_source_does_not_busy_spin(lab):
    """P1-3: Single source paused with pending backlog MUST wait on event, not busy-spin."""
    lab.add_source("101")
    lab.enable_v2(idle_poll_seconds=15, intake_coalesce_seconds=0)
    lab.add_item("待评积压", gid="101")
    lab.act("v2_settings", settings={"source_intake_models": {"101": "paused"}})

    calls = {"n": 0}
    orig_step = lab.rt.v2.step_intake

    async def spy_step(*a, **kw):
        calls["n"] += 1
        return await orig_step(*a, **kw)

    lab.rt.v2.step_intake = spy_step
    task = asyncio.create_task(lab.rt.v2.intake_worker())
    try:
        await asyncio.sleep(0.35)
        assert calls["n"] <= 2, f"Expected no busy-spin when source is paused, got {calls['n']} calls"
        assert len(lab.ai.intake_calls) == 0
    finally:
        lab.rt.v2.request_stop()
        await asyncio.wait_for(task, timeout=2.0)


async def test_v21_r1_p1_startup_migration_paginates_all_450_items(lab):
    """P1-4a: 450 untracked unscored items MUST all be queued across paginated startup migration."""
    lab.add_source("101")
    lab.enable_v2(intake_batch_size=4)
    for i in range(450):
        lab.add_item(f"大积压{i}", gid="101", age=100 + i, enqueue=False)

    # First verify full synchronous startup_sync() queues all 450.
    assert lab.rt.v2.startup_sync() == 450
    with lab.rt.cache._db() as rc:
        total = rc.execute("SELECT count(*) FROM relay_evaluation_jobs WHERE stage='intake'").fetchone()[0]
    assert total == 450
    # Idempotent: second call queues 0.
    assert lab.rt.v2.startup_sync() == 0

    # Also verify chunked max_batches=1 progression finishes all 450 when invoked via worker loop.
    with lab.rt.cache._db(write=True) as rc:
        rc.execute("DELETE FROM relay_evaluation_jobs")
    lab.rt.v2._startup_synced = False
    lab.rt.v2._seed_pending = False
    lab.rt.v2._seed_cursor = (0.0, "")
    seeded_total = lab.rt.v2.startup_sync(max_batches=1)
    assert seeded_total == 200
    assert lab.rt.v2._seed_pending is True
    with closing(lab.db.connect()) as c:
        from packages.core.relay_state import config as load_cfg
        cfg = load_cfg(c, lab.settings)
    v2 = lab.rt.v2._v2(cfg)
    while lab.rt.v2._seed_pending:
        seeded_total += lab.rt.v2._seed_one_page(cfg, v2, limit=200)
    assert seeded_total == 450


async def test_v21_r1_p1_source_resume_backfills_items_captured_while_paused(lab):
    """P1-4b: Items captured while a source is paused MUST be backfilled & scored upon resume."""
    lab.add_source("101")
    lab.enable_v2(intake_batch_size=4)
    lab.rt.v2.startup_sync()
    # Pause source 101, capture 3 items (no intake jobs created by intake_policy).
    lab.act("v2_settings", settings={"source_intake_models": {"101": "paused"}})
    assert not await lab.rt.v2.step_intake(seed=False)
    ids = [lab.add_item(f"暂停期间{i}", gid="101", enqueue=True) for i in range(3)]
    with lab.rt.cache._db() as rc:
        cnt_paused = rc.execute("SELECT count(*) FROM relay_evaluation_jobs WHERE stage='intake'").fetchone()[0]
    assert cnt_paused == 0

    # Resume source 101 -> targeted backfill runs even with seed=False!
    lab.act("v2_settings", settings={"source_intake_models": {}})
    assert await lab.rt.v2.step_intake(seed=False)
    scored_ids = set(lab.ai.intake_calls[-1]["ids"])
    assert scored_ids == set(ids)


# ---------- 18. Codex V2.1 Round-2 Regressions ----------

async def test_v21_r2_p1_fast_pause_capture_resume_between_worker_polls(lab):
    """P1-1: Source paused -> item captured -> source resumed while worker is busy/asleep
    (NEVER observing the paused state, and WITHOUT calling step_intake during pause)
    MUST still backfill and score the captured item!
    """
    lab.add_source("101")
    lab.add_source("102")
    lab.enable_v2(intake_batch_size=1, intake_coalesce_seconds=0, idle_poll_seconds=15)
    lab.rt.v2.startup_sync()

    # Start a blocking intake call on group 102 so the real intake_worker is occupied
    # and completely misses the pause->capture->resume window on group 101!
    in_flight = asyncio.Event()
    release_102 = asyncio.Event()
    target_102 = lab.add_item("阻塞102", gid="102", enqueue=True)

    async def handler(model, rows, allowed, **kw):
        if rows[0]["id"] == target_102:
            in_flight.set()
            await asyncio.wait_for(release_102.wait(), timeout=2.0)
        return {
            r["id"]: dict(
                stage="intake", model=model, model_version="qwen-mock",
                prompt_version=PROMPT_VERSION, category="聊天截图",
                primary_category="聊天记录", description="d",
                humor_score=80, art_score=5, quality_score=85, score=80,
                context_required=False, context_reason="", tags=["梗"],
                reason="ok", confidence=0.9, status="completed", views=1, at=lab.now,
            )
            for r in rows
        }, {}, dict(ms=10.0, input_tokens=1, output_tokens=1, views=len(rows), model_version="qwen-mock")

    lab.ai.intake_handler = handler
    worker = asyncio.create_task(lab.rt.v2.intake_worker())
    try:
        await asyncio.wait_for(in_flight.wait(), timeout=2.0)
        # Complete pause -> capture -> resume on group 101 ENTIRELY while worker is blocked on 102!
        lab.act("v2_settings", settings={"source_intake_models": {"101": "paused"}})
        missed_id = lab.add_item("快速暂停期间素材", gid="101", enqueue=True)
        lab.act("v2_settings", settings={"source_intake_models": {}})
        # Verify no live call happened for 101 yet.
        assert all(missed_id not in c["ids"] for c in lab.ai.intake_calls)
        release_102.set()
        lab.rt.v2.notify_intake()
        for _ in range(150):
            if any(missed_id in c["ids"] for c in lab.ai.intake_calls):
                break
            await asyncio.sleep(0.02)
        assert any(missed_id in c["ids"] for c in lab.ai.intake_calls), "Missed item captured during fast pause->resume!"
        assert lab.rt.cache.latest_assessment(missed_id, "intake")["status"] == "completed"
    finally:
        lab.rt.v2.request_stop()
        await asyncio.wait_for(worker, timeout=2.0)


async def test_v21_r2_p1_qwen_offline_does_not_block_gpt_source_or_manual_gpt(lab):
    """P1-2: When global intake_model=qwen is offline, a source overridden to GPT
    (and manual GPT rescore jobs) MUST keep running; Qwen jobs wait without busy-spin
    and resume cleanly after Qwen recovers.
    """
    lab.add_source("101")  # Qwen (global default)
    lab.add_source("102")  # Overridden to GPT
    lab.enable_v2(intake_model="qwen", source_intake_models={"102": "gpt"}, intake_batch_size=4, intake_coalesce_seconds=0, idle_poll_seconds=15)
    lab.rt.v2.startup_sync()

    qwen_id = lab.add_item("Qwen群素材", gid="101")
    gpt_id = lab.add_item("GPT群素材", gid="102")
    manual_src = lab.add_item("手动GPT素材", gid="101", enqueue=False)
    lab.act("rescore", ids=[manual_src], stage="intake", model="gpt")

    # Simulate Qwen offline backoff (300s).
    lab.rt.v2._qwen_offline_since = lab.now
    lab.rt.v2._qwen_offline_until = lab.now + 300.0
    lab.rt.v2._qwen_offline_streak = 2

    # Run real intake_worker briefly: GPT source + manual GPT MUST run; Qwen MUST wait!
    worker = asyncio.create_task(lab.rt.v2.intake_worker())
    try:
        for _ in range(100):
            called = {i for c in lab.ai.intake_calls for i in c["ids"]}
            if gpt_id in called and manual_src in called:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.15)
        called_models = {i: c["model"] for c in lab.ai.intake_calls for i in c["ids"]}
        assert called_models.get(gpt_id) == "gpt"
        assert called_models.get(manual_src) == "gpt"
        assert qwen_id not in called_models, "Offline Qwen job must NOT be called during backoff!"
        # Advance clock past Qwen recovery -> Qwen job resumes without switching to GPT!
        lab.now += 301.0
        lab.rt.v2.notify_intake()
        for _ in range(100):
            if any(qwen_id in c["ids"] for c in lab.ai.intake_calls):
                break
            await asyncio.sleep(0.02)
        called_models = {i: c["model"] for c in lab.ai.intake_calls for i in c["ids"]}
        assert called_models.get(qwen_id) == "qwen"
    finally:
        lab.rt.v2.request_stop()
        await asyncio.wait_for(worker, timeout=2.0)


async def test_v21_r2_p1_legacy_jobs_upgrade_reclassifies_tiers_idempotently(tmp_path):
    """P1-3: Upgrading a pre-V2.1 relay_evaluation_jobs table (without priority_tier/source_kind)
    MUST classify manual->P0, retry->P2, historical & pre-upgrade backlog->P3,
    preserve active leases & V1 scored cleanup, remain idempotent across restarts,
    and let post-upgrade live P1 items run FIRST!
    """
    import sqlite3

    now = datetime(2026, 12, 30, 14, 0, 0, tzinfo=BJ).timestamp()
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900, allowed_groups="202")
    db = Database(settings.database_path)
    db.set_state(
        "admin_workspace", "800:groups",
        dict(at=now, items=[dict(id="101", name="来源群A"), dict(id="202", name="目标群A")]),
    )
    owner = str(settings.owner_qq)
    relay_dir = tmp_path / "relay"
    relay_dir.mkdir(parents=True, exist_ok=True)
    cache_path = relay_dir / f"{settings.bot_qq}.sqlite3"

    # Build a genuine pre-V2.1 SQLite database WITHOUT priority_tier / source_kind / enqueued_at!
    conn = sqlite3.connect(cache_path, isolation_level=None)
    conn.executescript(
        """
        CREATE TABLE items(
            id TEXT PRIMARY KEY, gid TEXT NOT NULL, mid TEXT NOT NULL, at REAL NOT NULL,
            kind TEXT NOT NULL, reply TEXT NOT NULL, excluded INTEGER NOT NULL DEFAULT 0,
            collected REAL NOT NULL, payload TEXT NOT NULL, size INTEGER NOT NULL, UNIQUE(gid,mid)
        );
        CREATE TABLE images(item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE, id TEXT PRIMARY KEY, mime TEXT NOT NULL, body BLOB NOT NULL);
        CREATE TABLE attachments(item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE, body TEXT, expires REAL NOT NULL, deps TEXT NOT NULL);
        CREATE TABLE reviews(item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE, owner TEXT NOT NULL, body TEXT NOT NULL);
        CREATE TABLE removed(key TEXT PRIMARY KEY, expires REAL NOT NULL);
        CREATE TABLE usage(id INTEGER PRIMARY KEY, bytes INTEGER NOT NULL);
        INSERT INTO usage VALUES (1, 0);
        CREATE TABLE relay_assessments(
            id TEXT PRIMARY KEY, item_id TEXT NOT NULL, owner TEXT NOT NULL, gid TEXT NOT NULL,
            stage TEXT NOT NULL, rule_id TEXT NOT NULL DEFAULT '', model TEXT NOT NULL,
            model_version TEXT NOT NULL DEFAULT '', prompt_version TEXT NOT NULL DEFAULT 'relay-v2.0',
            cache_key TEXT NOT NULL DEFAULT '', category TEXT NOT NULL DEFAULT '',
            primary_category TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',
            humor_score INTEGER, art_score INTEGER, quality_score INTEGER, score INTEGER,
            recommend INTEGER, context_required INTEGER NOT NULL DEFAULT 0,
            context_reason TEXT NOT NULL DEFAULT '', context_fp TEXT NOT NULL DEFAULT '',
            tags TEXT NOT NULL DEFAULT '[]', reason TEXT NOT NULL DEFAULT '',
            confidence REAL, status TEXT NOT NULL, error TEXT NOT NULL DEFAULT '',
            views INTEGER NOT NULL DEFAULT 0, input_tokens INTEGER, output_tokens INTEGER, ms REAL,
            config_version INTEGER NOT NULL DEFAULT 1, legacy INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL
        );
        CREATE TABLE relay_evaluation_jobs(
            id TEXT PRIMARY KEY, item_id TEXT NOT NULL, owner TEXT NOT NULL, gid TEXT NOT NULL,
            rule_id TEXT NOT NULL DEFAULT '', stage TEXT NOT NULL, model TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3,
            next_attempt_at REAL NOT NULL DEFAULT 0, lease_owner TEXT NOT NULL DEFAULT '',
            lease_until REAL NOT NULL DEFAULT 0, config_version INTEGER NOT NULL DEFAULT 1,
            context_required INTEGER NOT NULL DEFAULT 0, priority_score INTEGER NOT NULL DEFAULT 0,
            manual_boost INTEGER NOT NULL DEFAULT 0, skip_reason TEXT NOT NULL DEFAULT '',
            error TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, updated_at REAL NOT NULL
        );
        CREATE TABLE relay_candidates(
            id TEXT PRIMARY KEY, item_id TEXT NOT NULL, owner TEXT NOT NULL, gid TEXT NOT NULL,
            rule_id TEXT NOT NULL, target_key TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
            priority_score INTEGER NOT NULL DEFAULT 0, manual_boost INTEGER NOT NULL DEFAULT 0,
            intake_assessment_id TEXT NOT NULL DEFAULT '', outbound_assessment_id TEXT NOT NULL DEFAULT '',
            context_status TEXT NOT NULL DEFAULT '', context_reason TEXT NOT NULL DEFAULT '',
            skip_reason TEXT NOT NULL DEFAULT '', enqueued_at REAL NOT NULL DEFAULT 0,
            expires_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL,
            UNIQUE(owner, item_id, rule_id)
        );
        """
    )

    def put_item(iid, mid, *, historical=False):
        payload = json.dumps({
            "id": iid, "gid": "101", "mid": mid, "at": now - 600, "uid": "1024", "name": "u",
            "reply": "", "kind": "forward", "fingerprint": f"fp-{mid}",
            "nodes": [{"speaker": "u1", "text": f"msg {mid}", "images": []}],
            "historical": historical, "incomplete": False,
        }, ensure_ascii=False)
        conn.execute(
            "INSERT INTO items(id,gid,mid,at,kind,reply,excluded,collected,payload,size) VALUES(?,?,?,?,?,?,0,?,?,?)",
            (iid, "101", mid, now - 600, "forward", "", now - 600, payload, len(payload)),
        )

    def put_job(jid, iid, *, rule_id="", attempts=0, manual_boost=0, lease_owner="", lease_until=0.0):
        conn.execute(
            "INSERT INTO relay_evaluation_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (jid, iid, owner, "101", rule_id, "intake", "qwen", "pending_intake", attempts, 3,
             now - 600, lease_owner, lease_until, 1, 0, 0, manual_boost, "", "", now - 600, now - 600),
        )

    # 20 legacy historical queued jobs
    for i in range(20):
        put_item(f"h{i}", f"H{i}", historical=True)
        put_job(f"jh{i}", f"h{i}")
    # 1 manual rescore job
    put_item("m0", "M0", historical=True)
    put_job("jm0", "m0", rule_id="manual:intake:qwen")
    # 1 retry job (attempts=1)
    put_item("r0", "R0", historical=False)
    put_job("jr0", "r0", attempts=1)
    # 1 pre-upgrade non-historical backlog job
    put_item("b0", "B0", historical=False)
    put_job("jb0", "b0")
    # 1 actively leased job on a V1-scored item (MUST keep lease & NOT be deleted!)
    put_item("l0", "L0", historical=True)
    conn.execute(
        "INSERT INTO reviews VALUES(?,?,?)",
        ("l0", owner, json.dumps({"status": "scored", "score": 70, "category": "梗图", "reason": "ok", "at": now - 900, "views": 1})),
    )
    put_job("jl0", "l0", lease_owner="active-worker", lease_until=now + 120)
    # 1 unleased redundant job on a V1-scored item (MUST be cleaned by startup_sync!)
    put_item("s0", "S0", historical=True)
    conn.execute(
        "INSERT INTO reviews VALUES(?,?,?)",
        ("s0", owner, json.dumps({"status": "scored", "score": 75, "category": "梗图", "reason": "ok", "at": now - 900, "views": 1})),
    )
    put_job("js0", "s0")
    conn.close()

    class App:
        pass

    app = App()
    app.settings = settings
    app.db = db
    app.blacklist = GroupReplyBlacklist(db, 800)
    ai = FakeV21AI(lambda: now)
    rt = RelayRuntime(app, clock=lambda: now)
    rt.ai = ai
    rt.action("source", dict(operation_id=uuid.uuid4().hex, confirmed=True, gid="101", enabled=True, models=True, images=True, rev=0))
    rt.action("v2_settings", dict(operation_id=uuid.uuid4().hex, confirmed=True, settings={**default_v2_config(), "enabled": True, "intake_coalesce_seconds": 0}))
    rt.v2.startup_sync()

    with rt.cache._db() as rc:
        rows = {r["id"]: (r["priority_tier"], r["source_kind"], r["lease_owner"]) for r in rc.execute("SELECT id, priority_tier, source_kind, lease_owner FROM relay_evaluation_jobs").fetchall()}
    assert rows["jm0"][:2] == (PRIORITY_MANUAL, "manual")
    assert rows["jr0"][:2] == (2, "retry")
    assert rows["jb0"][:2] == (PRIORITY_HISTORY, "migration")
    assert rows["jh0"][:2] == (PRIORITY_HISTORY, "history")
    assert rows["jl0"] == (PRIORITY_HISTORY, "history", "active-worker")
    assert "js0" not in rows

    # Add a brand-new post-upgrade live P1 item -> MUST keep P1 across restart and run ahead of P3!
    live_item = dict(
        gid="101", mid="LIVE1", at=now, uid="1024", name="u", reply="", kind="forward",
        nodes=[dict(speaker="u1", text="新鲜段子", images=[])], historical=False, incomplete=False,
    )
    pol = rt.v2.intake_policy("101")
    rt.cache.save(live_item, {}, lambda: True, collected=now, enqueue_intake=True, intake_model=pol["model"], config_version=pol["config_version"])
    live_id = rt.cache.list("101", query="LIVE1")[0][0]["id"]

    # Restart runtime -> migration MUST be idempotent and keep LIVE1 as P1!
    rt2 = RelayRuntime(app, clock=lambda: now)
    rt2.ai = ai
    with rt2.cache._db() as rc:
        live_row = rc.execute("SELECT priority_tier, source_kind FROM relay_evaluation_jobs WHERE item_id=?", (live_id,)).fetchone()
        h0_row = rc.execute("SELECT priority_tier, source_kind FROM relay_evaluation_jobs WHERE id='jh0'").fetchone()
    assert tuple(live_row) == (PRIORITY_LIVE, "live")
    assert tuple(h0_row) == (PRIORITY_HISTORY, "history")

    # First non-manual batch picks LIVE1 ahead of all 20 legacy history jobs!
    await rt2.v2.step_intake(seed=False)  # P0 manual m0
    await rt2.v2.step_intake(seed=False)  # P1 LIVE1
    assert ai.intake_calls[0]["ids"] == ["m0"]
    assert ai.intake_calls[1]["ids"] == [live_id]


# ---------- 19. Codex V2.1 Round-3 Concurrency Regressions ----------

async def test_v21_r3_p1_scene_a_consecutive_same_group_resume_keeps_marker(lab):
    """Scene A: During the first backfill scan (after seed finishes, before clearing marker),
    group 101 is paused -> captures item B -> resumes again.
    The first scan MUST NOT erase the second resume's backfill marker, so item B is scored
    on the next normal step_intake/worker pass without restart or duplicate scoring!
    """
    lab.add_source("101")
    lab.enable_v2(intake_batch_size=4, intake_coalesce_seconds=0, idle_poll_seconds=15)
    lab.rt.v2.startup_sync()

    # First pause -> item A -> resume
    lab.act("v2_settings", settings={"source_intake_models": {"101": "paused"}})
    id_a = lab.add_item("第一次暂停A", gid="101", enqueue=True)
    lab.act("v2_settings", settings={"source_intake_models": {}})

    # Inject a deterministic barrier right after seed_untracked_batch finishes for resume #1,
    # BEFORE _consume_persisted_backfill clears the marker!
    orig_seed = lab.rt.cache.seed_untracked_batch
    hook_state = {"done": False, "id_b": None}

    def wrapped_seed(*args, **kwargs):
        res = orig_seed(*args, **kwargs)
        if not hook_state["done"]:
            hook_state["done"] = True
            # While scan #1 is finishing (before marker clear), pause -> capture B -> resume #2!
            lab.act("v2_settings", settings={"source_intake_models": {"101": "paused"}})
            hook_state["id_b"] = lab.add_item("第二次暂停B", gid="101", enqueue=True)
            lab.act("v2_settings", settings={"source_intake_models": {}})
        return res

    lab.rt.cache.seed_untracked_batch = wrapped_seed
    try:
        with closing(lab.db.connect()) as c:
            from packages.core.relay_state import config as load_cfg
            cfg = load_cfg(c, lab.settings)
        lab.rt.v2._consume_persisted_backfill(cfg, lab.rt.v2._v2(cfg))
    finally:
        lab.rt.cache.seed_untracked_batch = orig_seed

    id_b = hook_state["id_b"]
    assert id_b is not None
    # Drain remaining normal intake turns (no restart, no manual action!).
    for _ in range(4):
        await lab.rt.v2.step_intake(seed=False)

    called_ids = [i for c in lab.ai.intake_calls for i in c["ids"]]
    assert id_a in called_ids
    assert id_b in called_ids, "Scene A: second resume backfill marker was lost!"
    assert called_ids.count(id_a) == 1
    assert called_ids.count(id_b) == 1
    assert lab.rt.db.get_state("relay_backfill_v2", lab.rt.key, {}) in ({}, [], None)


async def test_v21_r3_p1_scene_b_capture_policy_read_before_resume_and_save(lab, monkeypatch):
    """Scene B: RelayCapture.capture() reads intake_policy() while group 101 is paused;
    BEFORE cache.save() commits, group 101 resumes and completes backfill scan;
    THEN cache.save() commits the item.
    The item MUST still be discovered and scored by subsequent normal worker passes,
    without restart, duplicate scoring, consent bypass, or historical auto-send!
    """
    import packages.core.relay_capture as rc_mod

    lab.add_source("101")
    lab.enable_v2(intake_batch_size=4, intake_coalesce_seconds=0, idle_poll_seconds=15)
    lab.add_rule(outbound_model="local", delay=60)
    lab.rt.v2.startup_sync()

    # Pause source 101 before capture reads policy.
    lab.act("v2_settings", settings={"source_intake_models": {"101": "paused"}})

    orig_stage_io = rc_mod._stage_io
    injected = {"done": False}

    async def delayed_stage_io(fn, *args, **kwargs):
        if fn == lab.rt.cache.save and not injected["done"]:
            injected["done"] = True
            # Resume source 101 AND run complete backfill scan BEFORE save() commits!
            lab.act("v2_settings", settings={"source_intake_models": {}})
            await lab.rt.v2.step_intake(seed=False)
        return await orig_stage_io(fn, *args, **kwargs)

    monkeypatch.setattr(rc_mod, "_stage_io", delayed_stage_io)

    # Real RelayCapture.capture() call with a historical forward message (must score, must NOT auto-send!).
    msg_row = dict(
        message_type="group",
        group_id=101,
        self_id=800,
        message_id="778899",
        time=int(lab.now),
        user_id=1024,
        sender={"user_id": 1024, "card": "群友", "nickname": "群友"},
        message=[{"type": "text", "data": {"text": "笑死我了"}}],
        reply=False,
    )

    class FakeMaterial:
        forward = True
        refs = []
        speakers = []
        nodes = [{"speaker": "u1", "text": "笑死我了", "images": []}]

        async def parse(self, *_a, **_kw):
            return None

        async def download(self, *_a, **_kw):
            return None

    monkeypatch.setattr(rc_mod, "_Material", lambda *_a, **_kw: FakeMaterial())
    monkeypatch.setattr(rc_mod, "_standalone", lambda *_a, **_kw: (msg_row["message"], False))

    outcome = await lab.rt.capture.capture(101, lab.rt.source(101)["rev"], msg_row, historical=True)
    assert outcome == "saved"
    assert injected["done"] is True
    saved_item = lab.rt.cache.list("101", query="778899")[0][0]
    saved_id = saved_item["id"]

    # Subsequent normal intake turns MUST discover and score saved_id once, without auto-send!
    for _ in range(4):
        await lab.rt.v2.step_intake(seed=False)
    await lab.rt.v2.step_outbound()
    await lab.rt.v2.step_delivery()

    called_ids = [i for c in lab.ai.intake_calls for i in c["ids"]]
    assert saved_id in called_ids, "Scene B: item committed after resume scan was never scored!"
    assert called_ids.count(saved_id) == 1
    assert lab.rt.cache.latest_assessment(saved_id, "intake")["status"] == "completed"
    # Historical item must NEVER enter Outbox!
    assert not lab.outbox()


def test_relay_rule_hourly_limit_relaxed_to_30_with_default_6(lab):
    lab.add_source("101")
    lab.enable_v2()
    # Default hourly limit remains 6 when omitted.
    cfg = lab.db.get_state("relay", lab.rt.key)
    cfg["blind"] = dict(model="qwen")
    lab.db.set_state("relay", lab.rt.key, cfg)
    lab.act("rule", rule=dict(
        name="默认规则", sources=["101"], targets=["202"], model="qwen", lane="fun",
        rev=0, threshold=75, delay=60, enabled=True, gpt_images=False,
    ))
    default_rule = lab.rt.view()["rules"][-1]
    assert default_rule["hourly"] == 6

    # Relaxed ceiling accepts up to 30 batches/hour.
    lab.act("rule", rule={**default_rule, "hourly": 30})
    updated = [r for r in lab.rt.view()["rules"] if r["id"] == default_rule["id"]][0]
    assert updated["hourly"] == 30

    # Values above 30 are still rejected cleanly.
    from packages.core.profile_memory import ProfileError
    with pytest.raises(ProfileError):
        lab.act("rule", rule={**updated, "hourly": 31})


# ---------- 20. Reaction sticker auto-archive (model testing only) ----------

async def test_reaction_stickers_auto_archived_hidden_from_library_and_kept_for_testing(lab):
    from packages.core.profile_memory import ProfileError

    lab.add_source("101")
    lab.enable_v2(intake_batch_size=4, intake_coalesce_seconds=0)
    lab.add_rule(outbound_model="local", delay=60)
    lab.now += 10

    sticker_id = lab.add_item("", kind="image", img_count=1, age=0)
    good_id = lab.add_item("搞笑段子", kind="forward", age=0)

    # Pre-existing V1 reaction sticker (to verify idempotent migration archival).
    old_sticker = lab.add_item("", kind="image", img_count=1, age=300, enqueue=False)
    lab.rt.cache.save_review(
        lab.rt.cache.get(old_sticker),
        {"score": 10, "category": "反应表情", "reason": "表情包", "at": lab.now - 300, "views": 1, "status": "scored"},
        lambda: True,
    )
    # Pre-existing sticker corrected by owner to 抽象梗图 MUST NOT be archived!
    corrected_id = lab.add_item("", kind="image", img_count=1, age=300, enqueue=False)
    lab.rt.cache.save_review(
        lab.rt.cache.get(corrected_id),
        {"score": 15, "category": "反应表情", "reason": "表情包", "at": lab.now - 300, "views": 1, "status": "scored"},
        lambda: True,
    )
    lab.act("feedback", item_id=corrected_id, signal="wrong_category", corrected_category="抽象梗图")

    # Startup sync archives old_sticker ONLY (not corrected_id).
    lab.rt.v2.startup_sync()
    assert lab.rt.cache.get(old_sticker)["archived"] is True
    assert lab.rt.cache.get(corrected_id)["archived"] is False
    # Idempotent: second call archives 0.
    assert lab.rt.cache.archive_existing_reaction_stickers() == 0

    # Mock intake: classify sticker_id as 反应表情, good_id as 聊天截图.
    async def handler(model, rows, allowed, **kw):
        out = {}
        for r in rows:
            if r["id"] == sticker_id:
                out[r["id"]] = dict(
                    stage="intake", model=model, model_version="qwen-mock",
                    prompt_version=PROMPT_VERSION, category="反应表情",
                    primary_category="表情", description="笑哭表情包",
                    humor_score=12, art_score=5, quality_score=80, score=12,
                    context_required=False, context_reason="", tags=["表情"],
                    reason="单纯反应表情", confidence=0.95, status="completed", views=1, at=lab.now,
                )
            else:
                out[r["id"]] = dict(
                    stage="intake", model=model, model_version="qwen-mock",
                    prompt_version=PROMPT_VERSION, category="聊天截图",
                    primary_category="聊天记录", description="反转段子",
                    humor_score=85, art_score=5, quality_score=85, score=85,
                    context_required=False, context_reason="", tags=["梗"],
                    reason="好笑", confidence=0.9, status="completed", views=1, at=lab.now,
                )
        return out, {}, dict(ms=10.0, input_tokens=1, output_tokens=1, views=len(rows), model_version="qwen-mock")

    lab.ai.intake_handler = handler
    assert await lab.rt.v2.step_intake(seed=False)
    lab.now += 65
    await lab.rt.v2.step_outbound()
    await lab.rt.v2.step_delivery()

    # sticker_id MUST be auto-archived, excluded from normal library, visible in archived_only!
    assert lab.rt.cache.get(sticker_id)["archived"] is True
    assert lab.rt.cache.get(sticker_id)["archive_reason"] == "reaction"
    normal_ids = {i["id"] for i in lab.rt.items()["items"]}
    archived_ids = {i["id"] for i in lab.rt.items(archived_only=True)["items"]}
    assert good_id in normal_ids
    assert corrected_id in normal_ids
    assert sticker_id not in normal_ids
    assert old_sticker not in normal_ids
    assert {sticker_id, old_sticker} <= archived_ids

    # Only good_id entered Outbox; stickers NEVER enter Outbox or preview!
    assert len(lab.outbox()) == 1
    with pytest.raises(ProfileError):
        lab.act("preview", ids=[sticker_id], targets=["202"])

    # Archived stickers survive 72h TTL prune AND remain rescorable for model testing!
    lab.now += 73 * 3600
    lab.rt.cache.prune()
    assert lab.rt.cache.get(sticker_id) is not None
    assert lab.rt.cache.get(good_id) is None
    res = lab.act("rescore", ids=[sticker_id], stage="intake", model="qwen")
    assert res["queued"] == 1
    assert sticker_id in {i["id"] for i in lab.rt.items(archived_only=True)["items"]}
    # Running manual rescore updates score WITHOUT auto-sending!
    lab.ai.intake_handler = None
    assert await lab.rt.v2.step_intake(seed=False)
    assert len(lab.outbox()) == 1


# ---------- 21. Catch-up send for unsent threshold-passing library items ----------

async def test_catchup_preview_60s_interval_hourly_cap_and_cancel(lab):
    lab.add_source("101")
    lab.enable_v2()
    rule = lab.add_rule(targets=["202"], outbound_model="local", hourly=2, delay=60)
    lab.now += 10

    def seed_scored(text, score, *, category="聊天截图", historical=False, archived=False, excluded=False):
        iid = lab.add_item(text, kind="forward", historical=historical, age=0, enqueue=False)
        lab.rt.cache.save_assessment(
            iid, "101",
            {
                "stage": "intake", "model": "qwen", "prompt_version": PROMPT_VERSION,
                "category": category, "primary_category": "表情" if category == "反应表情" else "聊天记录",
                "description": text, "humor_score": score, "art_score": 5, "quality_score": 85,
                "score": score, "context_required": False, "context_reason": "", "tags": ["梗"],
                "reason": "ok", "confidence": 0.9, "status": "completed",
            },
        )
        if archived:
            lab.rt.cache.archive_reaction_item(iid)
        if excluded:
            lab.rt.cache.exclude(iid, True)
        return iid

    id_top = seed_scored("高分历史1", 92, historical=True)
    id_mid = seed_scored("高分实时2", 85, historical=False)
    id_3rd = seed_scored("高分第三3", 78, historical=True)
    seed_scored("低分跳过", 60)
    seed_scored("表情包跳过", 15, category="反应表情", archived=True)
    seed_scored("人工排除跳过", 95, excluded=True)

    prev = lab.rt.catchup_preview(rule["id"], "202")
    assert prev["count"] == 3
    assert prev["sample_ids"] == [id_top, id_mid, id_3rd]
    assert prev["interval_seconds"] == 60
    assert prev["hourly"] == 2
    assert prev["skipped"]["below_threshold"] == 1
    assert prev["skipped"]["excluded_or_stopped"] == 1

    # Start catch-up (explicitly confirmed).
    res = lab.act("catchup_start", rule_id=rule["id"], rule_rev=rule["rev"], target="202")
    assert res["queued"] == 3

    # First item dispatches immediately.
    assert await lab.rt.v2.step_catchup() is True
    assert len(lab.outbox()) == 1

    # At +30s: MUST wait (60s spacing enforced!).
    lab.now += 30
    assert await lab.rt.v2.step_catchup() is False
    assert len(lab.outbox()) == 1

    # At +60s: second item dispatches!
    lab.now += 31
    assert await lab.rt.v2.step_catchup() is True
    assert len(lab.outbox()) == 2

    # At +120s: third item hits hourly=2 cap and waits!
    lab.now += 61
    assert await lab.rt.v2.step_catchup() is False
    assert len(lab.outbox()) == 2
    st = lab.rt.db.get_state("relay_catchup_v2", lab.rt.key)["202"]
    assert st["active"] is True and len(st["queue"]) == 1
    assert "每小时上限" in st["last_message"]

    # After rolling 1h window opens: third item dispatches & job completes!
    lab.now += 3600
    assert await lab.rt.v2.step_catchup() is True
    assert len(lab.outbox()) == 3
    st = lab.rt.db.get_state("relay_catchup_v2", lab.rt.key)["202"]
    assert st["active"] is False and st["sent_count"] == 3

    # Calling preview again now shows 0 unsent eligible items (all 3 already sent/pending).
    assert lab.rt.catchup_preview(rule["id"], "202")["count"] == 0

    # Cancel cleans remaining queue without touching already-queued outbox rows.
    id_4th = seed_scored("新增高分4", 88, historical=True)
    lab.act("catchup_start", rule_id=rule["id"], rule_rev=rule["rev"], target="202")
    lab.act("catchup_cancel", target="202")
    st2 = lab.rt.db.get_state("relay_catchup_v2", lab.rt.key)["202"]
    assert st2["active"] is False and st2["queue"] == []
    assert id_4th
    assert len(lab.outbox()) == 3


