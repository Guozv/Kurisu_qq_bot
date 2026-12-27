"""Native scoring parity, fallback, and authorization boundaries of overlapping reads."""

from __future__ import annotations

import asyncio
import random
import sys
from collections import Counter
from types import SimpleNamespace

import pytest

from packages.core import term_engine
from packages.core.db import Database
from packages.core.group_memory_store import GroupMemoryStore, _terms
from packages.core.semantic_memory import SemanticMemory


def reference(docs, query, topic):
    q, t = _terms(query), _terms(topic)
    return [(len(_terms(s) & q), len(_terms(s) & t)) for s in docs]


def test_python_matches_existing_keywords():
    docs = ["", "双语 ABC 测试", "GPU:4090", "GPU-RTX+1.5", "中英文 Hello-World", "Kurisu 额外说明"]
    assert term_engine.overlaps(docs, "GPU-RTX+1.5 测试", "kurisu", mode="python") == reference(
        docs, "GPU-RTX+1.5 测试", "kurisu"
    )


@pytest.mark.parametrize("mode", ["auto", "rust", "python"])
def test_missing_native_module_is_safe(monkeypatch, mode):
    monkeypatch.setitem(sys.modules, "kurisu_terms", None)
    monkeypatch.setattr(term_engine, "QUALIFIED", True)
    assert term_engine.overlaps(["GPU"], "gpu", "", mode=mode) == [(1, 0)]


@pytest.mark.parametrize(
    "broken",
    [
        None,
        [],
        [(1, 0), (1, 0)],
        [(0, 0, 0)],
        [(1,)],
        [(True, 0)],
        [(1, False)],
        [(-1, 0)],
        [(2, 0)],
        [(0, 1)],
        [(1.0, 0)],
        [(float("inf"), 0)],
        {(1, 0): "bad"},
        RuntimeError(),
        ValueError(),
        OverflowError(),
        OSError(),
    ],
)
def test_rejects_bad_extension_result(monkeypatch, broken):
    def fake(*args):
        if isinstance(broken, Exception):
            raise broken
        return broken

    monkeypatch.setitem(sys.modules, "kurisu_terms", SimpleNamespace(overlaps=fake))
    assert term_engine.overlaps(["GPU"], "GPU", "", mode="rust") == [(1, 0)]


def test_automatic_engine_requires_successful_qualification(monkeypatch):
    calls = []

    def collect(*args):
        calls.append(args)
        return [(1, 0)]

    monkeypatch.setitem(sys.modules, "kurisu_terms", SimpleNamespace(overlaps=collect))
    monkeypatch.setenv("KURISU_TERMS", "auto")
    monkeypatch.setattr(term_engine, "QUALIFIED", False)
    term_engine.overlaps(["Python"], "Python", "")
    assert not calls
    monkeypatch.setattr(term_engine, "QUALIFIED", True)
    term_engine.overlaps(["Python"], "Python", "")
    assert len(calls) == 1


def test_real_rust_matches_python_for_unicode_and_random_terms(monkeypatch):
    native = pytest.importorskip("kurisu_terms")
    calls = []
    impl = native.overlaps

    def traced(*args):
        result = impl(*args)
        calls.append(result)
        return result

    monkeypatch.setattr(native, "overlaps", traced)
    alphabet = "一两三蓝莓派阿明采购安排模型 ＿_äßAＢＣKŊıİÅaZ9+-..@/\t\n\r\u3000\u00a0🤔。！\x1c\x1d\x1e\x1f"
    rng = random.Random(836)
    docs = ["Kurisu", "南京市\x1d武汉市", "Straße", "Full-Stack/C++ v1.3.2", "ＡＢ", "İß", "🤔", ""]
    docs.extend("".join(rng.choices(alphabet, k=rng.randrange(1, 120))) for _ in range(128))
    for q, t in [("kurisu", ""), ("南京市", "南京市 武汉市"), ("strasse", "ａｂ"), ("C++", "v1.3.2")] + [
        (rng.choice(docs), rng.choice(docs)) for _ in range(20)
    ]:
        expected = reference(docs, q, t)
        assert term_engine.overlaps(docs, q, t, mode="python") == expected
        assert term_engine.overlaps(docs, q, t, mode="rust") == expected
        # The actual extension must agree. A silent Python retry is not a native result.
        assert calls[-1] == expected
    assert len(calls) == 24


