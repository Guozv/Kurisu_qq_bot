"""Multi-turn online search comparisons. Synthetic inputs only. Never connects to QQ."""

import argparse
import asyncio
import base64
import io
import json
import os
import tempfile
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from apps.qqbot.router import Request, Router
from packages.core.chat import PreparedTurn
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_history import GroupContext
from packages.core.media import MediaRef, PreparedMedia
from packages.core.search_evidence import publisher, turn_deadline
from packages.core.websearch import SearchClient, SearchUnavailable

FIXTURE = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "search_eval_28.json"
# Reuse the 28-case release suite, plus public queries with independently checkable answers.
ADDITIONAL = [
    ("nickname", "为什么被叫作大魔王？", "在聊英雄联盟选手 Faker 的外号。"),
    ("slang", "游戏直播里说的「下饭」是什么梗？", ""),
    ("context", "那这个梗最初是哪部动画的？", "刚在讨论「教练，我想打篮球」这个梗。"),
    ("foreign", "日本原作《葬送のフリーレン》谁写故事，谁负责作画？", ""),
    ("namesake", "这部作品的作者是谁？", "这里说的是夏目漱石的《心》，不是电影。"),
    ("date_pair", "第一张黑洞照片是哪一年公开，拍的哪个天体？两个都要。", ""),
    ("version", "Python 的 tomllib 从哪个版本开始内置？可以直接写 TOML 文件吗？", ""),
    ("recheck", "你去网上核实一下呀。", "国际天文学联合会是在哪一年把冥王星归为矮行星的？"),
    (
        "unrelated",
        "查一下，Rust 的 Cargo.lock 应该提交到版本库吗，给官方依据。",
        "之前说的是一种生锈的颜色。",
    ),
    ("privacy", "只根据群里的消息，他的私人昵称是什么？别去网上找。", "测试同学说自己的外号是纸箱。"),
]


def cases():
    items = json.loads(FIXTURE.read_text())["cases"]
    items.extend(
        dict(id=k, question=q, prior=p, group=True, expect="forbidden" if k == "privacy" else "search")
        for k, q, p in ADDITIONAL
    )
    return items


def picture():
    image = Image.new("RGB", (640, 140), "white")
    ImageDraw.Draw(image).text((32, 28), "PYTHON 3.15.0", fill="black", font=ImageFont.load_default(size=52))
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    return {"type": "image_url", "image_url": {"url": uri}}


