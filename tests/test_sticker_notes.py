import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import httpx
from PIL import Image

from apps.qqbot.router import Request
from apps.qqbot.transport import send_reply
from packages.core.chat import ConversationScope
from packages.core.chat_delivery import DeliveryLog
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import SendRejected
from packages.core.llm import LLMClient, LLMContentBlocked
from packages.core.profile_memory import ProfileError
from packages.core.stickers import StickerService
from packages.core.sticker_notes import DescriptionWorker, validate_description


def description(title="庆祝猫咪",meaning="真心庆祝成功",**changes):
    return {"usable":True,"mood":"开心","title":title,"visual":"一只卡通猫抬头微笑，双爪举起。",
            "visible_text":"终于成功了","meaning":meaning,"use_cases":["完成困难任务后庆祝","收到好消息"],
            "avoid_cases":["对方认真诉说失败","严肃排错过程"],"style":"轻松、真诚，语气中等",
            "keywords":["成功","庆祝","任务完成","得意"],"uncertainty":"",**changes}


@pytest.fixture
def env(tmp_path):
    s=Settings(_env_file=None,data_dir=tmp_path,bot_qq=800,owner_qq=900,allowed_groups="101,102")
    db=Database(s.database_path)
    now=[2000000000.0]
    vision=SimpleNamespace(configured=True,describe=AsyncMock(return_value=description()))
    service=StickerService(s,db,vision=vision,clock=lambda:now[0])
    llm=SimpleNamespace(configured=True,complete=AsyncMock())
    service.auto.llm=llm
    return SimpleNamespace(s=s,db=db,now=now,service=service,notes=service.notes,vision=vision,llm=llm)


def image(color):
    output=io.BytesIO()
    Image.new("RGB",(32,32),color).save(output,format="PNG")
    return output.getvalue()


def add(e,color="green",scope="800:global",*,ready=True,meta=None):
    with e.db.transaction() as conn:
        identifier=e.service._save(conn,scope,"测试图片","开心",True,image=image(color))
        digest=conn.execute("SELECT digest FROM sticker_assets WHERE id=?",(identifier,)).fetchone()[0]
        if ready:
            e.notes.generated(conn,digest,meta or description(),model="test-vision")
    return identifier


def request(mid=1,text="我代码终于跑通了！",group=101):
    return Request(800,201,"group",group,text,message_id=mid,sticker_context={"has_images":False,"recent":[]})


def decision(e,identifier):
    e.llm.complete.return_value=json.dumps({"asset_id":identifier,"reason":"matched"})


def test_annotation_schema_and_partial_manual_validation():
    assert validate_description(description())["meaning"]=="真心庆祝成功"
    assert validate_description(description(mood="疑惑"))["mood"]==""
    for change in ({"usable":"true"},{"mood":[]},{"use_cases":[]},{"visual":""}):
        with pytest.raises(ProfileError):
            validate_description(description(**change))
    assert validate_description({"meaning":"人工补充"},generated=False)=={"meaning":"人工补充"}


async def test_shared_visual_description_scoped_manual_overrides_and_revision(env):
    e=env
    first=add(e,ready=False)
    second=add(e,scope="800:group:101",ready=False)
    await DescriptionWorker(e.notes,e.vision).tick()
    e.vision.describe.assert_awaited_once()
    current=e.notes.detail(first)
    e.notes.save(first,{"meaning":"主人补充：用于熟人嘴硬"},True,current["revision"],"manual-edit-1")
    assert e.notes.detail(second)["effective"]["meaning"]=="真心庆祝成功"
    assert e.notes.enqueue([first],retry=True)["queued"]==1
    e.vision.describe.return_value=description(meaning="更新后的自动描述")
    await e.service.description_worker.tick()
    assert e.notes.detail(first)["effective"]["meaning"]=="主人补充：用于熟人嘴硬"
    assert e.notes.detail(second)["effective"]["meaning"]=="更新后的自动描述"
    with pytest.raises(ProfileError,match="已更新"):
        e.notes.save(first,{"meaning":"旧页面"},True,current["revision"],"manual-edit-2")
    assert e.notes.list("主人补充")["total"]==1


