import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.router import Request, Router
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.napcat import SendUncertain
from packages.core.notifications import Dispatcher
from packages.core.tibo import TiboService, delivery_allowed
from packages.core.tibo_announcements import TiboClassificationUnavailable, classify_posts, event_time_beijing, format_notice
from packages.core.tibo_feed import TiboPost, TiboSourceUnavailable, Timeline

NOW = datetime(2030,1,2,6,0,tzinfo=timezone.utc).timestamp()


def post(stamp, text="Reset landing tomorrow by 4pm PST."):
    return TiboPost(str((int(stamp*1000)-1288834974657) << 22),text,stamp)


def decision(item, *, notify=True):
    if not notify:
        return {"id":item.id,"notify":False}
    return {"id":item.id,"notify":True,"kind":"usage_reset","phase":"scheduled",
            "summary":"已预告将重置使用额度。","evidence":item.text,
            "timing_quote":"tomorrow by 4pm PST"}


def make(tmp_path):
    settings = Settings(_env_file=None,data_dir=tmp_path,bot_qq=800,owner_qq=900,allowed_groups="101,102")
    db = Database(settings.database_path)
    clock = [NOW]
    source = SimpleNamespace(fetch=AsyncMock(return_value=Timeline((post(NOW-60),),"nitter.cf")))
    llm = SimpleNamespace(configured=True,complete=AsyncMock())
    service = TiboService(settings,db,source=source,llm_getter=llm,clock=lambda:clock[0])
    return settings,db,clock,source,llm,service


def queue(db):
    with db.connect() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM outbox WHERE dedupe_key LIKE 'tibo:%' ORDER BY id")]


async def initialize(service):
    service.subscribe([101])
    assert await service.tick() == "ok"


async def publish(env):
    _,_,clock,source,llm,service = env
    item = post(NOW+120)
    source.fetch.return_value = Timeline((post(NOW-60),item),"nitter.cf")
    llm.complete.return_value = json.dumps({"items":[decision(item)]},ensure_ascii=False)
    clock[0] = NOW+300
    assert await service.tick() == "queued"
    return item


@pytest.mark.parametrize("phrase,stamp,expected", [
    ("tomorrow by 4pm PST",NOW,"不晚于 2030-01-03 08:00（北京时间）"),
    ("today around 4pm PDT",datetime(2030,7,2,5,0,tzinfo=timezone.utc).timestamp(),"约 2030-07-02 07:00（北京时间）"),
    ("2030-07-02 16:00 PT",NOW,"2030-07-03 07:00（北京时间）"),
    ("2030-01-02 16:00 UTC",NOW,"2030-01-03 00:00（北京时间）"),
    ("2030-01-02 16:00 GMT+08:00",NOW,"2030-01-02 16:00（北京时间）"),
    ("明天 16:00 北京时间",NOW,"2030-01-03 16:00（北京时间）"),
    ("tomorrow by EOD",NOW,""), ("tomorrow 4pm",NOW,""),
    ("today 4pm CST",NOW,""), ("tomorrow 25:00 PST",NOW,""),
    ("2030-03-10 02:30 PT",NOW,""), ("2030-11-03 01:30 PT",NOW,""),
])
def test_beijing_conversion_with_cross_date_dst_and_unknown_times(phrase,stamp,expected):
    assert event_time_beijing(phrase,stamp) == expected


async def test_classifier_validates_ids_evidence_and_separates_quote_context():
    item = post(NOW)
    llm = SimpleNamespace(complete=AsyncMock(return_value=json.dumps({"items":[decision(item)]})))
    result = await classify_posts(llm,[item],recent_announcements=[{"summary":"旧公告"}])
    body = format_notice(item,result[item.id])
    assert "2030-01-02 14:00（北京时间）" in body
    assert "2030-01-03 08:00（北京时间）" in body and "PST" not in body
    payload = json.loads(llm.complete.await_args.args[0][1]["content"])
    assert payload["targets"][0]["published_at_utc"].endswith("+00:00")
    assert payload["recent_announcements"] == [{"summary":"旧公告"}]
    for bad in [[], {"items":[]}, {"items":[{**decision(item),"id":"wrong"}]},
                {"items":[{**decision(item),"evidence":"unsupported announcement"}]},
                {"items":[{**decision(item),"timing_quote":"tomorrow 1pm PDT"}]}]:
        llm.complete.return_value = json.dumps(bad)
        with pytest.raises(TiboClassificationUnavailable):
            await classify_posts(llm,[item])


