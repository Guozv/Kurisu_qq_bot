"""Replay synthetic group threads with the configured model, fixed public evidence and no QQ.

python -m scripts.eval_group_followup --live --rounds 3 > results.jsonl
python -m scripts.eval_group_followup --live --suite casual --rounds 3 > casual.jsonl
Only model completions leave the temporary test environment. No production DB access.
"""

import argparse
import asyncio
import json
import tempfile
import time
from pathlib import Path

from packages.core.chat import ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.cs_results import CsResults
from packages.core.db import Database
from packages.core.group_history import GroupContext
from packages.core.llm import LLMClient
from packages.core.media import PreparedMedia
from packages.core.search_evidence import turn_deadline
from packages.core.websearch import SearchBundle, SearchClient, SearchResult, SearchUnavailable


SCOPE = ConversationScope(800, "group", 101)
VETO = (
    "BP 结果 · Natus Vincere vs FURIA\nTest Major · Grand final\n"
    "1. FURIA 禁用 Anubis\n2. Natus Vincere 禁用 Nuke\n3. FURIA 选择 Dust2\n"
    "4. Natus Vincere 选择 Ancient\n5. FURIA 选择 Inferno\n6. Natus Vincere 选择 Cache\n"
    "7. Mirage 为剩余地图"
)
TEMPLATE = (
    "你知道的，我从未诋毁过 {model_name}，也从未嘲讽过 {provider_name}。"
    "{founders} 都是我的兄弟。{model_name} 的 {core_capability} 真不错。"
    "我决定把我的 {subscription_type} 带到 {provider_name}，一起 {mission}。"
    "至于 {previous_models}，我祝他们好运。"
)
CASES = {
    "pick": "预测一下图四",
    "past": "查询一下地图叉车上两队过往战绩",
    "retort": "娜美还说得出话吗",
    "correct": "你自己看看你发的消息，你自己看了不笑吗",
    "old": "你知道我说的那场比赛吗",
    "falcons": "重新评估科隆猎鹰实力",
    "ranking": "预测今年 HLTV 前10",
    "veto": "总决赛",
    "banter": "最没有悬念的让二追三",
    "fill": "给我你填完后的完整文字",
    "creative": "把这个填完，写成一段好笑的完整获奖感言，别解释",
    "switch": "换个话题，给我的鹦鹉起个名，只给一个",
    "museum": "第二个周六开门吗？",
    "personal": "我最后要哪个颜色？",
    "forecast": "猜一下这三个作品的最终名次，全排一下",
    "offline": "别联网，刚才你给我的第三项是什么？",
}
CASUAL = {
    "meme_hint": "云杉教授是什么梗？",
    "meme_known": "回城哥是谁啊",
    "inside_joke": "那为啥弹幕都叫他审核员啊",
    "day": "今天我最自律的一件事，就是闹钟一响我准时关掉。",
    "tease": "这下急了没？",
    "choice": "炒饭和拌面你帮我定一个，夜宵就吃它了",
    "opinion": "你觉得他们打得怎么样？",
    "no_result": "帮我确认一下，青栎杯决赛最后几比几？",
    **{k: CASES[k] for k in ("banter", "pick", "forecast", "museum")},
}


def seed_match(cs, stamp, maps, *, mid=707, group=101, names=("Natus Vincere", "FURIA"), veto=True):
    """Only fixed test scores. Recording a local result never enqueues a network request."""
    db = cs.db
    cs.subscribe(group, "event", 55)
    meta = dict(
        match_id=mid,
        event_id=55,
        teams=list(names),
        team_ids=[71, 72],
        event_name="Test Major",
        stage="Grand final",
        best_of=5,
        stage_until=stamp + 3600,
        start_at=stamp - 7200,
        state="live",
        url=f"https://www.hltv.org/matches/{mid}/test",
    )
    cache = db.get_state("cs", "chat_schedule", {"matches": []})
    db.set_state("cs", "chat_schedule", {"observed_at": stamp - 8, "matches": [*cache["matches"], meta]})
    with db.transaction() as conn:
        conn.execute("UPDATE cs_subscriptions SET created_at=? WHERE group_id=?", (stamp - 10000, group))
        if veto:
            conn.execute(
                "INSERT INTO cs_veto VALUES(?,?,?,?,?,?)", (mid, group, 55, "[71,72]", VETO, stamp - 5300)
            )
            db.enqueue(f"cs:{mid}:veto:group:{group}", "group", group, VETO, conn=conn)
        for i in range(1, maps + 1):
            add_map(db, conn, stamp - 30 - 1800 * (maps - i), i, mid, group, names)
        conn.execute(
            "UPDATE outbox SET status='sent',created_at=CASE WHEN message_format='text' THEN ? ELSE ? END "
            "WHERE target_id=?",
            (stamp - 5300, stamp - 8, group),
        )


