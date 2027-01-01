"""Delayed follow-ups, independent of any particular group or subject."""
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from pydantic import SecretStr

from packages.core.chat import ChatService, ConversationScope
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_context import GroupLine
from packages.core.group_history import GroupContext, GroupHistoryClient
from packages.core.media import PreparedMedia

GROUP = ConversationScope(800, "group", 100)
DAY = datetime(2026, 12, 13, tzinfo=ZoneInfo("Asia/Hong_Kong")).timestamp()
NOON = DAY + 12 * 3600
NOW = DAY + 17 * 3600


def message(mid, uid, text, at, parent=None, target=None):
    return {"message_id": str(mid), "time": at, "speaker_id": uid, "speaker_name": "同一名片",
            "role": "assistant" if uid == 800 else "user", "text": text,
            "reply_to_message_id": str(parent) if parent else None, "reply_to_speaker_id": target}


def pair(mid, uid, question, body, at=NOON):
    return [message(mid, uid, question, at), message(mid + 1, 800, body, at + 5, mid, uid)]


def stored(mid, uid=201, *, at=NOON, text="记录里的旧回答", receipt=True, **extra):
    question = {"role": "user", "message_id": str(mid), "time": at,
                "content": GroupLine(uid, "同一名片", "请替我选一项").envelope()}
    answer = {"role": "assistant", "reply_to_speaker_id": uid, "content": text,
              "evidence_meta": {"topic": "已讨论过的主题", "freshness": "volatile"}, **extra}
    if receipt:
        answer["message_id"] = str(mid+1)
    return [question, answer]


def select(row):
    return {"task": "recall", "personal": "none", "evidence": "given",
            "context_ids": [row["id"]], "output_ids": [row["id"]]}


@pytest.fixture
def scene(tmp_path):
    s = Settings(_env_file=None, data_dir=tmp_path, bot_qq=800, owner_qq=9, allowed_groups="100,101",
                 llm_base_url="https://ws-test.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
                 llm_model="deepseek-v4.1-flash-1017", llm_api_key="test", group_chat_thinking="enabled",
                 group_chat_persona="kurisu", websearch_enabled=False, refine_enabled=False)
    db = Database(s.database_path)
    calls, prompts = [], []
    model = SimpleNamespace()
    chat = ChatService(s, db, model)
    chat.search.search = AsyncMock(side_effect=AssertionError("No live searches"))

    def seed(entries):
        with db.transaction() as conn:
            conn.execute("INSERT INTO conversations VALUES(?,?,?,?)", (GROUP.key, "", json.dumps(entries), NOON))

    async def send(rows, choose=None, *, reply=None, at=NOW, sender=201, note="", text="那你选的那个呢？"):
        async def pick(messages, **kwargs):
            assert "tools" not in kwargs
            data = json.loads(messages[-1]["content"])
            calls.append(data)
            assert choose is not None, "Unexpected selection"
            value = choose(data)
            return {"content": json.dumps(value) if value is not None else "malformed"}

        async def write(messages, **kwargs):
            prompts.append(json.dumps(messages, ensure_ascii=False))
            return "按原话回答。"

        model.complete_message, model.complete = pick, write
        options = {}
        if reply:
            options["reply_message_id"] = reply["message_id"]
            options["attachment_context"] = json.dumps({"shared_message_context": [dict(reply, source="quote")]},
                                                        ensure_ascii=False)
            options["prepared_media"] = PreparedMedia(text_quote_only=True)
        return await chat.reply(GROUP, sender, "同一名片", text, message_id="999", defer_commit=True,
                                group_context=GroupContext(GROUP.key, tuple(rows), note, as_of=at), **options)

    return SimpleNamespace(send=send, chat=chat, seed=seed, db=db, s=s, calls=calls, prompts=prompts)