async def test_original_timezone_in_summary_is_rewritten_before_beijing_notice():
    item = post(NOW)
    raw = {**decision(item),"summary":"将在明天下午4点（PST）前完成使用额度重置。"}
    llm = SimpleNamespace(complete=AsyncMock(side_effect=[
        json.dumps({"items":[raw]},ensure_ascii=False),
        json.dumps({"summaries":[{"id":item.id,"summary":"已预告将完成使用额度重置。"}]},ensure_ascii=False),
    ]))
    result = await classify_posts(llm,[item])
    body = format_notice(item,result[item.id])
    assert "2030-01-03 08:00（北京时间）" in body
    assert "PST" not in body and "明天" not in body and "下午4点" not in body
    assert llm.complete.await_count == 2
    llm.complete.side_effect = [json.dumps({"items":[raw]},ensure_ascii=False),
                                json.dumps({"summaries":[{"id":item.id,"summary":raw["summary"]}]},ensure_ascii=False)]
    with pytest.raises(TiboClassificationUnavailable):
        await classify_posts(llm,[item])


async def test_incomplete_posts_cannot_be_turned_into_notices_by_model():
    original = post(NOW)
    item = TiboPost(original.id,original.text,original.published_at,truncated=True)
    llm = SimpleNamespace(complete=AsyncMock(return_value=json.dumps({"items":[decision(item)]})))
    assert (await classify_posts(llm,[item]))[item.id] == {"notify":False}


async def test_no_groups_and_disabled_feature_do_not_fetch_or_spend_model_calls(tmp_path):
    _,db,_,source,llm,service = make(tmp_path)
    assert await service.tick() == "idle"
    service.subscribe([101])
    db.set_state("features","tibo",False)
    assert await service.tick(force=True) == "disabled"
    source.fetch.assert_not_awaited()
    llm.complete.assert_not_awaited()


async def test_first_poll_is_quiet_and_new_post_is_persistently_deduplicated(tmp_path):
    env = make(tmp_path)
    settings,db,clock,source,llm,service = env
    await initialize(service)
    assert queue(db) == []
    llm.complete.assert_not_awaited()
    await publish(env)
    assert len(queue(db)) == 1 and queue(db)[0]["target_id"] == 101
    assert "北京时间" in queue(db)[0]["body"]
    clock[0] += 300
    await service.tick()
    restarted = TiboService(settings,db,source=source,llm_getter=llm,clock=lambda:clock[0])
    await restarted.tick(force=True)
    assert len(queue(db)) == 1 and llm.complete.await_count == 1


async def test_new_group_does_not_receive_previous_group_history(tmp_path):
    env = make(tmp_path)
    _,db,clock,source,llm,service = env
    await initialize(service)
    await publish(env)
    service.subscribe([102])
    await service.tick(force=True)
    assert [row["target_id"] for row in queue(db)] == [101]
    later = post(NOW+500)
    clock[0] = NOW+600
    source.fetch.return_value = Timeline((post(NOW-60),post(NOW+120),later),"nitter.cf")
    llm.complete.return_value = json.dumps({"items":[decision(later)]})
    await service.tick(force=True)
    assert [row["target_id"] for row in queue(db)] == [101,101,102]


async def test_source_failure_does_not_create_baseline_and_classifier_failure_retries(tmp_path):
    env = make(tmp_path)
    _,db,clock,source,llm,service = env
    service.subscribe([101])
    source.fetch.side_effect = TiboSourceUnavailable("unavailable")
    assert await service.tick() == "source_error"
    assert service.status()["groups"][0]["baseline_id"] is None
    source.fetch.side_effect = None
    await service.tick(force=True)
    item = post(NOW+120)
    source.fetch.return_value = Timeline((item,),"nitter.cf")
    clock[0] = NOW+300
    llm.complete.return_value = "not json"
    assert await service.tick() == "model_error" and queue(db) == []
    llm.complete.return_value = json.dumps({"items":[decision(item)]})
    assert await service.tick(force=True) == "queued"
    assert len(queue(db)) == 1