def scope(group=101):
    return SimpleNamespace(bot_id=800, kind="group", target_id=group)


@pytest.fixture
def semantic(tmp_path):
    settings = SimpleNamespace(bot_qq=800, owner_qq=900, group_ids=[101, 102])
    store = GroupMemoryStore(settings, Database(tmp_path / "test.db"))
    for gid, uid, card in [(101, 201, "4060"), (101, 202, "4090"), (102, 201, "5080")]:
        store.upsert_memories(
            gid,
            [
                {
                    "topic": "显卡型号",
                    "keywords": ["显卡"],
                    "summary": f"显卡为 {card}",
                    "category": "fact",
                    "subjects": [uid],
                    "speakers": [201, 202],
                    "evidence_speakers": [uid],
                }
            ],
        )
    sem = SemanticMemory(store, directory=tmp_path / "no-model")
    yield sem
    sem.close()


@pytest.mark.parametrize("mode", ["python", "rust"])
async def test_concurrent_identical_reads_never_cross_subject_or_group(semantic, mode, monkeypatch):
    monkeypatch.setenv("KURISU_TERMS", mode)
    load = semantic._load
    keys = []

    def observed(gid, query, topic, members, member_names):
        keys.append((gid, members, member_names))
        return load(gid, query, topic, members, member_names)

    monkeypatch.setattr(semantic, "_load", observed)

    async def recall(gid, uid):
        hits = []
        text = await semantic.recall(scope(gid), "我的显卡", member_ids=[uid], hits=hits)
        return text, hits

    first, same, second, other = await asyncio.gather(
        recall(101, 201), recall(101, 201), recall(101, 202), recall(102, 201)
    )
    assert "4060" in first[0] and "4090" not in first[0] and first == same
    assert "4090" in second[0] and "4060" not in second[0]
    assert "5080" in other[0] and "4060" not in other[0]
    assert Counter(keys) == Counter([(101, (201,), ()), (101, (202,), ()), (102, (201,), ())])
    assert not semantic._inflight
    assert semantic.store.delete_item(101, first[1][0][0])
    assert not (await recall(101, 201))[0]


async def test_ambiguity_from_new_member_names_is_not_cached(semantic):
    a, b = await asyncio.gather(
        semantic.recall(scope(), "阿明的显卡", member_ids=[203], member_names=[(201, "阿明")]),
        semantic.recall(scope(), "阿明的显卡", member_ids=[203], member_names=[(201, "阿明"), (202, "阿明")]),
    )
    assert "4060" in a and "4090" not in a and b == ""


@pytest.mark.parametrize("vectors", [False, True])
async def test_wave_matches_serial_for_separate_subjects_names_and_groups(semantic, monkeypatch, vectors):
    if vectors:
        np = pytest.importorskip("numpy")
        from packages.core.semantic_memory import DIM, MODEL

        # Equal similarity for all facts: identity checks must still remove
        # other members' facts, even for an exact vector match.
        embedding = np.zeros(DIM, dtype="<f4")
        embedding[0] = 1
        with semantic.store.db.transaction() as c:
            c.execute(
                "INSERT INTO group_memory_vectors(bot,gid,memory_id,model,version,vector) "
                "SELECT bot,gid,id,?,version,? FROM group_long_term_memories",
                (MODEL, embedding.tobytes()),
            )

        async def encode(texts, timeout):
            return np.stack([embedding] * len(texts))

        monkeypatch.setattr(semantic, "_encoder", object())
        monkeypatch.setattr(semantic, "_encode", encode)

    # Includes bystanders in speakers_json, a third-person mention, ambiguous
    # aliases, contradictory first-person text, a duplicate and another group.
    requests = [
        (101, "我的显卡", (201,), ()),
        (101, "我的显卡", (202,), ()),
        (101, "我的显卡", (203,), ()),
        (101, "显卡是什么", (203, 202), ()),
        (101, "阿明的显卡", (203,), ((201, "阿明"),)),
        (101, "阿明的显卡", (203,), ((201, "阿明"), (202, "阿明"))),
        (101, "我的显卡", (201, 202), ()),
        (101, "我的显卡", (201,), ()),
        (102, "我的显卡", (201,), ()),
    ]

    async def recall(gid, question, members, names):
        hits = []
        result = await semantic.recall(
            scope(gid), question, member_ids=members, member_names=names, topic="显卡配置", hits=hits
        )
        return result, hits

    serial = [await recall(*request) for request in requests]
    assert "4060" in serial[0][0] and "4090" not in serial[0][0]
    assert "4090" in serial[1][0] and "4060" not in serial[1][0]
    assert all(serial[i] == ("", []) for i in (2, 5, 6))
    assert serial[3] == serial[1]
    assert serial[4] == serial[7] == serial[0]
    assert "5080" in serial[8][0]

    calls = []
    original = semantic._batch_rows

    def collect(gid, keys):
        calls.append((gid, len(keys)))
        return original(gid, keys)

    monkeypatch.setattr(semantic, "_batch_rows", collect)
    parallel = await asyncio.gather(*(recall(*request) for request in requests))
    assert calls == [(101, 7)]
    assert parallel == serial
    assert not semantic._inflight and not semantic._shared_reads and not semantic._waves


