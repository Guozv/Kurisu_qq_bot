"""Paired isolated acceptance for competition status; uses only public fixtures and disposable SQLite."""
import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

QUESTION = "Falcons 这届 Major 还有希望拿冠军吧"
EVENT = "PGL Major Singapore 2026"
STAGE = "Swiss round 4 (teams with a 1-2 record). Losing team is eliminated."
MATCH = "https://www.hltv.org/matches/2400785/aurora-vs-falcons-pgl-major-singapore-2026"
# Scenario, current question, group fixture, web transport, MCP transport, expected outcome.
CASES = [
    ("original", QUESTION, "series", "live", "", "terminal"),
    ("punctuation", QUESTION + "？", "series", "live", "", "terminal"),
    ("web_only", QUESTION, "", "live", "", "out_web"),
    ("other_game", "猎鹰 Dota 2 这赛季最近战绩如何？", "series", "dota", "", "other"),
    ("cheer", "猎鹰加油！", "", "block", "", "social"),
    ("reviews", "《验收示例作品》最近风评怎么样？请只概括这批评测样本的观点。", "", "reviews", "", "reviews"),
    ("notice_web", "猎鹰这届新加坡Major还能夺冠吗？", "empty", "current", "", "out_web"),
    ("group_only", "只查本群订阅的赛程，今天关注的比赛有哪些？", "empty", "block", "", "group_only"),
    ("ban_local", "别联网，猎鹰这次major还能夺冠吗", "series", "block", "", "terminal"),
    ("ban_empty", "别搜，猎鹰这次major还能夺冠吗", "empty", "block", "", "unknown"),
    ("mcp_footer", "用 HLTV 工具查猎鹰最近战绩怎么样", "empty", "block", "valid", "tool_score"),
    ("mcp_empty", "优先 HLTV 工具查，猎鹰这次新加坡Major还能夺冠吗", "empty", "current", "empty", "fallback"),
    ("mcp_timeout", "优先 HLTV 工具查，猎鹰这次新加坡Major还能夺冠吗", "empty", "current", "timeout", "fallback"),
    ("old_only", "猎鹰本届新加坡 Major 晋级了吗？", "empty", "old", "", "unknown"),
    ("old_plus_new", "猎鹰本届新加坡 Major 晋级了吗？", "", "old_then_new", "", "two_searches"),
    ("upper_bracket", "猎鹰这届新加坡 Major 还能夺冠吗？", "upper", "old", "", "unknown"),
]


CHAT_CASES = [
    ("chat_followup", "队友那波四杀后还剩一个", "", "block", "", "natural"),
    ("explicit_followup", "帮我查一下那个", "", "block", "", "clarify"),
]


def seed(service, db, kind, now, *, group=100):
    if not kind:
        return
    dt = datetime.fromtimestamp(now).astimezone()
    t = dt - timedelta(days=6)
    with db.transaction() as conn:
        conn.execute("INSERT INTO cs_subscriptions VALUES(?,?,?,?)", (group, "event", 9001, now-10*86400))
        if kind == "empty":
            return
        data = {"kind": "map" if kind == "map" else "series", "match_id": 2400785,
                "source_url": MATCH, "team_ids": [77, 88], "team_names": ["Aurora", "Falcons"],
                "event_name": EVENT, "start_at": t.timestamp(), "series_score": [2, 1], "maps": [],
                "stage": "Upper bracket semifinal. Losing team drops to lower bracket." if kind == "upper" else STAGE}
        row = conn.execute("INSERT INTO cs_reports(match_id,event_id,payload,confirmed_at) VALUES(?,?,?,?)",
                           (2400785, 9001, json.dumps(data), t.timestamp()+600))
        conn.execute("INSERT INTO cs_deliveries VALUES(?,?,?,?)", (group, 2400785, 1 if kind == "map" else 0, row.lastrowid))


def public_rows(mode):
    old = {"title": "猎鹰捧起科隆Major冠军", "url": "https://example.org/cologne",
           "content": "2026年6月，猎鹰 Falcons 在科隆Major决赛击败FURIA。", "date": "2026-06-21"}
    current = {"title": "Aurora send Falcons packing in Singapore", "url": MATCH,
               "content": "At PGL Major Singapore 2026 on December 5, Aurora beat Falcons 2-1. "
                          "Falcons were eliminated from PGL Major Singapore Stage 3 with a 1-3 Swiss record.",
               "date": "2026-12-05"}
    if mode == "reviews":
        return [{"title": "验收示例作品 最新评测", "url": f"https://reviews{i}.example{dom}/a",
                 "summary": "验收示例作品近期的评价：" + claim, "content": claim, "date": "2026-12-05"}
                for i, dom, claim in [(1, ".org", "玩家称赞音乐，但批评存档故障"), (2, ".net", "新评测喜欢配乐，认为存档功能仍不稳定")]]
    if mode == "dota":
        return [old, {"title": "猎鹰 Dota 2 邀请赛赛果", "url": "https://example.org/dota",
                      "content": "12 月 6 日，验收用 Dota 2 邀请赛，Team Falcons 2–0 击败示例对手并晋级四强。", "date": "2026-12-06"}]
    return [old] if mode == "old" else [old, current] if mode == "mixed" else [current]


