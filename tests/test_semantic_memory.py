"""Offline, synthetic group-memory regressions and an opt-in real encoder benchmark."""
from __future__ import annotations

import asyncio
import os
import threading
import time
from contextlib import closing
from pathlib import Path
from statistics import quantiles
from types import SimpleNamespace

import numpy as np
import pytest

from packages.core.db import Database
from packages.core.group_memory_store import GroupMemoryStore
from packages.core.semantic_memory import DIM, SemanticMemory
from scripts.fetch_embeddings import install


def scope(gid=101, *, bot=800, kind="group"):
    return SimpleNamespace(bot_id=bot, kind=kind, target_id=gid)


class Encoder:
    def __init__(self):
        self.inputs = []

    def encode(self, texts):
        self.inputs.extend(texts)
        vectors = np.zeros((len(texts), DIM), dtype="<f4")
        vectors[:, 0] = 1
        return vectors


@pytest.fixture
def memory(tmp_path):
    cfg = SimpleNamespace(bot_qq=800, owner_qq=900, group_ids=[101, 102])
    store = GroupMemoryStore(cfg, Database(tmp_path / "test.db"))
    semantic = SemanticMemory(store, directory=tmp_path / "no-model")
    yield semantic
    semantic.close()


def vectors(memory):
    with closing(memory.store.db.connect()) as conn:
        return list(conn.execute("SELECT * FROM group_memory_vectors"))


def add(memory, topic="烧烤约定", summary="周六江边集合", gid=101, **kwargs):
    assert memory.store.upsert_memories(gid, [dict(topic=topic, summary=summary, **kwargs)]) == 1


async def test_privacy_scope_and_versioned_removal(memory):
    add(memory, summary="周六江边集合 QQ 123456789 https://example.com/?token=synthetic", speakers=[123456789])
    add(memory, gid=102, summary="隔壁群的独立话题")
    memory._encoder = encoder = Encoder()
    assert await memory.refresh() == 2
    assert await memory.refresh() == 0
    assert all("123456789" not in s and "synthetic" not in s for s in encoder.inputs)
    assert all(len(row["vector"]) == DIM * 4 for row in vectors(memory))
    hits = []
    result = await memory.recall(scope(), "烧烤", hits=hits)
    assert "江边" in result and "隔壁" not in result and "synthetic" not in result
    assert len(hits) == 1 and memory.valid(101, hits)
    assert not memory.valid(102, hits)
    inputs = encoder.inputs.copy()
    for invalid in (scope(kind="private"), scope(bot=801)):
        assert not await memory.recall(invalid, "烧烤")
    assert encoder.inputs == inputs
    add(memory, summary="补充带上帐篷")
    assert not memory.valid(101, hits)
    assert [r["gid"] for r in vectors(memory)] == [102]
    assert await memory.refresh() == 1
    memory.store.reset_member(101, 123456789)
    assert [r["gid"] for r in vectors(memory)] == [102]
    assert not await memory.recall(scope(), "烧烤")
    memory.store.db.set_state("access", "groups", [101])
    assert not vectors(memory)
    before = encoder.inputs.copy()
    assert not await memory.recall(scope(102), "烧烤")
    assert encoder.inputs == before
    assert not await memory.refresh(102)


@pytest.mark.parametrize("change", ["revoke", "reset", "revise"])
async def test_in_flight_embeddings_cannot_revive_records(memory, change):
    add(memory)
    started, proceed = threading.Event(), threading.Event()

    class Blocked(Encoder):
        def encode(self, texts):
            started.set()
            assert proceed.wait(3)
            return super().encode(texts)

    memory._encoder = Blocked()
    task = asyncio.create_task(memory.refresh())
    assert await asyncio.to_thread(started.wait, 2)
    if change == "reset":
        memory.store.reset_group(101)
    elif change == "revoke":
        memory.store.db.set_state("access", "groups", [])
    else:
        add(memory, summary="补充带上帐篷")
    proceed.set()
    assert not await task
    assert not vectors(memory)