@pytest.mark.parametrize("revoke", ["group", "item"])
async def test_wave_revalidates_earliest_result_before_returning_batch(semantic, monkeypatch, revoke):
    selected = []
    original = semantic._select

    def invalidate(gid, *args, **kwargs):
        text, hits = original(gid, *args, **kwargs)
        if hits and not selected:
            selected.append(hits[0])
            # Simulate an admin changing policy or deleting a record after
            # the first result has passed its own check. Remaining requests
            # are still being ranked, so the wave has not returned.
            if revoke == "group":
                semantic.store.db.set_state("access", "groups", [102])
            else:
                assert semantic.store.delete_item(gid, hits[0][0])
        return text, hits

    monkeypatch.setattr(semantic, "_select", invalidate)

    async def recall(uid, question):
        hits = []
        text = await semantic.recall(scope(), question, member_ids=[uid], hits=hits)
        return text, hits

    results = await asyncio.gather(
        *(recall(uid, q) for q in ("我的显卡", "我的显卡是什么") for uid in (201, 202))
    )
    assert selected
    assert all(selected[0] not in hits for _, hits in results)
    if revoke == "group":
        assert results == [("", [])] * 4
    else:
        assert results[0] == results[2] == ("", [])
        assert all("4090" in results[i][0] and results[i][1] for i in (1, 3))
    assert "5080" in await semantic.recall(scope(102), "我的显卡", member_ids=[201])
    assert not semantic._inflight and not semantic._shared_reads and not semantic._waves


async def test_wave_keeps_vectors_aligned_after_ambiguous_member_and_cancel(semantic, monkeypatch):
    np = pytest.importorskip("numpy")
    from packages.core.semantic_memory import DIM, MODEL

    docs = [("部署程序", "部署到南区机房"), ("户外活动", "周末一起爬山")]
    assert semantic.store.upsert_memories(
        101, [{"category": "event", "topic": t, "summary": s} for t, s in docs]
    ) == len(docs)
    coords = np.eye(2, DIM, dtype="<f4")
    with semantic.store.db.transaction() as c:
        for i, (topic, _) in enumerate(docs):
            c.execute(
                "INSERT INTO group_memory_vectors(bot,gid,memory_id,model,version,vector) "
                "SELECT bot,gid,id,?,version,? FROM group_long_term_memories WHERE topic=?",
                (MODEL, coords[i].tobytes(), topic),
            )

    started, resume = asyncio.Event(), asyncio.Event()
    questions = {"服务器在哪": 0, "他的配置": 0, "休假有啥": 1, "主机地址": 0, "出游计划": 1}

    async def encode(texts, timeout):
        started.set()
        await resume.wait()
        return np.stack([coords[questions[q]] for q in texts])

    monkeypatch.setattr(semantic, "_encoder", object())
    monkeypatch.setattr(semantic, "_encode", encode)
    tasks = [
        asyncio.create_task(semantic.recall(scope(), q, member_ids=[201 + i]))
        for i, q in enumerate(questions)
    ]
    await asyncio.wait_for(started.wait(), 1)
    tasks[0].cancel()
    resume.set()
    canceled, ambiguous, travel, machine, outing = await asyncio.gather(*tasks, return_exceptions=True)
    assert isinstance(canceled, asyncio.CancelledError)
    assert ambiguous == ""
    assert "爬山" in travel and "机房" not in travel and travel == outing
    assert "机房" in machine and "爬山" not in machine
    assert not semantic._inflight and not semantic._shared_reads and not semantic._waves