async def test_all_forty_today_but_only_one_recent_entry(scene):
    rows = [message(i, 202, f"上午插话{i}", DAY + 3600 + i) for i in range(1, 32)]
    rows += pair(32, 201, "给我挑一条路线", "我看好北线到灯塔。")
    rows += pair(34, 202, "我也要挑路线", "我给你选南线。", NOON + 200)
    rows += [message(i, 203, f"后来的闲聊{i}", NOON + 400 + i) for i in range(36, 40)]
    rows.append(message(40, 800, "[合并转发]", NOW - 400))
    scene.seed(stored(32, receipt=False, text="旧版无回执的本地副本"))

    def choose(data):
        assert not data["own"] and not data["room"]
        extra = data["earlier_today"]
        assert len(extra["own"]) == 1 and len(extra["room"]) == 36
        own, = extra["own"]
        assert "北线" in own["previous_reply"] and own["at"] == "12:00:05"
        assert "南线" not in str(own) and "同一名片" not in str(data)
        assert all(word not in str(data) for word in ("本地副本", "speaker_id", "message_id"))
        return select(own)

    draft = await scene.send(rows, choose)
    prompt, = scene.prompts
    assert "我看好北线到灯塔" in prompt and "12:00:05" in prompt
    assert "上午插话" not in prompt and "南线" not in prompt and "后来的闲聊" not in prompt
    assert draft.metrics["today_count"] == draft.metrics["history_count"] == 40
    original = scene.calls[0]["earlier_today"]["own"][0]["id"]
    assert draft.metrics["earlier_selected"] == draft.metrics["outputs"] == (original,)
    assert "灯塔" not in str(draft.metrics)
    scene.chat.search.search.assert_not_awaited()


async def test_supplement_a_verified_reply_to_me_with_only_my_earlier_chain(scene):
    rows = pair(1, 201, "猜下周五结果", "我猜星期五会是蓝队。")
    rows += pair(3, 202, "我也问过", "别人那条是红队。", NOON + 60)
    rows += pair(5, 201, "那件事还有机会", "你指的是哪件事？", NOW - 100)
    quoted = rows[-1]
    rows += pair(7, 201, "后来说的", "引用后才发的内容", NOW - 50)
    scene.seed(stored(5, at=NOW - 99, text=quoted["text"]))

    def choose(data):
        assert data["earlier_today"]["room"] == []
        assert "哪件事" in str(data["quoted_turn"])
        assert "红队" not in str(data) and "引用后" not in str(data)
        own, = data["earlier_today"]["own"]
        return select(own)
    await scene.send(rows, choose, reply=quoted, text="今天的还能是哪个")
    prompt, = scene.prompts
    assert "蓝队" in prompt and "哪件事" in prompt and "红队" not in prompt and "引用后" not in prompt


@pytest.mark.parametrize("sender,bot,wrong", [(202,800,False), (201,301,False), (201,800,True)])
async def test_quote_cannot_unlock_older_context_on_wrong_author_or_unverified_link(scene, sender, bot, wrong):
    rows = pair(1,201,"我的约定","不应出现的旧话")
    rows += [message(3,201,"刚才提到的呢",NOW-50), message(4,bot,"你说什么？",NOW-45,3,302 if wrong else 201)]
    await scene.send(rows, reply=rows[-1], sender=sender)
    assert "不应出现" not in scene.prompts[-1] and not scene.calls


async def test_same_day_uses_local_calendar_and_no_future_or_unverified_saved_turns(scene):
    scene.seed(stored(1,at=DAY-3600,text="昨晚的回答") + stored(3,at=DAY,text="午夜后的答案") +
               stored(5,receipt=False,text="不确定的本地回复") + stored(7,uid=202,text="其他成员的本地回答") +
               stored(9,identity=True,text="旧昵称") + stored(11,incomplete=True,text="残缺回答") +
               stored(13,at=NOW+60,text="未来的回答"))

    def choose(data):
        own, = data["earlier_today"]["own"]
        assert own["at"] == "00:00:00" and "午夜后" in own["previous_reply"]
        assert not data["earlier_today"]["room"]
        return select(own)
    draft = await scene.send([], choose, note="临时无法取回群记录。")
    assert draft.metrics["history_count"] == 0 and draft.metrics["earlier_count"] == 1
    assert all(term not in str(scene.prompts) for term in ("昨晚", "不确定的本地", "其他成员的本地", "旧昵称",
                                                        "残缺回答", "未来的回答"))
    assert "午夜后的答案" in scene.prompts[-1]