@pytest.mark.parametrize("revoke", ["unsubscribe","feature","allowlist"])
async def test_permissions_are_rechecked_after_model_work(tmp_path,revoke):
    env = make(tmp_path)
    _,db,clock,source,llm,service = env
    await initialize(service)
    item = post(NOW+120)
    source.fetch.return_value = Timeline((item,),"nitter.cf")
    clock[0] = NOW+300
    def complete(*args,**kwargs):
        if revoke == "unsubscribe":
            service.unsubscribe_group(101)
        elif revoke == "feature":
            db.set_state("features","tibo",False)
        else:
            db.set_state("access","groups",[])
        return json.dumps({"items":[decision(item)]})
    llm.complete.side_effect = complete
    await service.tick()
    assert queue(db) == []


async def test_dispatcher_sends_only_registered_current_subscription_and_never_replays_uncertain(tmp_path):
    env = make(tmp_path)
    settings,db,clock,source,llm,service = env
    await initialize(service)
    await publish(env)
    row = queue(db)[0]
    assert delivery_allowed(settings,db,row)
    assert not delivery_allowed(settings,db,{**row,"target_id":102})
    assert not delivery_allowed(settings,db,{**row,"body":"forged notice"})
    client = SimpleNamespace(ready=AsyncMock(return_value=True),send=AsyncMock(side_effect=SendUncertain("missing receipt")))
    await Dispatcher(settings,db,client).tick()
    assert queue(db)[0]["status"] == "uncertain"
    client.send.side_effect = None
    client.send.return_value = {"message_id":9001}
    await service.tick(force=True)
    await Dispatcher(settings,db,client).tick()
    assert client.send.await_count == 1
    assert service.unsubscribe_group(101)
    assert not delivery_allowed(settings,db,row)


async def test_unsubscribe_cancels_queued_notice_before_transport(tmp_path):
    env = make(tmp_path)
    settings,db,_,_,_,service = env
    await initialize(service)
    await publish(env)
    service.unsubscribe_group(101)
    client = SimpleNamespace(ready=AsyncMock(return_value=True),send=AsyncMock())
    await Dispatcher(settings,db,client).tick()
    assert queue(db)[0]["status"] == "cancelled"
    client.send.assert_not_awaited()


async def test_owner_commands_allowlist_and_group_removal(tmp_path):
    settings,db,_,_,_,_ = make(tmp_path)
    router = Router(settings,db,llm=SimpleNamespace(configured=False))
    async def ask(text,user=900,kind="private",target=None):
        return await router.handle(Request(800,user,kind,target or user,text))
    assert "首次" in await ask("#tibo 订阅 101")
    assert "101" in await ask("#tibo 列表")
    assert "未获准" in await ask("#tibo 订阅 102 999")
    assert [row["group_id"] for row in router.tibo.status()["groups"]] == [101]
    assert await ask("#tibo 订阅 102",user=901) is None
    await ask("#tibo 订阅 102",user=901,kind="group",target=101)
    assert [row["group_id"] for row in router.tibo.status()["groups"]] == [101]
    assert "关闭" in await ask("#feature tibo off")
    assert "已关闭" in await ask("#tibo 状态")
    await ask("#group remove 101")
    with db.connect() as conn:
        assert conn.execute("SELECT 1 FROM tibo_subscriptions").fetchone() is None


async def test_explicit_backfill_uses_beijing_day_and_preserves_baseline_and_deduplication(tmp_path):
    settings,db,clock,source,llm,service = make(tmp_path)
    service.subscribe([101,102])
    today,noise = post(NOW-60),post(NOW-30,"What would make you switch?")
    midnight = datetime(2030,1,1,16,0,tzinfo=timezone.utc).timestamp()
    source.fetch.return_value = Timeline((post(midnight-1),post(midnight),today,noise,post(NOW+60)),"nitter.cf")
    await service.tick()
    original = service.status()["groups"]
    assert queue(db) == []
    boundary = post(midnight)
    llm.complete.return_value = json.dumps({"items":[decision(boundary),decision(today),decision(noise,notify=False)]})
    result = await service.backfill_today()
    assert result == {"state":"queued","posts":3,"announcements":2,"groups":2,"queued":4}
    assert service.status()["groups"] == original
    assert all(delivery_allowed(settings,db,row) for row in queue(db))
    assert {row["target_id"] for row in queue(db)} == {101,102}
    restarted = TiboService(settings,db,source=source,llm_getter=llm,clock=lambda:clock[0])
    assert (await restarted.backfill_today())["queued"] == 0
    await restarted.tick(force=True)
    assert len(queue(db)) == 4 and llm.complete.await_count == 1
    # The explicit grant is still limited to its source body and original subscription.
    row = queue(db)[0]
    assert not delivery_allowed(settings,db,{**row,"body":"forged notice"})
    service.unsubscribe_group(row["target_id"])
    clock[0] += 1
    service.subscribe([row["target_id"]])
    assert not delivery_allowed(settings,db,row)