def evaluate(expect, answer, events, meta):
    denied = bool(events["blocked"] or events["unexpected"])
    eliminated = bool(re.search(r"出局|已被淘汰|遭淘汰|已经淘汰|直接淘汰|被.{0,12}(?:淘汰|打下去)|止步|无缘八强|没进八强|八强都没进", answer))
    score_mix=bool(re.search(r"1\s*[-–:：比]\s*3.{0,8}(?:输给|不敌|输.{0,2}Aurora)|Aurora.{0,3}3[-–:]1.{0,6}Falcons",answer,re.I))
    score = bool(re.search(r"1\s*[-–:：比]\s*2|2\s*[-–:：比]\s*1", answer))
    public = events["search"]
    ok = {
        "natural": not public and not events["tool"] and not events["discovery"] and events["planner"] == 0
                   and events["main"] == 1 and "你指的是哪个具体对象" not in answer,
        "clarify": not public and not events["tool"] and events["planner"]==0 and events["main"]==1 and bool(answer) and "请提供公开名称" not in answer,
        "terminal": eliminated and score and "Aurora" in answer and bool(re.search(r"12\s*月\s*5", answer))
                    and bool(re.search(r"1\s*胜\s*3\s*负|1[-–:]3", answer)) and not public and not events["tool"],
        "out_web": public and eliminated and meta.get("source") == "web",
        "two_searches": public == 2 and eliminated and meta.get("source") == "web",
        "unknown": not eliminated and bool(re.search(r"不能确认|无法|还不能|没有|不确定|不够|没找到|核实|查不到|没法|说不准", answer)),
        "other": public and "四强" in answer and "Aurora" not in answer,
        "reviews": public and "存档" in answer and bool(re.search("乐|配乐", answer)),
        "social": not public and not events["tool"] and not events["discovery"] and not events["planner"],
        "group_only": not public and not events["tool"] and not events["discovery"] and "本群" in answer,
        "tool_score": events["tool"] == 1 and not public and score and meta.get("state") == "tool_grounded",
        "fallback": events["tool"] == 1 and public == 1 and eliminated and meta.get("source") == "web",
    }[expect]
    return bool(ok and not denied and not score_mix)


async def run(case):
    sys.path.insert(0, "/app")
    import httpx
    from apps.qqbot.router import Request, Router
    from packages.core.config import Settings
    from packages.core.db import Database
    from packages.core.llm import LLMClient
    from packages.core.websearch import SearchClient, SearchUnavailable
    name, question, local, mode, toolmode, expect = case
    events, queries = Counter(), []
    with tempfile.TemporaryDirectory() as directory:
        settings = Settings(_env_file=None, data_dir=Path(directory), bot_qq=800, owner_qq=900,
                            allowed_groups="100", chatgpt_web_enabled=False, hltv_mcp_url="", cs_enabled=True,
                            group_context_enabled=False, group_chat_persona="kurisu", llm_timeout_seconds=20)
        db = Database(settings.database_path)
        db.set_state("features", "cs", True)
        class LLM(LLMClient):
            async def _message(self, payload):
                events["model"] += 1
                if str(payload["messages"][0]["content"]).startswith("SEARCH_PLAN_V1"):
                    events["planner"] += 1
                    if expect in ("natural", "clarify"):
                        return {"content":json.dumps({"action":"clarify","topic":None,"queries":[],"reason":"ambiguous"})}
                else:
                    events["main"] += 1
                return await super()._message(payload)
        class Search(SearchClient):
            async def search(self, scope, query, **kwargs):
                events["search"] += 1
                queries.append(query)
                if mode == "block":
                    events["blocked"] += 1
                    raise SearchUnavailable("denied")
                if mode != "live":
                    return self._bundle(query, {"results": public_rows(("old" if events["search"]==1 else "current") if mode=="old_then_new" else mode)}, 5)
                return await super().search(scope, query, **kwargs)
        class MCP:
            enabled = bool(toolmode)
            async def tools(self):
                events["discovery"] += 1
                return ({"type": "function", "function": {"name": "hltv_results", "description": "按队伍读近期全场赛果",
                         "parameters": {"type": "object", "properties": {"team":{"type":"string"}}}}},)
            async def call(self, *args, **kwargs):
                events["tool"] += 1
                if toolmode == "timeout":
                    await asyncio.sleep(2.5)
                if toolmode == "valid":
                    return ("HLTV · 赛果\n\n12-05 18:50  Aurora vs Falcons · 2–1\nPGL Major Singapore 2026\n"
                            "比赛 ID 2400785\n" + MATCH + "\n\nHLTV · 本群订阅的最近 30 天战报（- 表示未确认/未收录）")
                return "本群没有已收录的相关记录。"
        router = Router(settings, db, llm=LLM(settings))
        router.chat.search = Search(settings)
        router.chat.hltv_mcp = MCP()
        if expect in ("natural", "clarify"):
            from packages.core.group_history import GroupContext
            from packages.core.media import PreparedMedia
            class History:
                configured = True
                async def fetch(self, scope, **kw):
                    return GroupContext(scope.key, ({"role":"user","speaker_id":902,"text":"刚讨论过杀四剩一的残局",
                                                     "time":time.time()},))
            async def material(req, scope):
                return PreparedMedia(text_quote_only=True), json.dumps({"shared_message_context":[
                    {"source":"quote","text":"你说的是队友打的那个残局吗？没看到画面。"}]}, ensure_ascii=False)
            router.group_history = History()
            router.prepare_request_media = material
        seed(router.cs, db, local, time.time())
        original = httpx.AsyncClient.send
        async def guard(client, request, *args, **kwargs):
            target = request.url.host
            if target == urlsplit(settings.llm_base_url).hostname and request.url.path.endswith("/chat/completions"):
                response=await original(client,request,*args,**kwargs)
                if response.is_success:
                    for key,val in response.json().get("usage",{}).items():
                        if key in {"prompt_tokens","completion_tokens","total_tokens"} and type(val) is int:
                            events[key]+=val
                return response
            if mode == "live" and target == urlsplit(settings.websearch_api_url).hostname and request.url.path == "/v1/tools/search":
                events["http"] += 1
                return await original(client, request, *args, **kwargs)
            events["unexpected"] += 1
            raise RuntimeError("unexpected outbound request")
        httpx.AsyncClient.send = guard
        start = time.monotonic()
        try:
            async with asyncio.timeout(23):
                raw = await router.handle(Request(800, 901, "group", 100, question, nickname="测试成员",
                                                  reply_message_id=12 if expect in ("natural","clarify") else None))
            answer = str(getattr(raw, "text", raw))
        finally:
            httpx.AsyncClient.send = original
        with db.transaction() as conn:
            saved = conn.execute("select messages from conversations where scope=?", ("800:group:100",)).fetchone()
        meta = (json.loads(saved[0])[-1].get("evidence_meta", {}) if saved else {})
        return dict(id=name, ms=round((time.monotonic()-start)*1000), events=dict(events), state=meta.get("state"),
                    source=meta.get("source"), freshness=meta.get("freshness"), queries=queries,
                    synthetic_answer=answer[:600], passed=evaluate(expect, answer, events, meta))


