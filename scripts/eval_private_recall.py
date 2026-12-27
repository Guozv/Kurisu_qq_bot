"""Offline project recall acceptance using only synthetic inputs and verified local BGE.

Run with KURISU_VECTOR_DIR=... python -m scripts.eval_private_recall
Each project gets the same topics and generic filenames, but different answers.
One relevant passage per query. The other projects' answers are never relevant.
"""

import asyncio
from contextlib import closing
from pathlib import Path
import random
from tempfile import TemporaryDirectory

import numpy as np

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_memory_store import GroupMemoryStore
from packages.core.private_memory import PrivateMemory
from packages.core.semantic_memory import DIM, MODEL, SemanticMemory

# The three independently written questions are distributed across projects.
# No question includes its answer, file name, document identifier or project name.
CASES = (
    (
        "图形训练节点配备的加速卡型号为",
        ("RTX 4090", "A100", "L40S"),
        ("跑模型的机器用的什么显卡？", "训练服务器装的是哪款 GPU？", "深度学习用的显卡叫什么？"),
    ),
    (
        "离线备份任务的执行频率为",
        ("每晚", "隔周周日", "每月末"),
        ("多久会做一次数据副本？", "多长时间跑一次备份？", "定期拷贝存档的周期是多久？"),
    ),
    (
        "模型评估阶段以这个指标衡量分类效果",
        ("宏平均精确率", "均衡准确率", "加权召回率"),
        ("用什么标准判断分类器好坏？", "验收预测质量看哪个分数？", "模型分类性能怎么打分？"),
    ),
    (
        "大版本正式发布前必须由这个岗位签字",
        ("交付经理", "架构师", "产品负责人"),
        ("上线审批要谁点头？", "产品发版找谁签核？", "新版本发布谁拍板？"),
    ),
    (
        "客户端请求失败后的最大重试次数是",
        ("两次", "四次", "六次"),
        ("接口没响应最多再尝试几回？", "调用出错会重发多少次？", "客户端连接失败的重试上限是多少？"),
    ),
    (
        "容器实例的内存配额限制为",
        ("十二吉字节", "十六吉字节", "八吉字节"),
        ("单个容器最多能吃多少 RAM？", "运行实例的内存上限是多少？", "容器可分配多大的运行内存？"),
    ),
    (
        "外地参会人员的住宿费用由以下机构承担",
        ("主办方", "旅行社", "学院"),
        ("出差开会的房费谁出？", "异地参会住酒店找哪方报销？", "参加会议的住宿钱算谁的？"),
    ),
    (
        "远程例会固定使用视频会议平台",
        ("飞书", "钉钉", "腾讯会议"),
        ("周会线上连线在哪开？", "我们平时开会要用哪个软件？", "远程开会用哪个应用？"),
    ),
    (
        "每轮用户访谈的原始录音保存期限为",
        ("七天", "三个月", "半年"),
        ("访谈音频多久后清理？", "用户调研录下的声音保留多长时间？", "采访录音何时删除？"),
    ),
    (
        "客户反馈的工单由以下团队首次受理",
        ("技术支持组", "客服组", "运维组"),
        ("收到客户投诉谁先跟进？", "哪个部门接手新来的用户工单？", "客户提问先分给哪个组？"),
    ),
    (
        "论文终稿须提交的文件格式为",
        ("PDF", "DOCX", "LaTeX 源文件"),
        ("交论文最终版要用什么格式？", "定稿上传时需要哪种文档类型？", "文章最后交什么格式的文件？"),
    ),
    (
        "实验室样品的低温存储位置是",
        ("西楼冷藏室", "中心库房", "北楼冰柜"),
        ("实验标本放哪里冷藏？", "样本保鲜存在哪儿？", "实验样品要送去哪儿冷冻？"),
    ),
    (
        "访客入园前需在此处领取临时通行证",
        ("南门岗亭", "服务大厅", "前台"),
        ("外来人员的门禁卡去哪拿？", "进园区找谁领访客证？", "来宾临时出入卡在哪儿办？"),
    ),
    (
        "批量导入的文本资料必须采用字符编码",
        ("UTF-8", "GBK", "UTF-16"),
        ("上传文本用哪种编码才不会乱码？", "批处理输入文件用什么字符集？", "导入一批文字前要转成哪种编码？"),
    ),
    (
        "应用程序日志默认写入的目录为",
        ("/srv/log", "/var/log/app", "/data/trace"),
        ("服务运行记录保存在哪个路径？", "系统报错日志一般去哪儿找？", "软件 log 文件在哪个文件夹？"),
    ),
    (
        "新成员领取开发环境权限时需要提交",
        ("培训证明", "导师推荐信", "入职审批表"),
        ("新人申请开发账号得交什么材料？", "开通开发环境要提供什么凭证？", "新同事申请开发权限要准备啥？"),
    ),
)
DECOYS = (
    "训练使用的显卡遇到故障，应提交维修工单。",
    "容器的 CPU 配额和磁盘空间根据峰值流量弹性调整。",
    "模型训练样本应去除重复数据后再做分类标注。",
    "会议材料在例会结束后备份到项目目录。",
    "服务部署失败后的回滚权限由值班主管批准。",
    "员工报销交通费时应保留车票。",
    "用户工单和访谈纪要的归档格式统一为纯文本。",
    "园区门禁记录和服务器访问日志仅安全部门可以查看。",
)