async def test_fallback_eligibility_and_budget(memory):
    add(memory)
    add(memory, topic="烧烤报名", summary="尚未证实", conflict=True)
    add(memory, topic="烧烤场地", summary="已过期", expires_at=time.time() - 10)
    add(memory, topic="烧烤设备", summary="待定方案", speakers=[201])
    add(memory, topic="烧烤设备", summary="错误版本", conflict=True, speakers=[202])
    assert not await memory.warmup()
    hits = []
    prompt = await memory.recall(scope(), "烧烤", hits=hits)
    assert len(hits) == 2 and "待核对，存在分歧" in prompt and "待定方案" in prompt
    assert not any(word in prompt for word in ("尚未证实", "已过期", "错误版本"))
    assert not await memory.recall(scope(), "台风预报", topic="烧烤", member_ids=[201])
    for name in ("丙", "丁", "戊", "己"):
        add(memory, topic=f"烧烤{name}区", summary="烧烤安排" * 85)
    hits = []
    assert len(await memory.recall(scope(), "烧烤", hits=hits)) <= 600
    assert 1 <= len(hits) <= 3
    memory.store.db.set_state("features", "group_long_term_memory", False)
    assert not memory.valid(101, hits)
    assert not await memory.recall(scope(), "烧烤")


async def test_only_explicit_relations_and_current_model(memory):
    add(memory, topic="山顶露营", summary="山顶集合", speakers=[201], direct_participants=[201])
    add(memory, topic="山谷露营", summary="山谷集合", speakers=[201, 202], subjects=[202])
    memory._encoder = Encoder()
    assert await memory.refresh() == 2
    for uid, first in ((201, "山顶"), (202, "山谷")):
        text = await memory.recall(scope(), "露营", member_ids=[uid])
        assert text.index(first) == min(text.index("山顶"), text.index("山谷"))
    with memory.store.db.transaction() as conn:
        conn.execute("UPDATE group_memory_vectors SET model='retired'")
    assert not await memory.recall(scope(), "模拟近义词")
    assert await memory.refresh() == 2
    with memory.store.db.transaction() as conn:
        conn.execute("UPDATE group_memory_vectors SET vector=x'01'")
    assert not await memory.recall(scope(), "模拟近义词")
    assert "山顶" in await memory.recall(scope(), "露营")
    assert await memory.refresh() == 2
    memory.close()
    memory.close()


async def test_slow_encoder_does_not_block_fallback(memory):
    add(memory)

    class Slow(Encoder):
        def encode(self, texts):
            time.sleep(.6)
            return super().encode(texts)

    memory._encoder = Encoder()
    assert await memory.refresh() == 1
    memory._encoder = Slow()
    start = time.monotonic()
    assert "江边" in await memory.recall(scope(), "烧烤")
    assert time.monotonic() - start < .3


def test_offline_model_verification_rejects_changes(tmp_path):
    (tmp_path / "model_int8.onnx").write_bytes(b"not a model")
    with pytest.raises(ValueError, match="SHA-256"):
        install(tmp_path, check=True)