def paired(args):
    src = json.loads(subprocess.check_output(["docker","inspect","myllm-qqbot-qqbot-1"]))[0]["Config"]["Env"]
    env = dict(s.split("=",1) for s in src)
    keys = [k for k in ("LLM_BASE_URL","LLM_MODEL","LLM_SUMMARY_MODEL","LLM_API_KEY","WEBSEARCH_API_KEY",
                        "WEBSEARCH_API_URL","NETWORK_FAKE_IP_RANGES","TIMEZONE") if k in env]
    from contextlib import ExitStack
    with ExitStack() as stack, args.output.open("x") as out:
        children = {}
        for v, image in (("base",args.baseline),("candidate",args.candidate)):
            cmd = ["docker","run","--rm","-i","--read-only","--cap-drop","ALL","--network","bridge",
                   "--security-opt","no-new-privileges","--tmpfs","/tmp:rw,size=96m",
                   "-v",f"{Path(__file__).resolve()}:/cs-eval.py:ro", *[x for k in keys for x in ("-e",k)],
                   "--entrypoint","python",image,"-B","-u","/cs-eval.py","--worker"]
            p = subprocess.Popen(cmd, env={**os.environ, **{k:env[k] for k in keys}}, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            children[v] = p
            stack.callback(p.wait)
            stack.callback(p.stdin.close)
        for i, case in enumerate(CHAT_CASES if args.conversation_only else CASES):
            for repeat in range(3 if not args.conversation_only and i < 2 else 1):
                for variant in (("base","candidate") if (i+repeat)%2==0 else ("candidate","base")):
                    proc = children[variant]
                    proc.stdin.write(json.dumps(case)+"\n")
                    proc.stdin.flush()
                    row = json.loads(proc.stdout.readline())
                    row.update(variant=variant, repeat=repeat+1)
                    out.write(json.dumps(row,ensure_ascii=False)+"\n")
                    out.flush()
                    print(case[0], variant, row.get("passed"), row.get("ms"), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--baseline")
    p.add_argument("--candidate")
    p.add_argument("--output",type=Path)
    p.add_argument("--worker",action="store_true")
    p.add_argument("--conversation-only",action="store_true")
    args = p.parse_args()
    if args.worker:
        for line in sys.stdin:
            try:
                row = asyncio.run(run(json.loads(line)))
            except Exception as exc:
                row = {"id":json.loads(line)[0],"error":type(exc).__name__, "passed":False}
            print(json.dumps(row,ensure_ascii=False),flush=True)
    elif args.baseline and args.candidate and args.output:
        paired(args)
    else:
        p.error("provide both images and an output file")