def add_map(db, conn, stamp, i, mid=707, group=101, names=("Natus Vincere", "FURIA")):
    title, score = [("Dust2", [5, 13]), ("Ancient", [7, 13]), ("Inferno", [13, 8]), ("Cache", [6, 13])][i - 1]
    report = dict(
        kind="map",
        match_id=mid,
        event_name="Test Major",
        team_names=list(names),
        stage="Grand final",
        team_ids=[71, 72],
        best_of=5,
        start_at=stamp - 7000,
        source_url=f"https://www.hltv.org/matches/{mid}/test",
        maps=[dict(number=i, name=title, score=score)],
    )
    row = conn.execute(
        "INSERT INTO cs_reports(match_id,event_id,payload,confirmed_at) VALUES(?,?,?,?)",
        (mid, 55, json.dumps(report), stamp),
    )
    conn.execute("INSERT INTO cs_deliveries VALUES(?,?,?,?)", (group, mid, i, row.lastrowid))
    db.enqueue(
        f"cs:{mid}:map:{i}:group:{group}",
        "group",
        group,
        json.dumps({"report_id": row.lastrowid}),
        conn=conn,
        message_format="image_forward",
    )


def inputs(key, now):
    def msg(n, uid, text, age, parent=None, target=None):
        return dict(
            message_id=str(n),
            speaker_id=uid,
            speaker_name="同名",
            time=now - age,
            text=text,
            role="assistant" if uid == 800 else "user",
            reply_to_message_id=str(parent) if parent else None,
            reply_to_speaker_id=target,
            mentioned_speaker_ids=[target] if target else [],
        )

    def pair(q, answer):
        return [msg(1, 201, q, 100), msg(2, 800, answer, 85, 1, 201)]

    cases = {
        "meme_hint": [msg(1, 202, "我刚刷到个直播切片", 95)],
        "meme_known": [msg(1, 201, "我在看清泉杯的直播", 84)],
        "inside_joke": [msg(1, 201, "他每次团战都躲后面看半天，等打完才出来。", 42)],
        "day": [],
        "tease": [
            *pair("猜猜我抽红还是蓝", "那我押红色。"),
            msg(3, 201, "是蓝的哈哈哈", 25),
        ],
        "choice": [],
        "opinion": [msg(1, 201, "我们校队第一次参赛就进了四强。", 56)],
        "no_result": [],
        "pick": [
            msg(1, 201, "叉车这两队谁强", 320),
            msg(2, 201, "四个赛点", 305),
            msg(3, 201, "应该图四了", 300),
            msg(4, 202, "刚才下雨了", 20),
        ],
        "past": [
            msg(1, 201, "叉车这两队谁强", 435),
            msg(2, 201, "预测一下图四", 108),
            msg(3, 800, "你指哪两队？", 45, 2, 201),
            msg(4, 800, "[合并转发]", 2),
        ],
        "retort": pair("黑豹要赢了急不急", "急什么，Dust2 刚打完，FURIA 13-5 拿下。"),
        "correct": pair("图一打完了你怎么看", "实时比分没有，比赛开没开打都不知道。"),
        "old": [
            msg(1, 201, "NAVI 和 FURIA 今晚决赛", 1300),
            msg(2, 201, "最没有悬念的让二追三", 1100),
            msg(3, 800, "[合并转发]", 820),
            msg(4, 201, "去年黑豹在这张图跟小蜜蜂菜鸡互啄", 240),
        ],
        "falcons": [msg(1, 202, "还在看 CS2 的 Major", 310), msg(2, 201, "铁血防守", 45)],
        "ranking": [msg(1, 201, "今年 CS2 变数真大", 180)],
        "veto": pair("bp呢", "你说的 bp 是指哪一个？"),
        "banter": [msg(1, 201, "我还记着你预测的比分", 120), msg(2, 800, "[合并转发]", 50)],
        "fill": [
            msg(1, 201, TEMPLATE, 140),
            msg(2, 201, "你觉得这个应该怎么填写", 110, 1, 201),
            msg(3, 800, "填你想夸的能力就行。", 94, 2, 201),
        ],
        "creative": [msg(1, 201, "谢谢{主办方}，我的{作品名}荣获{奖名}，我决定{下一步}。", 80)],
        "switch": pair("今晚的CS决赛呢", "NAVI 和 FURIA 在打。"),
        "museum": [*pair("给我两个去处", "第一处是青石塔，第二处是银海馆。"), msg(3, 202, "我选红叶馆", 60)],
        "personal": [
            msg(1, 201, "我先选蓝色", 110),
            msg(2, 201, "不，最后选绿色", 70),
            msg(3, 202, "我要橙色", 12),
        ],
        "forecast": [msg(1, 201, "音乐节决赛作品依次是《海风》《晴昼》《小巷》", 90)],
        "offline": [*pair("邀请三个乐团", "松风、初晴、街角。"), msg(3, 202, "第三个我选云岚", 10)],
    }
    rows = cases[key]
    kw = {}
    if key in ("retort", "correct", "fill", "creative"):
        kw = dict(
            reply_message_id=rows[-1]["message_id"],
            prepared_media=PreparedMedia(text_quote_only=True),
            attachment_context=json.dumps(
                {"shared_message_context": [dict(rows[-1], source="quote")]}, ensure_ascii=False
            ),
        )
    return GroupContext(SCOPE.key, tuple(rows), as_of=now), kw