async def test_omitted_live_messages_still_available_but_not_sent_on_topic_switch_or_selector_failure(scene):
    rows = [message(i,201,f"前面说过的条件{i}",NOW-300+i) for i in range(1,10)]
    def switch(data):
        assert len(data["own"]) == 9 and "earlier_today" not in data
        assert [r["utterance"].split()[0] for r in data["own"]] == [f"M{i}" for i in range(1,10)]
        return {"context_ids":[], "personal":"none", "evidence":"given"}
    await scene.send(rows, switch, text="不谈这些了")
    assert "前面说过的条件" not in scene.prompts[-1]
    before = pair(30,201,"白天跑了十圈","白天的回答")
    draft = await scene.send([*before,*rows],lambda d:None)
    assert "白天的回答" not in scene.prompts[-1] and not draft.metrics["earlier_selected"]


async def test_more_than_three_verified_pairs_keep_their_distinct_results_once_each(scene):
    rows = []
    for i in range(5):
        rows.extend(pair(10+i*2, 201, "再给个名字", f"命名方案{i}", NOW - 300 + i*20))
    rows.append(message(30, 201, "再给个名字", NOW - 30))

    def choose(data):
        current = data["own"]
        extra = data["earlier_today"]["own"]
        assert len(current) == 4 and len(extra) == 2
        assert sum("previous_reply" in r for r in current + extra) == 5
        assert all(str(data).count(f"命名方案{i}") == 1 for i in range(5))
        return select(extra[0])

    await scene.send(rows, choose)
    assert "命名方案0" in scene.prompts[-1] and "命名方案4" not in scene.prompts[-1]


async def test_archive_excludes_yesterday_even_when_calendar_day_is_less_than_24_hours_ago(scene):
    early = pair(1,201,"之前那条","昨天的另一件事",DAY-1800)
    today = pair(4,201,"早上第一项","凌晨零点的提议",DAY)
    def choose(data):
        assert "昨天" not in str(data)
        own, = data["earlier_today"]["own"]
        assert own['at'] == '00:00:05'
        return select(own)
    draft = await scene.send([*early,*today],choose,at=DAY+3600)
    assert "凌晨零点" in scene.prompts[-1]
    assert draft.metrics["history_count"] == 4 and draft.metrics["today_count"] == 2


async def test_room_material_must_be_authorized_by_selection_and_cannot_become_my_memory(scene):
    rows = pair(30,202,"给我的选项呢","他人的旧方案")
    def choose(data):
        room, = data["earlier_today"]["room"]
        return {**select(room),"use_room":True,"personal":"memory"}
    await scene.send(rows, choose)
    assert "他人的旧方案" not in scene.prompts[-1]
    await scene.send(rows, lambda data: {**select(data["earlier_today"]["room"][0]),"use_room":True})
    assert "他人的旧方案" in scene.prompts[-1]


async def test_reset_still_blocks_automatic_reimport_of_earlier_same_day_qa(scene):
    client = GroupHistoryClient(scene.s, scene.db)
    raw = []
    for item in [*pair(1,201,"上午约定","上午的旧方案"), message(3,201,"#memory reset me",NOON+60)]:
        uid = item["speaker_id"]
        segments = [{"type":"text","data":{"text":item["text"]}}]
        if item["reply_to_message_id"]:
            segments.insert(0, {"type":"reply","data":{"id":item["reply_to_message_id"]}})
        raw.append(dict(self_id=800,message_id=item["message_id"],message_type="group",group_id=100,
                        user_id=uid,time=item["time"],sender={"user_id":uid},message=segments))
    scene.seed(stored(1,text="上午的旧方案"))
    await scene.chat.clear_member(GROUP,201,message_id=3)
    await scene.send(client._parse(GROUP,raw,None,NOW))
    assert not scene.calls and "上午的旧方案" not in scene.prompts[-1]