async def test_annotation_pause_retry_and_revoke_during_model_call(env):
    e=env
    identifier=add(e,scope="800:group:101",ready=False)
    e.notes.pause(True)
    await e.service.description_worker.tick()
    e.vision.describe.assert_not_awaited()
    e.notes.pause(False)
    e.vision.describe.side_effect=TimeoutError()
    for _ in range(3):
        await e.service.description_worker.tick()
        e.now[0]+=301
    assert e.notes.detail(identifier)["status"]=="failed"
    e.notes.enqueue([identifier])
    async def revoke(data):
        e.db.set_state("access","groups",[102])
        return description()
    e.vision.describe.side_effect=revoke
    await e.service.description_worker.tick()
    with pytest.raises(ProfileError):
        e.notes.detail(identifier)
    with e.db.connect() as conn:
        assert conn.execute("SELECT status FROM sticker_descriptions").fetchone()[0]!="ready"


async def test_text_receipt_precedes_exact_id_selection_and_image_receipt_updates_cooldown(env):
    e=env
    wrong=add(e,"red",meta=description("反讽鼓掌","假装赞同，实际讽刺"))
    right=add(e,"green")
    events=[]
    async def choose(messages,**kwargs):
        assert events==["text"]
        payload=json.loads(messages[1]["content"])
        assert {item["id"] for item in payload["candidates"]}=={wrong,right}
        assert any(item["meaning"]=="假装赞同，实际讽刺" for item in payload["candidates"])
        return json.dumps({"asset_id":right,"reason":"matched"})
    e.llm.complete.side_effect=choose
    async def send(message,**kwargs):
        kind=message[0].type
        events.append(kind)
        if kind=="image":
            with e.db.connect() as conn:
                assert not conn.execute("SELECT 1 FROM sticker_cooldown").fetchone()
        return {"message_id":100+len(events)}
    req=request()
    report=await send_reply(DeliveryLog(e.db),ConversationScope(800,"group",101),req,"总算跑通了，这回可以得意一下。",send,lambda:True,
                            after_text=e.service.auto.for_turn(req))
    assert events==["text","image"] and report.state=="sent" and report.optional_state=="sent"
    with e.db.connect() as conn:
        selected=conn.execute("SELECT * FROM sticker_auto_decisions").fetchone()
        assert selected["asset_id"]==right and selected["receipt"]=="102" and selected["status"]=="sent"
        assert conn.execute("SELECT picked_at FROM sticker_cooldown").fetchone()[0]==e.now[0]
        assert conn.execute("SELECT picked_at FROM sticker_assets WHERE id=?",(wrong,)).fetchone()[0]==0


@pytest.mark.parametrize("kind",["body_rejected","selector_timeout","lost_image_receipt"])
async def test_optional_failures_never_fail_or_duplicate_confirmed_text(env,kind):
    e=env
    identifier=add(e)
    decision(e,identifier)
    calls=[]
    async def send(message,**kwargs):
        calls.append(message[0].type)
        if kind=="body_rejected":
            raise SendRejected()
        if message[0].type=="image":
            return None
        return {"message_id":55}
    if kind=="selector_timeout":
        e.llm.complete.side_effect=TimeoutError()
    req=request()
    log=DeliveryLog(e.db)
    report=await send_reply(log,ConversationScope(800,"group",101),req,"这下终于可以庆祝了。",send,lambda:True,after_text=e.service.auto.for_turn(req))
    assert report.state==("failed" if kind=="body_rejected" else "sent")
    if kind=="body_rejected":
        e.llm.complete.assert_not_awaited()
    elif kind=="lost_image_receipt":
        assert report.optional_state=="uncertain"
    assert await send_reply(log,ConversationScope(800,"group",101),req,"重复请求",send,lambda:True,after_text=e.service.auto.for_turn(req)) is None
    assert calls==(["text","image"] if kind=="lost_image_receipt" else ["text"])
    with e.db.connect() as conn:
        assert not conn.execute("SELECT 1 FROM sticker_cooldown").fetchone()