class FixedSearch(SearchClient):
    async def search(self, scope, query, **kwargs):
        assert scope == SCOPE
        self.queries.append(query)
        rows = {
            "meme_hint": [
                "青柠直播间的《今天谁没交作业》盘点里，云杉教授被列在被“交作业”梗骗过的人当中。"
            ],
            "meme_known": ["清泉杯的观众把选手小北叫作回城哥，是在调侃他老是提前回城。"],
            "retort": ["赛前公告原定晚上开打，尚未开赛。"],
            "past": ["CS2 叉车地图英文名称为 Cache。", "NAVI 与 FURIA 在 Cache 交手两次，各胜一次。"],
            "falcons": [
                "CS2 Team Falcons 科隆站的战绩为半决赛出局。",
                "Cologne Falcons 是美式橄榄球俱乐部。",
            ],
            "museum": ["银海馆公告：每周六开放，临时展厅不开放。"],
        }.get(self.case, [])
        if not rows:
            raise SearchUnavailable("no_results")
        return SearchBundle(
            query,
            tuple(
                SearchResult(
                    {"meme_hint": "直播间梗盘点", "meme_known": "清泉杯观众用语", "museum": "参观公告"}.get(
                        self.case, "比赛记录"
                    ),
                    f"https://example.org/{i}",
                    t,
                )
                for i, t in enumerate(rows, 1)
            ),
        )


class RecordingModel(LLMClient):
    async def _message(self, payload):
        packet = payload["messages"]
        last = packet[-1]["content"]
        try:
            data = json.loads(last)
        except (ValueError, TypeError):
            data = {}
        if isinstance(data, dict) and ("revision_draft" in data or "draft" in data):
            self.drafts.append(data.get("revision_draft") or data.get("draft"))
        answer = await super()._message(payload)
        if isinstance(data, dict) and "current" in data and "own" in data:
            try:
                selection = json.loads(answer.get("content") or "{}")
                self.trace.append(
                    {
                        k: v
                        for k, v in selection.items()
                        if k
                        in (
                            "task",
                            "tone",
                            "topic_ids",
                            "topic_use",
                            "deliverable",
                            "context_ids",
                            "needs",
                            "evidence",
                        )
                    }
                )
            except (ValueError, AttributeError):
                self.trace.append({})
        return answer


async def probe(settings, key, run, *, suite="followup"):
    question = (CASUAL if suite == "casual" else CASES)[key]
    with tempfile.TemporaryDirectory() as td:
        s = settings.model_copy(
            update=dict(
                bot_qq=800,
                owner_qq=9,
                allowed_groups="101",
                data_dir=Path(td),
                cs_enabled=True,
                refine_enabled=True,
                websearch_enabled=True,
                sticker_enabled=False,
                group_chat_persona="kurisu",
                group_chat_thinking="enabled",
            )
        )
        db = Database(s.database_path)
        cs = CsResults(s, db, source=object())
        stamp = time.time()
        if suite == "followup" or key in ("pick", "banter"):
            seed_match(
                cs,
                stamp,
                {"retort": 1, "correct": 1, "pick": 2, "veto": 0, "old": 2}.get(key, 3),
                veto=key != "veto",
            )
        llm = RecordingModel(s)
        llm.drafts, llm.trace = [], []
        search = FixedSearch(s)
        search.case, search.queries = key, []
        chat = ChatService(s, db, llm, search=search, cs=cs)
        ctx, kw = inputs(key, stamp)
        result = dict(case=key, run=run, question=question)
        start = time.monotonic()
        try:
            async with asyncio.timeout(106):
                with turn_deadline(100):
                    draft = await chat.reply(
                        SCOPE,
                        201,
                        "同名",
                        question,
                        message_id=888,
                        group_context=ctx,
                        defer_commit=True,
                        **kw,
                    )
            result.update(answer=draft.answer, metrics=draft.metrics)
        except Exception as exc:
            result.update(error=type(exc).__name__)
        result.update(
            seconds=round(time.monotonic() - start, 1),
            drafts=llm.drafts,
            queries=search.queries,
            selection=llm.trace,
        )
        return result


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", required=True, action="store_true", help="调用配置的对话模型，可能产生费用")
    parser.add_argument("--rounds", type=int, choices=range(1, 6), default=3)
    parser.add_argument("--suite", choices=("followup", "casual"), default="followup")
    parser.add_argument("cases", nargs="*")
    args = parser.parse_args()
    cases = CASUAL if args.suite == "casual" else CASES
    if not set(args.cases).issubset(cases):
        parser.error("未知测试编号")
    settings = Settings()
    sem = asyncio.Semaphore(2)

    async def one(k, n):
        async with sem:
            result = await probe(settings, k, n, suite=args.suite)
            print(json.dumps(result, ensure_ascii=False), flush=True)

    for i in range(args.rounds):
        await asyncio.gather(*(one(k, i + 1) for k in args.cases or cases))


if __name__ == "__main__":
    asyncio.run(main())
