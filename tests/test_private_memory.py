"""Owner memory, projects and private auxiliary tests. All conversations are synthetic."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest
from pydantic import SecretStr

from apps.qqbot.router import Request
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_memory_store import GroupMemoryStore
from packages.core.hybrid import AuxiliaryModelRouter, Revoked, UnsafePayload
from packages.core.private_hybrid import clean
from packages.core.private_memory import PrivateMemory
from packages.core.profile_memory import ProfileError
from packages.core.semantic_memory import DIM, SemanticMemory

KEY = "synthetic-auxiliary-value"


def request(text, mid=123, uid=900, target=900, kind="private", reply=None):
    return Request(800, uid, kind, target, text, message_id=mid, reply_message_id=reply)


class FakeSemantic:
    ready = True

    async def _encode(self, texts, budget):
        result = np.zeros((len(texts), DIM), dtype="<f4")
        result[:, 0] = 1
        return result


@pytest.fixture
def pm(tmp_path):
    s = Settings(_env_file=None, bot_qq=800, owner_qq=900, allowed_groups="101", data_dir=tmp_path)
    s.hybrid_enabled = True
    s.local_llm_model = "Qwen-test"
    s.local_llm_base_url = "https://aux.example/v1"
    s.local_llm_api_key = SecretStr(KEY)
    db = Database(s.database_path)
    now = [2_000_000_000.0]
    requests = []
    outputs = []

    async def handler(req):
        requests.append(json.loads(req.content))
        result = outputs.pop(0)
        if isinstance(result, httpx.Response):
            return result
        if callable(result):
            result = await result()
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": result}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 24, "completion_tokens": 2},
            },
        )

    hybrid = AuxiliaryModelRouter(s, db, transport=httpx.MockTransport(handler))
    llm = SimpleNamespace(configured=True, complete=AsyncMock(return_value='{"kind":"skip"}'))
    memory = PrivateMemory(s, db, FakeSemantic(), hybrid, llm, clock=lambda: now[0])
    return SimpleNamespace(
        s=s, db=db, now=now, requests=requests, outputs=outputs, hybrid=hybrid, m=memory, llm=llm
    )


def rows(pm, table):
    with closing(pm.db.connect()) as c:
        return [dict(r) for r in c.execute("SELECT * FROM " + table)]


async def learn(pm, text, mid, reply):
    pm.llm.complete.return_value = json.dumps(reply, ensure_ascii=False)
    req = request(text, mid=mid)
    ctx = await pm.m.prepare(req)
    pm.m.confirmed(req, ctx)
    await pm.m.tick()


@pytest.mark.parametrize(
    "params",
    [
        dict(kind="group", target=101),
        dict(uid=201, target=201),
        dict(uid=900, target=201),
        dict(uid=201, target=900),
    ],
)
async def test_only_owner_private(pm, params):
    req = request("记住我喜欢攀岩", **params)
    assert await pm.m.handle(req) is None
    assert await pm.m.prepare(req) == {}
    assert pm.m.project_id(req) is None
    pm.m.confirmed(req, {"scope": "800:private:900", "epoch": 0})
    assert not pm.m.view()["items"]
    assert not pm.requests and not pm.llm.complete.called


async def test_switching_owner_never_shares_preferences(pm):
    await pm.m.handle(request("记住我喜欢滑雪"))
    assert len(pm.m.view()["items"]) == 1
    ctx = await pm.m.prepare(request("滑雪"))
    assert ctx["hits"]
    pm.s.owner_qq = 910
    assert not pm.m.valid(ctx)
    with pytest.raises(ProfileError):
        pm.m.view()
    other = PrivateMemory(pm.s, pm.db)
    assert other.view()["items"] == []
    assert await other.prepare(request("滑雪")) == {}


@pytest.mark.parametrize(
    "secret",
    [
        "token=secret",
        "api_key=sample",
        "Cookie: v=synthetic",
        "密码是hello",
        "校验码 114514",
        "代码 https://shared.example/a?signature=s1",
        "Bearer token-synthetic",
        "To sign in use code 113355",
        "ＡＰＩ＿ＫＥＹ：abc",
        "Authorization: foo",
        "口令 abc",
        KEY,
    ],
)
async def test_secrets_dropped_before_queue_or_fallback(pm, secret):
    pm.m.configure({"private_qwen": True})
    t = "我喜欢Python" + secret
    assert "无法保存" in await pm.m.handle(request("记住" + t, 1))
    ask = request(t, 2)
    pm.m.confirmed(ask, await pm.m.prepare(ask))
    assert not pm.m.view()["learning_queue"]
    with pytest.raises(UnsafePayload):
        await pm.m.aux.complete("mail", "归类", "无关文字 " * 900 + secret)
    assert not pm.m.view()["total"] and not pm.requests and not pm.llm.complete.called


async def test_owner_memory_revision_history_delete_and_cascade(pm):
    add = request("请帮我记住我的设备是华硕笔记本", mid=2)
    assert "已记住" in await pm.m.handle(add)
    assert "已处理" in await pm.m.handle(add)
    await pm.m.refresh()
    assert pm.m.view()["items"][0]["indexed"]
    ctx = await pm.m.prepare(request("我的设备是什么？"))
    assert "华硕" in ctx["text"]
    q = request("我的设备呢", mid=4)
    pm.m.confirmed(q, ctx)
    pm.m.confirmed(q, ctx)
    assert pm.m.view()["items"][0]["hits"] == 1
    assert "已更正" in await pm.m.handle(request("纠正记忆 #1 为我现在用联想笔记本", 5))
    assert "华硕" in pm.m.history(1)[0]["text"]
    assert not pm.m.valid(ctx)
    assert rows(pm, "private_vectors") == []
    with pytest.raises(ProfileError):
        pm.m.record("forget", item=1, version=1)
    assert "华硕" not in (await pm.m.prepare(request("我的设备呢", 6)))["text"]
    assert "已忘记" in await pm.m.handle(request("忘记记忆 #1", 7))
    assert not rows(pm, "private_revisions")
    pm.m.confirmed(request("我喜欢联想笔记本", 8), ctx)
    assert not pm.m.view()["total"] and not pm.m.view()["learning_queue"]
    assert "已处理" in await pm.m.handle(add)
    assert not pm.m.view()["total"]


async def test_automatic_needs_two_distinct_direct_sources_and_cannot_undo_edit(pm):
    phrase = {"kind": "semantic", "text": "我喜欢纯文字报告"}
    await learn(pm, "我喜欢纯文字报告，尤其英文", 1, phrase)
    first = pm.m.view()["items"][0]
    assert (first["status"], first["evidence"]) == ("candidate", 1)
    assert not (await pm.m.prepare(request("喜欢纯文字报告")))["text"]
    await learn(pm, "我喜欢纯文字报告，尤其英文", 2, phrase)
    assert pm.m.view()["items"][0]["status"] == "candidate"
    await learn(pm, "一直以来我喜欢纯文字报告，不要图表", 3, phrase)
    active = pm.m.view()["items"][0]
    assert (active["status"], active["evidence"]) == ("active", 2)
    assert "纯文字" in (await pm.m.prepare(request("喜欢什么报告")))["text"]
    pm.m.record("edit", item=active["id"], version=active["version"], text="我更喜欢图文报告")
    await learn(pm, "我喜欢纯文字报告，早上看", 4, phrase)
    await learn(pm, "有时我喜欢纯文字报告", 5, phrase)
    assert [r["text"] for r in pm.m.view()["items"]] == ["我更喜欢图文报告"]
    assert not pm.requests


async def test_private_learning_accepts_only_exact_owner_evidence(pm):
    await learn(pm, "我喜欢看科学纪录片", 1, {"kind": "semantic", "text": "我喜欢看动画片"})
    assert not pm.m.view()["total"]
    assert pm.m.view()["learning_queue"] == 1
    pm.m.configure({"learning": False})
    assert pm.m.view()["learning_queue"] == 0
    pm.m.configure({"learning": True})
    for i, text in enumerate(
        [
            "我喜欢的是什么？",
            "#提醒我今天交作业",
            "今天我喜欢蓝色",
            "引用 我喜欢大模型",
            "任务报告 我喜欢显卡",
        ]
    ):
        q = request(text, i + 3)
        pm.m.confirmed(q, await pm.m.prepare(q))
    assert not rows(pm, "private_work")


async def test_project_confirmation_scope_followups_merge_archive_delete(pm):
    memory = pm.m
    assert "草稿" in await memory.handle(request("新建项目 桌面主机"))
    draft = memory.view()["projects"][0]
    assert draft["status"] == "pending"
    memory.project("confirm", project=draft["id"], version=draft["version"])
    a = draft["id"]
    b = memory.project("create", name="朋友电脑", keywords=["游戏本", "部署"])
    memory.project("edit", project=a, version=2, name="桌面主机", keywords=["大显存", "部署"])
    assert memory.project_id(request("部署怎么做")) is None
    assert memory.project_id(request("游戏本显卡呢")) == b
    assert memory.project_id(request("桌面主机部署")) == a
    m1 = memory.record("create", text="我的显卡 4090", project=a)
    memory.record("create", text="朋友显卡 4060", project=b)
    req = request("朋友电脑的显卡", 11)
    ctx = await memory.prepare(req)
    assert "4060" in ctx["text"] and "4090" not in ctx["text"]
    memory.confirmed(req, ctx)
    memory.report("task1", "主机更新已完成", a, receipt=812)
    assert memory.project_id(request("那换成4090呢", 12)) == b
    assert memory.project_id(request("那换成4090呢", 13, reply=812)) == a
    assert "待确认" in await memory.handle(request("记住部署顺序", 14))
    wait = next(x for x in memory.view()["items"] if x["status"] == "pending")
    assert (await memory.prepare(request("部署顺序", 15)))["hits"] == []
    memory.record("confirm", item=wait["id"], version=wait["version"], project=b)
    memory.project("archive", project=a, version=3)
    assert "4090" not in (await memory.prepare(request("显卡", 16)))["text"]
    memory.project("restore", project=a, version=4)
    memory.project("merge", project=a, version=5, target=b, confirmed=True)
    assert m1 in {r["id"] for r in memory.view(project=b)["items"]}
    assert memory.project_id(request("继续", reply=812)) == b
    memory.project("delete", project=b, version=1, confirmed=True)
    assert not memory.view()["total"] and not rows(pm, "private_receipts")


async def test_report_idempotence_and_forget(pm):
    epoch = pm.m.epoch()
    assert pm.m.report("unique", "重要设计决定", epoch=epoch) == pm.m.report(
        "unique", "不同的内容", receipt=[5, 6]
    )
    assert pm.m.view()["total"] == 1 and len(rows(pm, "private_receipts")) == 2
    assert "重要设计决定" in (await pm.m.prepare(request("继续", reply=6)))["text"]
    pm.m.forget_source("unique")
    assert not pm.m.report("unique", "重复的关键决定")
    assert not pm.m.report("another", "旧任务结束", epoch=epoch)
    assert not pm.m.view()["total"]
    pm.m.forget_source("future")
    assert not pm.m.report("future", "迟到的报告")


async def test_working_and_episode_expiry_and_clear(pm):
    active = pm.m.record("create", text="永久记住", kind="episode")
    pm.m.record("create", text="临时记住", kind="working")
    pm.m.report("task3", "报告摘要")
    await pm.m.refresh()
    assert len(rows(pm, "private_vectors")) == 3
    pm.now[0] += 86400
    assert pm.m.view()["total"] == 2
    await pm.m.tick()
    assert len(rows(pm, "private_vectors")) == 2
    pm.now[0] += 179 * 86400
    await pm.m.tick()
    assert [r["id"] for r in pm.m.view()["items"]] == [active]
    pm.m.record("clear", version=pm.m.epoch(), confirmed=True)
    assert not rows(pm, "private_vectors")


async def test_no_leak_across_private_group_indexes_and_bounded_recall(pm):
    group = GroupMemoryStore(pm.s, pm.db, clock=lambda: pm.now[0])
    group.upsert_memories(101, [{"topic": "区分测试", "summary": "群组信息"}])
    for i in range(8):
        pm.m.record("create", text=f"区分测试私人内容第{i}条")
    assert await pm.m.refresh() == 8
    assert not group.search(101, "私人内容")
    ctx = await pm.m.prepare(request("区分测试呢"))
    assert "群组信息" not in ctx["text"] and "私人内容" in ctx["text"]
    assert len(ctx["hits"]) == 5


async def test_no_stale_embeddings_after_forgetting(pm):
    pm.m.record("create", text="已删除的个人习惯")
    began, finish = asyncio.Event(), asyncio.Event()

    async def delayed(texts, budget):
        began.set()
        await finish.wait()
        return await FakeSemantic()._encode(texts, budget)

    pm.m.semantic._encode = delayed
    task = asyncio.create_task(pm.m.refresh())
    await asyncio.wait_for(began.wait(), 2)
    pm.m.record("forget", item=1, version=1)
    finish.set()
    assert await task == 0
    assert not rows(pm, "private_vectors")


async def test_learning_cancellation_in_flight(pm):
    req = request("我喜欢清淡的饮食")
    pm.m.confirmed(req, await pm.m.prepare(req))

    async def interrupted(messages, **kw):
        pm.m.record("clear", version=pm.m.epoch(), confirmed=True)
        return '{"kind":"semantic","text":"我喜欢清淡的饮食"}'

    pm.llm.complete.side_effect = interrupted
    await pm.m.tick()
    assert not pm.m.view()["total"] and not pm.m.view()["learning_queue"]


@pytest.mark.parametrize("task", ["memory", "page", "monitor", "meeting", "mail"])
async def test_private_auxiliary_no_group_authorizations(pm, task):
    pm.llm.complete.return_value = "原模型"
    assert await pm.m.aux.complete(task, "摘要", "项目报告") == "原模型"
    assert not pm.requests
    pm.m.configure({"private_qwen": True})
    pm.outputs.append("可用结果")
    assert (
        await pm.m.aux.complete(task, "摘要", "项目报告 联系人person@example.com QQ 123456789，2026-12-31")
        == "可用结果"
    )
    sent = json.dumps(pm.requests[-1], ensure_ascii=False)
    assert "项目报告" in sent and "example.com" not in sent and "123456789" not in sent
    assert "2026年12月31日" in sent
    assert pm.hybrid.store.ticket(101, "judge") is None
    pm.m.configure({"qwen_" + task: False})
    assert await pm.m.aux.complete(task, "摘要", "项目报告") == "原模型"
    assert len(pm.requests) == 1
    await pm.hybrid.close()


async def test_competes_with_existing_qwen_slot_and_never_falls_back_on_revocation(pm):
    pm.m.configure({"private_qwen": True})
    locked, finish = asyncio.Event(), asyncio.Event()

    async def returning():
        locked.set()
        await finish.wait()
        return "不应返回"

    pm.outputs.append(returning)
    task = asyncio.create_task(pm.m.aux.complete("monitor", "分类", "项目资料"))
    await asyncio.wait_for(locked.wait(), 2)
    assert pm.hybrid._bypass("judge") == "busy"
    pm.m.configure({"private_qwen": False})
    finish.set()
    with pytest.raises(Revoked):
        await task
    assert not pm.llm.complete.called and pm.hybrid.active == 0
    await pm.hybrid.close()


async def test_unavailable_qwen_uses_only_sanitized_original_and_rechecks(pm):
    pm.m.configure({"private_qwen": True})
    pm.outputs.append(httpx.Response(530))

    async def original(text):
        assert "abc.com" not in text
        return "回退内容"

    assert await pm.m.aux.complete("page", "处理", "通知 sender@abc.com", original=original) == "回退内容"

    async def revoked(text):
        pm.m.configure({"private_qwen": False})
        return "不返回"

    pm.outputs.append(httpx.Response(500))
    with pytest.raises(Revoked):
        await pm.m.aux.complete("mail", "整理", "通知", original=revoked)
    await pm.hybrid.close()


@pytest.mark.skipif(not os.getenv("KURISU_VECTOR_DIR"), reason="requires pinned model")
async def test_real_private_bge_embedding(pm):
    sem = SemanticMemory(GroupMemoryStore(pm.s, pm.db), directory=Path(os.environ["KURISU_VECTOR_DIR"]))
    try:
        assert await sem.warmup()
        pm.m.semantic = sem
        pm.m.record("create", text="我的深度学习工作站配备了高端独立显卡")
        assert await pm.m.refresh() == 1
        assert len(rows(pm, "private_vectors")) == 1
        assert not rows(pm, "group_memory_vectors")
        ctx = await pm.m.prepare(request("我的工作站用的什么显卡"))
        assert ctx["hits"] == [(1, 1)]
    finally:
        sem.close()


def test_private_request_cleaner_drops_private_link_and_masks_email(pm):
    assert clean("https://api.example/?token=synthetic", pm.s) == ""
    assert "example.org" not in clean("QQ报告，发件人 me@example.org", pm.s)


@pytest.mark.parametrize(
    "code",
    ["短信验证 5678", "验证码 12345", "security code 9988", "otp: 13579", "来自APP的Authorization: hidden"],
)
def test_short_codes_need_marker_while_model_names_remain(pm, code):
    assert not clean(code, pm.s)
    assert clean("我的显卡是 4090", pm.s) == "我的显卡是 4090"


def test_stale_bulk_approval_cannot_erase_added_records(pm):
    pm.m.record("create", text="第一份内容")
    old = pm.m.view()["settings"]["epoch"]
    pm.m.record("create", text="后写入的内容")
    with pytest.raises(ProfileError):
        pm.m.record("clear", confirmed=True, version=old)
    assert pm.m.report("concurrent", "前一个并发任务结果", epoch=old)
    current = pm.m.epoch()
    pm.m.record("clear", version=current, confirmed=True)
    assert pm.m.report("gone", "不应出现", epoch=current) is None
    assert not pm.m.view()["items"]


def test_specific_project_not_confused_with_parent_name(pm):
    pm.m.project("create", name="Kurisu")
    target = pm.m.project("create", name="Kurisu Web")
    assert pm.m.project_id(request("Kurisu Web 怎么做")) == target
    assert pm.m.project_id(request("Kurisu 和 Kurisu Web 有哪些区别")) is None


@pytest.mark.parametrize("task", ["mail", "meeting"])
async def test_mail_revoked_before_fallback_denies_resend(pm, monkeypatch, task):
    from packages.core import mail_queue

    pm.m.configure({"private_qwen": True})
    allowed = [True]
    monkeypatch.setattr(mail_queue, "can_process", lambda: allowed[0])

    async def credential_swap():
        allowed[0] = False
        return ""

    pm.outputs.append(credential_swap)
    with pytest.raises(Revoked):
        await pm.m.aux.complete(task, "分类", "新通知")
    assert not pm.llm.complete.called
    pm.db.set_state("features", "personal_agent", False)
    with pytest.raises(Revoked):
        await pm.m.aux.complete("page", "分析", "内容")
    assert len(pm.requests) == 1
    await pm.hybrid.close()


def test_project_name_boundaries_do_not_guess_from_substring(pm):
    pm.m.project("create", name="Lab", keywords=["service"])
    assert pm.m.project_id(request("新版本 collab 怎么样")) == 0
    assert pm.m.project_id(request("microservices架构")) == 0
    assert pm.m.project_id(request("Lab如何部署")) == 1