def legacy_wire(uid,mid,text,stamp,parent=None,group=100):
    parts = [{"type":"text","data":{"text":text}}]
    if parent:
        parts.insert(0,{"type":"reply","data":{"id":str(parent)}})
    return dict(self_id=800,group_id=group,message_id=mid,user_id=uid,message_type="group",time=stamp,
                sender={"user_id":uid,"nickname":"同名"},message=parts)


def verifier(scene,rows):
    cfg=scene.s.model_copy(update={"onebot_access_token":SecretStr("fake"),
                                    "qq_protocol_backend":"neronet","group_context_enabled":True,
                                    "napcat_http_url":"http://127.0.0.1:1"})
    fake=SimpleNamespace(call=AsyncMock(return_value={"messages":rows}))
    return GroupHistoryClient(cfg,scene.db,napcat=fake)


async def test_proof_for_pre_receipt_turn_outside_page_does_not_import_siblings_or_change_storage(scene):
    entries=stored(3,receipt=False,text="之前的选择是青竹。")
    scene.seed(entries)
    client=verifier(scene,[legacy_wire(201,3,"请替我选一项",NOON-5),
                           legacy_wire(202,4,"绝不外带的插话",NOON-2),
                           legacy_wire(800,5,"之前的选择是青竹。",NOON,3)])
    page=(message(6,202,"现在说的",NOW-60),)
    ctx=GroupContext(GROUP.key,page,as_of=NOW,verify_earlier=client.verify_earlier)
    async def select_old(messages,**kw):
        assert "绝不外带" not in str(messages)
        data=json.loads(messages[-1]["content"])
        row, = data["earlier_today"]["own"]
        assert "青竹" in row["previous_reply"]
        return {"content":json.dumps(select(row))}
    scene.chat.llm.complete_message=select_old
    scene.chat.llm.complete=AsyncMock(return_value="青竹。")
    await scene.chat.reply(GROUP,201,"同名","你之前的选择呢",group_context=ctx,defer_commit=True)
    assert "青竹" in str(scene.chat.llm.complete.await_args)
    assert "绝不外带" not in str(scene.chat.llm.complete.await_args)
    client.napcat.call.assert_awaited_once_with("get_group_msg_history",
        {"group_id":"100","count":12,"message_id":3,"reverse_order":False})
    with scene.db.transaction() as conn:
        assert json.loads(conn.execute("SELECT messages FROM conversations").fetchone()[0]) == entries


@pytest.mark.parametrize("case",["other_author","other_group","wrong_target","wrong_sender","changed",
                                 "after","duplicate","denied","wrong_bot","expired"])
async def test_bad_proof_never_confirms_unacknowledged_legacy_answer(scene,case):
    old=stored(3,receipt=False,text="相同正文",at=DAY-10 if case=="expired" else NOON)
    first=legacy_wire(202 if case=="other_author" else 201,3,"请替我选一项",NOON-5)
    reply=legacy_wire(801 if case=="wrong_sender" else 800,4,"不同" if case=="changed" else "相同正文",
                      NOW+5 if case=="after" else NOON,5 if case=="wrong_target" else 3,
                      101 if case=="other_group" else 100)
    if case=="wrong_bot":
        reply["self_id"]=801
    rows=[first,reply]+([{**reply,"message_id":9}] if case=="duplicate" else [])
    client=verifier(scene,rows)
    validated=await client.verify_earlier(GROUP,201,old,({"time":NOW-50},),NOW,lambda:case!="denied")
    assert validated==old and not old[1].get("message_id")
    if case in ("denied","expired"):
        client.napcat.call.assert_not_awaited()