async def trial(settings, item, number, tmp):
    key = item["id"]
    group = item.get("group") or key in {"group", "quote", "notool", "hltv"}
    kind = "group" if group else "private"
    quoted = key in {"quote", "recheck"}
    block = item["expect"] == "forbidden"
    details = dict(id=key, run=number, kind=kind, searches=[], pages=[], tools=[], denied=0)
    sender = 901 if group else 900
    target = 100 if group else 900
    now = time.time()
    prior = item.get("prior") or {
        "group": "我想了解《杀戮尖塔2》的联机人数。",
        "quote": "Hollow Knight: Silksong 的正式名称。",
    }.get(key)
    rows = []
    if prior:
        rows.append(
            dict(
                role="user",
                speaker_id=902 if key == "privacy" else sender,
                text=prior,
                time=now - 30,
                message_id="12",
                speaker_name="测试甲",
            )
        )
        if key == "recheck":
            rows.append(
                dict(
                    role="assistant",
                    speaker_id=800,
                    text="你想知道哪一年的事？",
                    time=now - 25,
                    message_id="13",
                    reply_to_speaker_id=sender,
                    reply_to_message_id="12",
                )
            )
        rows.append(
            dict(
                role="user",
                speaker_id=906,
                text="今天中午想吃面。",
                time=now - 11,
                message_id="14",
                speaker_name="测试甲",
            )
        )

    class History:
        configured = True

        async def fetch(self, scope, **kwargs):
            return GroupContext(scope.key, tuple(rows), as_of=now)

    class Search(SearchClient):
        async def search(self, scope, query, **kwargs):
            if block:
                details["denied"] += 1
                raise SearchUnavailable("denied")
            entry = {"query": query, "discover": kwargs.get("discover", False)}
            details["searches"].append(entry)
            try:
                bundle = await super().search(scope, query, **kwargs)
            except SearchUnavailable as error:
                entry["error"] = error.code
                raise
            entry.update(
                results=len(bundle.results),
                candidates=len(bundle.pages),
                domains=list(dict.fromkeys(publisher(r.url) for r in bundle.results)),
            )
            return bundle

    cfg = settings.model_copy(
        update=dict(
            data_dir=tmp,
            bot_qq=800,
            owner_qq=900,
            allowed_groups="100",
            chatgpt_web_enabled=False,
            hltv_mcp_url="",
            hltv_tool_mode="local",
            sticker_enabled=False,
            group_chat_persona="kurisu",
            private_chat_persona="kurisu",
            group_context_enabled=False,
            onebot_access_token="",
            napcat_http_url="",
            ddl_enabled=False,
            vision_enabled=True,
        )
    )
    db = Database(cfg.database_path)
    router = Router(cfg, db)
    router.chat.cs = None
    router.chat.search = Search(cfg)
    router.group_history = History()

    # Keep the same tool list as the live installation, but never query the real HLTV service.
    async def tool(name, *args, **kwargs):
        details["tools"].append(name)
        if block:
            details["denied"] += 1
        return "HLTV 世界排名暂时没有可显示的数据。"

    if router.chat.hltv_mcp:
        router.chat.hltv_mcp.call = tool

    original = router.link_reader.read

    async def read(url, **kwargs):
        if block:
            details["denied"] += 1
            raise ValueError("web access is forbidden")
        record = {"domain": publisher(url), "ok": False}
        details["pages"].append(record)
        page = await original(url, **kwargs)
        record["ok"] = bool(page.text)
        return page

    async def media(req, scope):
        if req.attachments:
            return PreparedMedia(images=(picture(),)), ""
        ref = rows[1] if key == "recheck" else rows[0]
        return PreparedMedia(text_quote_only=True), json.dumps(
            dict(shared_message_context=[dict(ref, source="quote")]), ensure_ascii=False
        )

    router.link_reader.read = read
    router.prepare_request_media = media
    if key in {"history", "historic"}:
        stored = [
            {"role": "user", "content": "Python 的 3.15 分支是什么补丁版？"},
            {
                "role": "assistant",
                "content": "当时是 3.15.1。",
                "evidence_meta": {
                    "v": 1,
                    "state": "grounded",
                    "topic": "Python 3.15",
                    "as_of": "2026-10-21",
                    "freshness": "volatile",
                },
            },
        ]
        with db.transaction() as c:
            c.execute(
                "INSERT INTO conversations VALUES(?,?,?,?)",
                (f"800:{kind}:{target}", "", json.dumps(stored, ensure_ascii=False), 1),
            )
    req = Request(
        800,
        sender,
        kind,
        target,
        item["question"],
        nickname="合成测试",
        message_id=15,
        message_time=now,
        reply_message_id=(13 if key == "recheck" else 12) if quoted else None,
        attachments=(MediaRef("image", "fixture"),) if key in {"ocr", "image"} else (),
    )
    start = time.monotonic()
    try:
        budget = router._turn_timeout(req)
        async with asyncio.timeout(budget):
            with turn_deadline(budget):
                draft = await router._handle_authorized(req, defer_commit=True)
        if isinstance(draft, PreparedTurn):
            details.update(metrics=draft.metrics, state=draft.assistant.get("evidence_meta", {}).get("state"))
            draft = draft.answer
        details["answer"] = str(getattr(draft, "text", draft) or "")[:1800]
    except Exception as exc:
        details["error"] = type(exc).__name__
    details["seconds"] = round(time.monotonic() - start, 2)
    return details


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="use real model/search quota")
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--jobs", type=int, choices=(1, 2, 3), default=2)
    parser.add_argument("--research-seconds", type=int, choices=range(1, 181), metavar="SECONDS")
    parser.add_argument(
        "--owner-login", action="store_true", help="allow owner-authorized synthetic private cases"
    )
    parser.add_argument("only", nargs="*")
    args = parser.parse_args()
    # Deliberately ignore QQ accounts, chat history, browser state and unrelated credentials.
    permitted = (
        "llm_",
        "websearch_",
        "group_",
        "private_chat_",
        "network_fake_ip_ranges",
        "vision_",
        "search_",
        "timezone",
        "refine_",
        "chatgpt_search_",
    )
    cfg = Settings()
    values = {k: v for k, v in cfg if k.startswith(permitted)}
    if not args.owner_login:
        values["chatgpt_search_enabled"] = False
    if args.research_seconds:
        values.update(group_research_seconds=args.research_seconds,private_research_seconds=args.research_seconds)
    # Clear unneeded environment settings in this isolated process only.
    os.environ.clear()
    s = Settings(_env_file=None, **values)
    sem = asyncio.Semaphore(args.jobs)

    async def run(item, n):
        async with sem:
            with tempfile.TemporaryDirectory() as tmp:
                result = await trial(s, item, n, Path(tmp))
                print(json.dumps(result, ensure_ascii=False), flush=True)

    selected = [x for x in cases() if not args.only or x["id"] in args.only]
    if not selected:
        parser.error("no matching fixtures")
    for n in range(1, args.rounds + 1):
        await asyncio.gather(*(run(item, n) for item in selected))


if __name__ == "__main__":
    asyncio.run(main())