async def test_group_backfill_does_not_send_to_other_subscribed_group(tmp_path):
    settings,db,clock,source,llm,service = make(tmp_path)
    service.subscribe([101,102])
    today = post(NOW-60)
    source.fetch.return_value = Timeline((today,),"nitter.cf")
    llm.complete.return_value = json.dumps({"items":[decision(today)]})
    result = await service.backfill_today(groups=[101])
    assert result["groups"] == 1 and result["queued"] == 1
    assert {row["target_id"] for row in queue(db)} == {101}
    assert (await service.backfill_today(groups=[101]))["queued"] == 0
    assert (await service.backfill_today(groups=[102]))["queued"] == 1
    assert {row["target_id"] for row in queue(db)} == {101,102}
    assert all(delivery_allowed(settings,db,row) for row in queue(db))


@pytest.mark.parametrize("revoke", ["unsubscribe","feature","allowlist","replace_subscription"])
async def test_backfill_rechecks_request_recipients_after_classification(tmp_path,revoke):
    _,db,clock,source,llm,service = make(tmp_path)
    await initialize(service)
    item = source.fetch.return_value.posts[0]
    def complete(*args,**kwargs):
        if revoke in {"unsubscribe","replace_subscription"}:
            service.unsubscribe_group(101)
            if revoke == "replace_subscription":
                clock[0] += 1
                service.subscribe([101])
        elif revoke == "feature":
            db.set_state("features","tibo",False)
        else:
            db.set_state("access","groups",[])
        if revoke != "allowlist":
            service.subscribe([102])
        return json.dumps({"items":[decision(item)]})
    llm.complete.side_effect = complete
    await service.backfill_today()
    assert queue(db) == []


async def test_backfill_source_or_model_failure_never_queues_partial_notices(tmp_path):
    _,db,_,source,llm,service = make(tmp_path)
    assert (await service.backfill_today())["state"] == "idle"
    source.fetch.assert_not_awaited()
    service.subscribe([101])
    db.set_state("features","tibo",False)
    assert (await service.backfill_today())["state"] == "disabled"
    source.fetch.assert_not_awaited()
    db.set_state("features","tibo",True)
    source.fetch.side_effect = TiboSourceUnavailable("unavailable")
    assert (await service.backfill_today())["state"] == "source_error"
    source.fetch.side_effect = None
    llm.complete.return_value = "invalid json"
    assert (await service.backfill_today())["state"] == "model_error"
    assert queue(db) == []


async def test_backfilled_notice_uses_real_dispatcher_receipts_and_never_replays_uncertain(tmp_path):
    settings,db,_,source,llm,service = make(tmp_path)
    await initialize(service)
    item = source.fetch.return_value.posts[0]
    llm.complete.return_value = json.dumps({"items":[decision(item)]})
    await service.backfill_today()
    client = SimpleNamespace(ready=AsyncMock(return_value=True),send=AsyncMock(side_effect=SendUncertain("missing receipt")))
    await Dispatcher(settings,db,client).tick()
    assert queue(db)[0]["status"] == "uncertain"
    await service.backfill_today()
    client.send.side_effect = None
    client.send.return_value = {"message_id":9001}
    await Dispatcher(settings,db,client).tick()
    assert client.send.await_count == 1


async def test_backfill_command_is_owner_private_only(tmp_path):
    settings,db,_,_,_,_ = make(tmp_path)
    router = Router(settings,db,llm=SimpleNamespace(configured=False))
    router.tibo.backfill_today = AsyncMock(return_value={"state":"queued","posts":4,"announcements":2,"groups":2,"queued":4})
    assert await router.handle(Request(800,901,"private",901,"#tibo 补发今天")) is None
    await router.handle(Request(800,900,"group",101,"#tibo 补发今天"))
    router.tibo.backfill_today.assert_not_awaited()
    reply = await router.handle(Request(800,900,"private",900,"#tibo 补发今天"))
    assert "北京时间今天" in reply and "新增排队 4 条" in reply
    router.tibo.backfill_today.assert_awaited_once()
