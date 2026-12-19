"""Generate an opt-in AI daily preview without creating a delivery or changing bot state."""

import argparse
import asyncio
import json
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from packages.core.ai_daily import generate
from packages.core.ai_daily_research import ResearchCollector
from packages.core.chatgpt_llm import ChatGPTLLMClient
from packages.core.config import Settings


def previous_edition(settings, day):
    path = Path(settings.database_path).resolve()
    if not path.exists():
        return {}, (), ()
    with sqlite3.connect(path.as_uri() + "?mode=ro",uri=True) as conn:
        row = conn.execute("SELECT value FROM state WHERE namespace='aidaily' AND key=?",
                           (f"{settings.bot_qq}:{settings.owner_qq}",)).fetchone()
    issue = json.loads(row[0]) if row else {}
    previous = [entry for entry in issue.get("history",[])
                if str(day-timedelta(days=6)) <= entry.get("day","") < str(day)]
    baseline = {"day":issue.get("day"),"brief":issue.get("brief"),
                "titles":next((entry.get("titles",[]) for entry in issue.get("history",[]) if entry.get("day")==str(day)),[])}
    return baseline, tuple(title for entry in previous for title in entry.get("titles",[])), tuple(url for entry in previous for url in entry.get("urls",[]))


async def preview(settings):
    zone = ZoneInfo("Asia/Shanghai")
    started = time.time()
    day = datetime.fromtimestamp(started,zone).date()
    baseline,titles,urls = previous_edition(settings,day)
    llm = ChatGPTLLMClient(settings.chatgpt_search_dir,model=settings.chatgpt_chat_model)
    collector = ResearchCollector(settings,llm)
    edition = await collector.research(day,urls,titles)
    print(json.dumps({"phase":"verified_candidates","stats":collector.stats,
                      "titles":[story.title for story in edition.stories]},ensure_ascii=False),file=sys.stderr,flush=True)
    issue = await generate(llm,edition,titles)
    brief,forward = issue.render()
    return {
        "as_of_beijing":datetime.fromtimestamp(started,zone).isoformat(),
        "comparison_note":"旧稿来自已发送的早报，新预览检索截止时间较晚，新增条目不一定是旧稿漏报。",
        "stats":collector.stats,"baseline":baseline,"brief":brief,"forward":forward,
        "selected":[{"title":item.title,"url":item.url,"published":item.paper_date or item.published_date,
                     "event_key":item.event_key} for item in issue.items],
        "seconds":round(time.time()-started,1),
    }


def main():
    parser = argparse.ArgumentParser(description="预览 GPT 检索版 AI 日报；不写机器人数据库、不发送 QQ 消息。")
    parser.add_argument("--live",action="store_true",help="授权使用实际 GPT 与联网检索额度")
    args = parser.parse_args()
    if not args.live:
        parser.error("实际检索需要显式传入 --live")
    print(json.dumps(asyncio.run(preview(Settings())),ensure_ascii=False,indent=2))


if __name__ == "__main__":
    main()