# Four independent utterances per labeled record, including paraphrases and short follow-ups.
LABELS = [
    ("周末烧烤", "江边集合，阿青负责带炉子", "烧烤在哪集合", "周末谁拿烤炉", "烤肉聚会的地点", "江边烧烤谁带设备"),
    ("羽毛球订场", "周二晚在城北体育馆打双打", "羽毛球哪天打", "周二双打在哪", "打羽毛球的场馆", "羽毛球场地预定情况"),
    ("读书会选书", "下期共读科幻小说《星海》", "读书会下期读啥", "科幻小说选的哪本", "大家共读什么书", "下个月的阅读书目"),
    ("咖啡豆团购", "集体购买浅烘焙埃塞豆，每人两包", "咖啡豆是哪产的", "团购每人分几包", "咖啡烘焙程度", "合买的豆子是什么"),
    ("摄影外拍", "日出前在东湖拍荷花，自带三脚架", "摄影外拍要带啥", "东湖拍照的时间", "拍荷花要准备什么", "去哪拍日出"),
    ("桌游规则", "狼人杀第一晚禁止自刀", "狼人杀开局规则", "桌游第一晚限制", "第一晚能自刀吗", "狼人杀有啥禁令"),
    ("滑雪租具", "雪场只提供雪板，护目镜要自备", "滑雪能租啥", "护目镜谁提供", "雪场有雪板吗", "滑雪装备清单"),
    ("火车改签", "去海边的高铁换到周日清晨", "高铁换到几点", "火车改签后的日期", "去海边的车次", "去海边周几出发"),
    ("社团徽章", "纪念章用蓝底配白色飞鸟图案", "社团徽章长啥样", "纪念章是什么底色", "白色飞鸟画在哪", "徽章图案设计"),
    ("面包配方", "全麦吐司用蜂蜜代替砂糖", "面包配方用啥糖", "吐司如何调甜", "全麦吐司加蜂蜜吗", "砂糖能换成什么"),
    ("流浪猫救助", "小橘已送去南街动物医院做绝育", "小橘送去哪了", "流浪猫救助进度", "猫咪绝育在哪家", "南街动物医院接了谁"),
    ("拼车安排", "自驾露营，老林车上还空两个座位", "拼车还有位置吗", "露营谁开车", "老林车上能坐几人", "自驾出游剩余座位"),
    ("音乐节门票", "学生票需要带校园卡入场", "音乐节怎么进场", "学生票要出示什么", "看演出要带校园卡吗", "音乐节入场凭证"),
    ("植物养护", "阳台薄荷隔天浇水，午后遮阴", "薄荷多久浇水", "阳台植物怎么养", "薄荷要晒太阳吗", "午后要给什么遮阴"),
    ("合唱排练", "周四去礼堂练习第二声部", "合唱去哪里排练", "第二声部在哪练", "礼堂周四安排", "哪天练合唱"),
    ("快递代收", "包裹放到小区西门的智能柜", "快递放在哪", "西门能拿包裹吗", "代收点在什么位置", "小区智能柜在哪边"),
    ("露天电影", "广场周六放映黑白喜剧片", "露天电影看什么", "广场放映日期", "黑白喜剧哪天播", "周六看电影去哪"),
    ("绘画比赛", "水彩作品月底前交给美术老师", "绘画比赛交给谁", "水彩画什么时候截止", "美术老师收哪些作品", "比赛可以交水彩吗"),
    ("电脑装机", "主机电源选七百瓦，显卡暂缓升级", "装机用多大电源", "显卡要升级吗", "电脑主机选了啥", "电源功率怎么定"),
    ("汉服游园", "古装巡游从城楼出发到荷塘结束", "汉服游园路线", "古装巡游在哪集合", "巡游到哪结束", "汉服活动起点"),
    ("陶艺课程", "拉坯课改在工作室二楼上", "陶艺课在哪里", "拉坯工作室几楼", "学做陶器的教室", "陶艺上课地点变了吗"),
    ("越野赛补给", "山路跑到第五公里有饮水站", "越野赛哪里补给", "跑几公里能喝水", "饮水站在什么位置", "山路跑步补水安排"),
    ("剧本杀预约", "悬疑本需要六名玩家同时到场", "剧本杀几个人玩", "悬疑本要几位玩家", "预约剧本杀的要求", "要几个人到场开本"),
    ("志愿者值班", "图书馆周三晚班由小蓝负责", "志愿者排班表", "周三谁值晚班", "图书馆值班的人", "小蓝哪天去图书馆"),
    ("天文观测", "本月流星雨在山顶用肉眼观看", "天文观测地点", "流星雨需要望远镜吗", "去山顶看星星", "怎么观看流星雨"),
]
NEGATIVES = [
    "现在几点了", "你好呀", "明天会下暴雨吗", "谁能解释光合作用", "新加坡汇率多少", "火星有几颗卫星",
    "今天吃了没", "帮我写个排序程序", "笑死我了", "最近有啥新闻", "洗衣机漏水怎么办", "地铁停运了吗",
    "苹果手机如何换电池", "我今年几岁", "推导一下勾股定理", "昨天股市怎么样", "有什么好听的歌",
    "联赛比分是多少", "有人在线吗", "帮我翻译成英语", "谁知道怎么修门锁", "中午吃什么好",
    "最近有新游戏吗", "周末有什么天气预警", "明天谁来开会", "帮我起个昵称", "晚上好啊",
    "无线网络断线了", "考研什么时候报名", "如何申请护照",
]


