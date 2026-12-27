"""Private retrieval controls. No real content or calls to model providers."""

from contextlib import closing
import os

import pytest

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_memory_store import GroupMemoryStore
from packages.core.private_memory import PrivateMemory
from packages.core.private_documents import _semantic_matches
from packages.core.semantic_memory import SemanticMemory


def test_only_distinctive_soft_neighbors_are_admitted():
    assert _semantic_matches({}) == []
    assert _semantic_matches({1: 0.55, 2: 0.54}) == []
    assert _semantic_matches(dict(enumerate([0.54] * 50))) == []
    assert _semantic_matches(dict(enumerate([0.49] + [0.1] * 20))) == []
    assert _semantic_matches(dict(enumerate([0.59, 0.56, 0.55, 0.54] + [0.31] * 20))) == [0, 1, 2]
    assert _semantic_matches(dict(enumerate([0.79, 0.56, 0.55] + [0.31] * 20))) == [0]


async def test_lexical_fallback_preserves_exact_names_and_scopes(tmp_path):
    s = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900)
    mem = PrivateMemory(s, Database(s.database_path))
    library = mem.library
    first = mem.project("create", name="本机测试")
    other = mem.project("create", name="另一台")
    for project, body in [
        (first, "监控端口需要单独申请。"),
        (first, "深度学习训练配置表。"),
        (first, "深度采样与独立学习，训练任务配置。"),
        (other, "深度学习训练配置的参考数据。"),
    ]:
        library.add("资料.md", body.encode(), project=project)
        assert await library.tick()
    result = await library.search("深度学习训练配置", first)
    assert result[0]["body"] == "深度学习训练配置表。"
    assert all(row["project"] == first for row in result)
    assert not await library.search("资料里说参会需要带什么？", first)
    assert await library.search("需要", first)


IRRELEVANT = (
    "燕子一般冬天飞到哪儿？",
    "今天的天气预报是什么？",
    "哆啦A梦最喜欢吃啥？",
    "周末我应该去哪里游泳？",
    "红烧肉怎么做好吃？",
    "猫咪应该吃什么粮？",
    "如何提高英语听力？",
    "核聚变是怎么回事？",
    "如何使用银行卡做国际结算？",
    "天文学和物理学有什么关系？",
    "我的宠物狗上次洗澡是什么时候？",
    "乘坐游轮去日本的航班时间？",
    "在家做披萨的原料？",
    "哪家酒店周末订房有折扣？",
    "朝代更替最频繁是什么时候？",
    "印刷厂需要哪些纸张？",
    "保温杯保修期多长？",
    "别墅的建造成本是多少？",
    "电池续航可以达到多久？",
    "南极在什么位置？",
    "来的同学需要带什么？",
    "资料里说学校食堂在哪儿？",
    "今天的股票涨了吗",
    "外卖什么时候到？",
    "如何利用深度学习制作音乐？",
    "我喜欢哪支足球队？",
    "我上次去看了哪部电影？",
    "作者名字是什么？",
    "一加一等于几？",
    "怎么回事",
    "什么",
    "在吗",
    "怎么做",
    "帮我查一下情况",
)


@pytest.mark.skipif(
    not os.getenv("KURISU_VECTOR_DIR"), reason="Set KURISU_VECTOR_DIR to verified BGE weights"
)
async def test_unrelated_questions_abstain_with_real_embeddings(tmp_path):
    from scripts.eval_private_recall import CASES, DECOYS

    s = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900)
    db = Database(s.database_path)
    model = SemanticMemory(GroupMemoryStore(s, db))
    try:
        assert await model.warmup()
        mem = PrivateMemory(s, db, model)
        mistakes = []
        for n in range(3):
            project = mem.project("create", name=f"对照项目{n}")
            bodies = [prefix + "：" + answers[n] + "。" for prefix, answers, _ in CASES] + list(DECOYS)
            for i, body in enumerate(bodies):
                mem.library.add(f"资料-{i}.md", body.encode(), project=project)
                assert await mem.library.tick()
            with closing(db.connect()) as c:
                assert c.execute("SELECT count(*) FROM private_passages WHERE vector IS NOT NULL").fetchone()[
                    0
                ] == (n + 1) * len(bodies)
            for query in IRRELEVANT:
                result = await mem.library.search(query, project)
                if result:
                    mistakes.append((project, query, result[0]["body"]))
        print(f"unrelated queries={3 * len(IRRELEVANT)}, false matches={len(mistakes)}")
        assert not mistakes, mistakes
    finally:
        model.close()


# New topics and paraphrases written after fixing retrieval, kept out of tuning.
HOLDOUT = [
    ("团队新买的主力服务器选择了液冷散热方案。", "主机采用哪种方式降温？"),
    ("巡检机器人的日常充电地点设在实验楼西门。", "给巡逻机器人补电要去哪？"),
    ("参赛时只能用主办方指定的 Python 环境提交源程序。", "竞赛交代码必须用哪种语言？"),
    ("库房进出登记表按季度汇总交给财务室。", "出入库报表由哪个部门接收？"),
    ("校车早班发车点设在田径场旁的东侧车站。", "早上坐学校班车要去哪儿等？"),
    ("夜间值班期间由保卫处负责接听紧急电话。", "晚上遇到突发情况该打给哪个部门？"),
    ("租赁自行车的押金须在归还车辆后原路退回。", "还车后单车押金怎么退？"),
    ("图书馆自习室预约开放至每天晚上九点。", "想预订自习座位最晚几点？"),
    ("正式合同文件需加盖公司法务专用章。", "签合同要用哪个公章？"),
    ("参加研讨会需要在学校内部门户预先报名。", "学术讨论会的报名入口在哪？"),
    ("新建模型的推理采用低精度量化权重以降低显存占用。", "用什么技术减少推理时的显卡内存消耗？"),
    ("采访视频剪辑完成后应将成片发给宣传部审核。", "录制的访谈交给谁审片？"),
]


@pytest.mark.skipif(
    not os.getenv("KURISU_VECTOR_DIR"), reason="Set KURISU_VECTOR_DIR to verified BGE weights"
)
async def test_fresh_topics_with_real_embeddings(tmp_path):
    from scripts.eval_private_recall import DECOYS

    s = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900)
    db = Database(s.database_path)
    model = SemanticMemory(GroupMemoryStore(s, db))
    try:
        assert await model.warmup()
        mem = PrivateMemory(s, db, model)
        p = mem.project("create", name="独立校验")
        for i, d in enumerate(list(DECOYS) + [x[0] for x in HOLDOUT]):
            mem.library.add(f"资料-{i}.md", d.encode(), project=p)
            assert await mem.library.tick()
        for text, query in HOLDOUT:
            rows = await mem.library.search(query, p)
            assert len(rows) <= 5 and any(text == row["body"] for row in rows), query
    finally:
        model.close()