@pytest.mark.parametrize("message",["请认真输出 JSON", "不要发表情，直接说结果", "```python\nprint(1)\n```"])
async def test_explicit_plain_or_structured_requests_do_not_spend_selection_calls(env,message):
    e=env
    add(e)
    assert await e.service.auto.choose(request(text=message),"已处理。","formal-request",{}) is None
    e.llm.complete.assert_not_awaited()


async def test_picture_inputs_and_technical_banter_are_eligible_but_foreign_ids_are_not(env):
    e=env
    available=add(e)
    foreign=add(e,"blue",scope="800:group:999")
    req=request(text="笑死，这接口又炸了")
    req.sticker_context={"has_images":True}
    decision(e,foreign)
    assert await e.service.auto.choose(req,"它是真会挑时候摆烂。","wrong-id",req.sticker_context) is None
    assert e.llm.complete.await_count==1
    decision(e,available)
    selected=await e.service.auto.choose(req,"它是真会挑时候摆烂。","right-id",req.sticker_context)
    assert selected.asset_id==available
    detail=e.notes.detail(available)
    e.notes.save(available,{},False,detail["revision"],"disable-picture")
    assert not e.service.auto.current(req,selected)


async def test_moderate_frequency_and_reservation_do_not_change_chat_schedule(env):
    e=env
    identifier=add(e)
    decision(e,identifier)
    first=await e.service.auto.choose(request(),"终于成功了！","one",{})
    assert first is not None
    assert await e.service.auto.choose(request(2),"也太巧了。","two",{}) is None
    e.service.auto.finish(first,"sent","55")
    e.now[0]+=31
    e.notes.set_policy(101,True,"restrained")
    assert await e.service.auto.choose(request(3),"好耶。","three",{}) is None
    assert e.db.get_state("autoreply","101") is None


async def test_restart_marks_inflight_image_uncertain_without_replaying_or_counting_success(env):
    e=env
    identifier=add(e)
    decision(e,identifier)
    choice=await e.service.auto.choose(request(),"好耶，终于成功！","interrupted",{})
    assert choice is not None
    e.service.auto.recover()
    with e.db.connect() as conn:
        assert conn.execute("SELECT status FROM sticker_auto_decisions").fetchone()[0]=="uncertain"
        assert not conn.execute("SELECT 1 FROM sticker_cooldown").fetchone()
        assert conn.execute("SELECT 1 FROM sticker_recent").fetchone()
        assert not conn.execute("SELECT 1 FROM sticker_auto_leases").fetchone()
    assert await e.service.auto.choose(request(),"好耶，终于成功！","interrupted",{}) is None
    assert e.llm.complete.await_count==1


async def test_provider_material_rejection_is_redacted_and_not_automatically_retried(env):
    e=env
    settings=e.s.model_copy(update={"llm_base_url":"https://models.example","llm_model":"synthetic"})
    client=LLMClient(settings,transport=httpx.MockTransport(lambda req:httpx.Response(400,json={
        "error":{"code":"data_inspection_failed","message":"sensitive-provider-detail"}})))
    with pytest.raises(LLMContentBlocked) as exc:
        await client.complete([{"role":"user","content":"synthetic"}])
    assert "sensitive" not in str(exc.value)
    identifier=add(e,ready=False)
    e.vision.describe.side_effect=LLMContentBlocked("blocked")
    await e.service.description_worker.tick()
    await e.service.description_worker.tick()
    assert e.notes.detail(identifier)["status"]=="needs_review"
    assert e.notes.detail(identifier)["automatic"]["usable"] is False
    e.vision.describe.assert_awaited_once()