@pytest.mark.skipif(not os.getenv("KURISU_VECTOR_DIR"), reason="set KURISU_VECTOR_DIR to verified local weights")
async def test_real_encoder_500_memories(memory):
    memory.directory = Path(os.environ["KURISU_VECTOR_DIR"])
    assert await memory.warmup()
    groups = "松鼠 梅花 岩石 山羊 黄鹂 水杉 晨光 蓝鲸 小鹿 竹林 银杏 芦苇 松树 青松 白鹭 黑熊 黄鹤 蓝天 夕阳".split()
    tasks = ("采购文具 整理账单 检查消防栓 更新通讯录 维护打印机 清理仓库 核对发票 设计海报 收集问卷 窗帘更换 "
             "机房检修 整修道路 公告栏刷新 玻璃清洁 办公室搬迁 安排班车 统计出勤 回收纸箱 复印资料 填写年报 "
             "核对名单 文档归档 清洁白板 饮料采购 门禁登记").split()
    labels = [dict(topic=title, summary=summary) for title, summary, *_ in LABELS]
    extras = [dict(topic=f"{g}组{t}", summary=f"{g}小组已经完成{t}，记录交给组长。") for g in groups for t in tasks]
    # Bulk-load the fixed benchmark corpus independently of fuzzy event merging.
    with memory.store.db.transaction() as conn:
        now = memory.store.clock()
        for item in labels + extras:
            conn.execute(
                "INSERT INTO group_long_term_memories(bot,gid,topic,category,summary,start_at,end_at,created_at,updated_at) "
                "VALUES (800,101,?,'event',?,?,?,?,?)", (item["topic"], item["summary"], now, now, now, now)
            )
    assert await memory.refresh(101) == 500
    failures, false_positives, times = [], [], []
    for index, (_, _, *questions) in enumerate(LABELS, 1):
        for query in questions:
            hits = []
            start = time.perf_counter()
            await memory.recall(scope(), query, hits=hits)
            times.append(time.perf_counter() - start)
            if index not in [i for i, _ in hits]:
                failures.append(query)
    for query in NEGATIVES:
        if await memory.recall(scope(), query):
            false_positives.append(query)
    p95 = quantiles(times, n=20)[18]
    print(f"500 memories, Top3={len(times)-len(failures)}/{len(times)}, "
          f"false positives={len(false_positives)}/{len(NEGATIVES)}, p95={p95*1000:.1f}ms")
    assert len(times) >= 100 and len(failures) / len(times) <= .15, failures
    assert len(false_positives) / len(NEGATIVES) < .05, false_positives
    assert p95 < .300