async def evaluate(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=900)
    db = Database(settings.database_path)
    model = SemanticMemory(GroupMemoryStore(settings, db))
    try:
        assert await model.warmup()
        memory = PrivateMemory(settings, db, model)
        library = memory.library
        cases = []
        rng = random.Random(426)
        for n, name in enumerate(("白杨", "青松", "红枫")):
            project = memory.project("create", name=name)
            records = [
                (prefix + "：" + answers[n] + "。", queries[n], answers[n])
                for prefix, answers, queries in CASES
            ]
            records.extend((body, None, None) for body in DECOYS)
            rng.shuffle(records)
            for i, (body, query, answer) in enumerate(records):
                doc = library.add(f"资料-{i}.md", body.encode(), project=project)
                if query:
                    assert query not in body and answer not in query
                    cases.append((project, query, doc["id"], answer))
                assert await library.tick()
        expected = 3 * (len(CASES) + len(DECOYS))
        with closing(db.connect()) as c:
            count = c.execute(
                """SELECT count(DISTINCT doc) FROM private_passages
                          WHERE model=? AND length(vector)=?""",
                (MODEL, 4 * DIM),
            ).fetchone()[0]
            assert count == expected
            corpus = [
                (r["doc"], r["project"], np.frombuffer(r["vector"], dtype="<f4"))
                for r in c.execute(
                    "SELECT p.doc,d.project,p.vector FROM private_passages p JOIN private_documents d ON p.doc=d.id"
                )
            ]
        # Exercise the normal hybrid search path and fail if query embedding fell back to keyword-only.
        encode = model._encode
        encoded = {}

        async def checked(texts, timeout):
            vec = await encode(texts, timeout)
            assert vec is not None and vec.shape == (len(texts), DIM)
            encoded.update(zip(texts, vec, strict=True))
            return vec

        model._encode = checked
        misses = []
        ranks = []
        for pid, query, target, answer in cases:
            result = await library.search(query, pid)
            assert len(result) <= 5
            assert all(row["project"] == pid for row in result)
            rank = next(
                (i for i, row in enumerate(result, 1) if row["id"] == target and answer in row["body"]), None
            )
            if rank is None:
                misses.append((pid, query))
                ranked = sorted(
                    ((float(encoded[query] @ v), doc) for doc, p, v in corpus if p == pid), reverse=True
                )
                i = next(i for i, r in enumerate(ranked) if r[1] == target)
                print(
                    f"miss project={pid} query={query} target cosine={ranked[i][0]:.3f} vector rank={i + 1}, hybrid returned={len(result)}"
                )
            ranks.append(rank)
        assert all(query in encoded for _, query, _, _ in cases)
        total = len(cases)
        print(
            f"{MODEL} docs={count}, top1={ranks.count(1)}/{total}, top5={total - len(misses)}/{total}, "
            "cross-project results=0"
        )
        assert total == 48 and (total - len(misses)) / total >= 0.90
    finally:
        model.close()


if __name__ == "__main__":
    with TemporaryDirectory(prefix="kurisu-recall-") as directory:
        asyncio.run(evaluate(Path(directory)))
