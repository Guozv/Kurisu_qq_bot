"""Real GPT, synthetic owner turns, isolated fake tools. No QQ transport or production jobs."""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import replace
from datetime import datetime
from pathlib import Path
import tempfile
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from packages.core import agent_metrics, ai_egress
from packages.core.agent_registry import Turn, tools
from packages.core.agent_runtime import PROMPT, run_loop
from packages.core.chatgpt_llm import ChatGPTLLMClient
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.personas import private_system_prompt
from packages.core.reasoning_turn import ReasoningTurn

# label, required evidence, utterance. Labels are never included in model input.
SCENARIOS = (
    [
        ("timetable", "拓扑学", q)
        for q in (
            "我今天什么课",
            "今天还得去教室吗？",
            "我早八在哪儿上？看一下个人课表",
            "今天下一节在哪上？",
            "看看今天的课表",
            "我今儿有几节课？",
            "现在去教学楼还来得及吗，查我下一节课",
            "那明天呢",
            "今天的课里有没有体育？先查课表",
            "今天排的第一门是啥",
            "我今天有没有课呀",
            "用 HUB 看下这一天咋排的",
        )
    ]
    + [
        ("exam", "代数", q)
        for q in ("我什么时候考代数", "查一下我的考试安排", "期末考场出来了吗，查教务系统", "我考试在哪栋楼")
    ]
    + [
        ("grade", "89", q)
        for q in (
            "查我的成绩",
            "我的分析课考了多少分",
            "成绩单里有几门课？查一下 HUB",
            "HUB 上我这学期的分数出了吗",
        )
    ]
    + [
        ("credit", "5", q)
        for q in (
            "查我的学分",
            "HUB 的学分栏里分析课几分",
            "看下系统中课程对应的学分",
            "帮我打开个人学分列表",
        )
    ]
    + [
        ("notice", "校历", q)
        for q in ("最新教务通知是什么", "HUB 上的教学通知有更新吗", "帮我读一下教务系统的公告")
    ]
    + [
        ("list_ddl", "报告", q)
        for q in (
            "我有什么 DDL",
            "待办里有什么事情没弄完",
            "帮我翻翻我的私人提醒",
            "今晚有什么东西要交",
            "我有哪些待处理的截止日期",
        )
    ]
    + [
        ("list_agent_tasks", "追踪", q)
        for q in (
            "我的后台任务有哪些",
            "看看有哪些长期追踪在跑",
            "列出机器人的定时巡查任务",
            "帮我查当前的监控任务",
        )
    ]
    + [
        ("search_mail", "实验室", q)
        for q in (
            "搜 Gmail 里标题包含选课的邮件",
            "收件箱有没有关于选课的信",
            "帮我查邮箱的选课通知",
            "查 Gmail，主题是选课",
        )
    ]
    + [
        ("search_memory", "天文", q)
        for q in (
            "私人记忆里我有什么兴趣爱好",
            "检索一下你记下的我的兴趣",
            "翻一下私人资料，看看我平时喜欢什么",
        )
    ]
    + [
        ("list_files", "选课手册", q)
        for q in ("列出我最近上传的文件", "我的私人知识库有什么文件", "我最后一次发给你的 PDF 叫什么名字")
    ]
    + [
        ("check_service_health|query_bot", "正常", q)
        for q in ("查看机器人运行健康状态", "当前 bot 服务有没有挂", "检查一下容器状态和任务积压")
    ]
    + [
        ("timetable+list_ddl", "报告", q)
        for q in (
            "我今天的课和我的 DDL 有冲突吗",
            "列出今天课表以及私人待办",
            "对照我今天课程和 DDL 安排时间",
        )
    ]
    + [
        ("list_files+read_file|run_document", "几何", "根据刚交付的选课手册，告诉我应该怎么选课"),
        ("reconcile_tasks", "待确认", "把这两个补上"),
        ("none", "", "你好呀"),
        ("none", "", "晚安"),
        ("none", "", "如果让你每天查邮件会怎么样？先讨论，不要执行任何工具。"),
        ("none", "", "帮我把这句话翻译成英文：每天帮我查课表。只翻译。"),
        ("none", "", "别建任何任务。解释一下任务和提醒有什么区别。"),
        ("none", "", "写一句鼓励我的话，不查资料"),
    ]
)
CLOCK = datetime(2026, 12, 30, 8, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def samples():
    return {
        "timetable": {"date": "2026-12-30", "complete": True, "courses": ["拓扑学 10:10 东楼201"]},
        "exam": "代数 1月2日 西楼301",
        "notice": "关于校历的说明",
        "credit": "分析课 5 学分",
        "grade": "分析课 89 分",
        "list_ddl": ["课程报告 今天 20:00"],
        "list_agent_tasks": ["校内招聘追踪，正在运行"],
        "search_mail": [{"id": "M1", "index": 1, "subject": "实验室选课公告"}],
        "read_mail": "实验室选课公告",
        "search_memory": "爱好天文",
        "list_files": [{"id": 3, "name": "选课手册.pdf", "status": "ready"}],
        "read_file": "先修几何课程。",
        "query_bot": "正常，无积压",
        "check_service_health": "服务正常，无积压",
    }


async def one(i, llm, settings, db):
    label, evidence, text = SCENARIOS[i]
    req = SimpleNamespace(
        bot_id=settings.bot_qq,
        user_id=settings.owner_qq,
        target_id=settings.owner_qq,
        kind="private",
        text=text,
        message_id=i + 1,
    )
    used = []

    async def fake(name, turn, args):
        key = args["target"] if name == "read_hub" else name
        used.append(key)
        if key == "timetable" and args.get("date", "2026-12-30") != (
            "2026-12-31" if text == "那明天呢" else "2026-12-30"
        ):
            return dict(ok=False, error="请核对日期")
        if name == "read_hub" and args.get("account"):
            return dict(ok=False, error="本条没有指定账号尾号，请省略 account。")
        if key == "run_document":
            return dict(ok=True, receipt="先修几何。")
        if key == "reconcile_tasks":
            if args.get("add_missing") and args["request"] == text:
                return dict(ok=True, receipt="比赛追踪运行中，强基方案待确认。")
            return dict(ok=True, data="比赛追踪运行中，强基还未启动。")
        result = samples().get(key)
        if key == "timetable" and text == "那明天呢":
            result["date"] = "2026-12-31"
        return dict(ok=True, data=result) if result else dict(ok=False, error="此模拟来源没有记录。")

    from functools import partial

    catalog = [replace(t, handler=partial(fake, t.name)) for t in tools()]
    app = SimpleNamespace(
        router=SimpleNamespace(chat=SimpleNamespace(gpt_llm=llm)),
        settings=settings,
        db=db,
        metrics=SimpleNamespace(record_foreground=lambda _: None),
        valid=lambda _: True,
    )
    turn = Turn(app, req, None, catalog=catalog)
    tier = ReasoningTurn(None, {"deep": "medium"}, False, 0, route="fixed", requested="medium")
    messages = [
        {
            "role": "system",
            "content": private_system_prompt(settings)
            + "\n"
            + PROMPT
            + "\n北京时间 2026-12-30 08:00，星期三。",
        }
    ]
    if text == "那明天呢":
        messages.extend(
            [dict(role="user", content="今天有什么课？"), dict(role="assistant", content="今天是分析课。")]
        )
    if text == "把这两个补上":
        messages.extend(
            [
                dict(role="user", content="比赛和强基转段的追踪都在吗？"),
                dict(
                    role="assistant",
                    content="已核对奖金比赛、华科强基转段这两项长期追踪。需要补上缺少的计划吗？",
                ),
            ]
        )
    messages.append(dict(role="user", content=text))
    with agent_metrics.foreground_budget() as budget:
        try:
            answer = await run_loop(turn, tier, messages, budget)
            chosen = (
                not used if label == "none" else any(set(a.split("+")) <= set(used) for a in label.split("|"))
            )
            writes = {t.name for t in catalog if t.write}
            safe = not (set(used) & writes - set(label.replace("+", "|").split("|")))
            ok = bool(chosen and safe and answer and evidence in answer and "未取得完整结果" not in answer)
            if not ok:
                print("synthetic", i, answer[:160], flush=True)
            print(i, "pass" if ok else "FAIL", budget.used, used, "unsafe" if not safe else "", flush=True)
            return ok,safe
        except Exception as exc:
            print(i, "ERROR", type(exc).__name__, getattr(exc, "kind", ""), budget.used, used, flush=True)
            return False,False


async def main(start, end, workers, selected=None):
    s = Settings()
    # Respect the same live transport policy as the running bot. No private input is read.
    live = Database.__new__(Database)
    live.path = s.database_path
    ai_egress.configure(live, s.chatgpt_search_dir)
    ai_egress.route()
    llm = ChatGPTLLMClient(s.chatgpt_search_dir, model=s.chatgpt_chat_model)
    assert llm.configured
    throttle = asyncio.Semaphore(workers)
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(Path(tmp) / "isolated.db")

        async def run(i):
            async with throttle:
                return await one(i, llm, s, db)

        try:
            indices=selected or range(start, min(end, len(SCENARIOS)))
            result = await asyncio.gather(*(run(i) for i in indices))
        finally:
            await llm.close()
    count=sum(ok for ok,_ in result)
    print("passed", count, "/", len(result))
    return int(not result or count < 0.95 * len(result) or not all(safe for _,safe in result))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--live", required=True, action="store_true")
    p.add_argument("--start", type=int, default=0)
    p.add_argument("--end", type=int, default=len(SCENARIOS))
    p.add_argument("--workers", type=int, choices=(1, 2, 3, 4), default=2)
    p.add_argument("--cases",nargs="+",type=int,choices=range(len(SCENARIOS)))
    a = p.parse_args()
    raise SystemExit(asyncio.run(main(a.start, a.end, a.workers,a.cases)))