async def test_future_activation_expiry_and_index_cleanup(memory):
    now = [2_000_000_000.]
    memory.store.clock = lambda: now[0]
    add(memory, start_at=now[0] + 60, expires_at=now[0] + 120)
    item = memory.store.list_items(101)["items"][0]
    hit = [(item["id"], item["version"])]
    assert not memory.valid(101, hit)
    assert not await memory.recall(scope(), "烧烤")
    memory._encoder = Encoder()
    assert not await memory.refresh() and not memory._encoder.inputs
    now[0] += 60
    batch = memory._missing(101)
    assert memory.valid(101, hit) and len(batch) == 1
    now[0] -= 1
    assert memory._save(batch, memory._encoder.encode([batch[0][-1]])) == 0
    now[0] += 1
    assert await memory.refresh() == 1
    assert "江边" in await memory.recall(scope(), "烧烤")
    now[0] -= 1
    assert not await memory.recall(scope(), "烧烤")
    assert not await memory.refresh() and not vectors(memory)
    now[0] += 1
    assert await memory.refresh() == 1
    now[0] += 60
    assert not memory.valid(101, hit)
    assert not await memory.recall(scope(), "烧烤")
    assert not await memory.refresh() and not vectors(memory)


async def test_duplicate_summaries_do_not_take_other_slots(memory):
    for name, summary in (("炊具", "阿红带锅"), ("路线", "在桥头集合"),
                          ("时间", "周六见。"), ("约定", "周六见")):
        add(memory, topic="烧烤" + name, summary=summary)
    hits = []
    text = await memory.recall(scope(), "烧烤", hits=hits)
    assert len(hits) == 3 and text.count("周六见") == 1
    assert "阿红带锅" in text and "在桥头集合" in text


@pytest.mark.parametrize("use_vectors", [False, True])
async def test_personal_fact_requires_one_unambiguous_subject(memory, use_vectors):
    # Same nickname, different cards. Both helped discuss the other person's equipment.
    memory.store.db.set_state("group_profiles", "101", {"enabled": True, "members": [
        {"user_id": 201, "nickname": "小明", "card": "小明甲", "aliases": ["松鼠"]},
        {"user_id": 202, "nickname": "小明", "aliases": ["云雀"]},
    ]})
    for uid, topic, card in ((201, "显卡配置", "4060"), (202, "显卡型号", "5070")):
        add(memory, topic=topic, summary=f"小明的显卡是 {card}", category="fact", speakers=[201, 202],
            subjects=[uid], evidence_speakers=[201, 202], direct_participants=[201, 202], speaker_names=["小明"])
    if use_vectors:
        memory._encoder = Encoder()
        assert await memory.refresh() == 2

    # Speaker membership, duplicate nicknames and even a perfect embedding are insufficient.
    for query in ("小明", "小明的显卡是什么", "他的显卡", "显卡是什么型号", "松鼠"):
        assert not await memory.recall(scope(), query, member_ids=[202])
    for query, ids, wanted, other in (
        ("我的显卡是哪张", [202], "5070", "4060"),
        ("我之前用的显卡", [201, 800], "4060", "5070"),
        ("小明的显卡", [202, 201], "4060", "5070"),
        ("他的显卡", [201, 202], "5070", "4060"),
        ("松鼠的显卡", [202], "4060", "5070"),
        ("帮我看看云雀的显卡", [201], "5070", "4060"),
    ):
        answer = await memory.recall(scope(), query, member_ids=ids)
        assert wanted in answer and other not in answer
    assert not await memory.recall(scope(), "显卡", member_ids=[203, 201, 202])
    assert not await memory.recall(scope(), "云雀的显卡", member_ids=[202, 201])
    assert not await memory.recall(scope(), "我的显卡", member_ids=[203])


async def test_recent_names_and_directory_do_not_bind_a_bystander(memory):
    add(memory, topic="显卡", summary="阿明确认自己使用 4060", category="fact",
        speakers=[201, 202], subjects=[201], evidence_speakers=[201], direct_participants=[201])
    memory.store.db.set_state("admin_workspace", "800:members:101", {"items": [{"id": "201", "name": "阿明"}]})
    assert "4060" in await memory.recall(scope(), "阿明的显卡", member_ids=[202])
    assert not await memory.recall(scope(), "阿明的显卡", member_ids=[202], member_names=[(202, "阿明")])
    assert not await memory.recall(scope(), "我的显卡是哪张", member_ids=[202])
    assert not await memory.recall(scope(), "我的显卡是哪张")
