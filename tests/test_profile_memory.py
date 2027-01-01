import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from apps.qqbot.router import Request, Router
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.group_profiles import GroupProfileStore
from packages.core.profile_memory import ProfileError
from packages.core.profile_learning import ProfileLearner
from packages.core.profile_dialogue import handle_profile_request


@pytest.fixture
def env(tmp_path):
    settings=Settings(_env_file=None,data_dir=tmp_path,bot_qq=800,owner_qq=900,allowed_groups="101,102")
    db=Database(settings.database_path)
    profiles=GroupProfileStore(settings,db)
    profiles.import_bundle({"groups":{str(g):{"enabled":True,"members":[{"user_id":201,"nickname":"测试成员","aliases":["旧外号"],"bio":"喜欢游戏。使用 Python。"}]} for g in (101,102)}})
    now=[2000000000.0]
    memory=profiles.memory
    memory.clock=lambda:now[0]
    llm=SimpleNamespace(configured=True,complete=AsyncMock(return_value='{"items":[]}'))
    learner=ProfileLearner(memory,llm,clock=lambda:now[0])
    return SimpleNamespace(s=settings,db=db,profiles=profiles,m=memory,now=now,llm=llm,learner=learner)


def mutate(e,operation,payload,*,gid=101,uid=201,actor=900,revision=None,key=None):
    current=e.m.detail(gid,uid)["document"]["revision"] if uid else e.m.groups()[0]["revision"]
    return e.m.mutate(gid,uid,operation,payload,actor=actor,expected_revision=current if revision is None else revision,
                      operation_id=key or f"test-{operation}-{current}-{gid}-{uid}")


def test_manual_base_dynamic_override_revision_and_idempotency(env):
    e=env
    old=e.profiles.member(101,201)
    request={"topic":"games","kind":"fact","text":"已经不玩游戏。","replaces":["喜欢游戏。","旧外号"],"alias":"新称呼"}
    first=mutate(e,"upsert_fact",request,actor=900,revision=0,key="explicit-1")
    assert first==mutate(e,"upsert_fact",request,actor=900,revision=0,key="explicit-1")
    detail=e.m.detail(101,201)
    assert e.profiles.member(101,201)==old
    assert "喜欢游戏。" not in detail["effective"]["bio"] and "使用 Python。" in detail["effective"]["bio"]
    assert detail["effective"]["aliases"]==["新称呼"]
    assert e.m.detail(102,201)["document"]["facts"]==[]
    with pytest.raises(ProfileError,match="别处更新"):
        mutate(e,"upsert_base",{"bio":"旧页面覆盖"},revision=0)
    mutate(e,"restore_version",{"revision":0})
    assert e.m.detail(101,201)["effective"]["bio"]==old["bio"]


@pytest.mark.parametrize("gid,uid,actor,operation",[
    (999,201,900,"upsert_base"),
    (101,202,201,"upsert_fact"),
    (101,201,201,"upsert_fact"),
    (101,201,201,"delete_fact"),
    (101,201,201,"set_member_learning"),
    (101,201,201,"clear_dynamic"),
    (101,201,201,"upsert_base"),
    (101,0,201,"set_group_learning"),
])
def test_identity_and_group_boundaries(env,gid,uid,actor,operation):
    with pytest.raises(ProfileError) as exc:
        env.m.mutate(gid,uid,operation,{},actor=actor,expected_revision=0,operation_id="bad-scope")
    assert exc.value.status==403


def test_legacy_edits_are_versioned_and_do_not_overwrite_other_members(env):
    e=env
    e.profiles.set_bio(101,201,"管理员修改")
    e.profiles.add_alias(101,202,"新群友")
    e.profiles.set_kind(101,202,"bot")
    assert e.profiles.member(101,201)["bio"]=="管理员修改"
    assert len(e.m.history(101,201))==2
    assert e.profiles.is_bot(101,202)


def offer(e,mid,body,uid=201):
    e.learner.offer(Request(800,uid,"group",101,body,addressed=False,message_id=mid,nickname="测试成员",message_time=e.now[0]))


def learned(mid,quote,*,kind="fact",topic="editor",value="偏好 Vim。",member_id="member_1"):
    return {"user_id":member_id,"topic":topic,"kind":kind,"text":value,"evidence":[{"message_id":str(mid),"quote":quote}]}


async def test_unaddressed_learning_is_deduplicated_evidenced_and_rate_limited(env):
    e=env
    offer(e,1,"我一直使用 Vim")
    offer(e,1,"我一直使用 Vim")
    e.llm.complete.return_value=json.dumps({"items":[learned(1,"我一直使用 Vim")]})
    await e.learner.tick()
    detail=e.m.detail(101,201)
    assert len(detail["document"]["facts"])==1
    assert detail["document"]["facts"][0]["evidence"][0]["message_id"]=="1"
    assert "偏好 Vim" in detail["effective"]["bio"]
    offer(e,2,"还在用 Vim")
    await e.learner.tick()
    assert e.llm.complete.await_count==1
    e.now[0]+=301
    e.llm.complete.return_value='{"items":[]}'
    await e.learner.tick()
    assert e.llm.complete.await_count==2


async def test_observations_need_independent_evidence_and_expire(env):
    e=env
    offer(e,1,"我又和阿明组队了")
    e.llm.complete.return_value=json.dumps({"items":[learned(1,"和阿明组队",kind="observation",topic="teammate",value="常与阿明组队。") ]})
    await e.learner.tick()
    assert "阿明" not in e.m.detail(101,201)["effective"]["bio"]
    e.now[0]+=301
    offer(e,2,"继续和阿明组队")
    e.llm.complete.return_value=json.dumps({"items":[learned(2,"和阿明组队",kind="observation",topic="teammate",value="常与阿明组队。") ]})
    await e.learner.tick()
    assert "阿明" in e.m.detail(101,201)["effective"]["bio"]
    e.now[0]+=91*86400
    assert "阿明" not in e.m.detail(101,201)["effective"]["bio"]


@pytest.mark.parametrize("bad",["fabricated","other_author"])
async def test_fabricated_or_wrong_author_evidence_is_rejected(env,bad):
    e=env
    offer(e,1,"使用 Vim",uid=202 if bad=="other_author" else 201)
    item=learned(1,"使用 Emacs" if bad=="fabricated" else "使用 Vim")
    e.llm.complete.return_value=json.dumps({"items":[item]})
    await e.learner.tick()
    assert e.m.detail(101,201)["document"]["facts"]==[]


@pytest.mark.parametrize("change",["edit","reset","group_reset","pause","remove"])
async def test_inflight_learning_never_restores_reset_or_overwrites_manual_work(env,change):
    e=env
    offer(e,1,"使用 Vim")
    async def complete(*args,**kwargs):
        if change=="edit":
            e.profiles.set_bio(101,201,"已更新人工简介")
        elif change=="reset":
            e.m.reset(101,201)
        elif change=="group_reset":
            e.m.reset(101)
        elif change=="pause":
            mutate(e,"set_member_learning",{"enabled":False})
        else:
            e.profiles.clear_group(101)
        return json.dumps({"items":[learned(1,"使用 Vim")]})
    e.llm.complete.side_effect=complete
    await e.learner.tick()
    assert e.m.detail(101,201)["document"]["facts"]==[]


async def test_explicit_correction_is_not_overwritten_by_background_learning(env):
    e=env
    mutate(e,"upsert_fact",{"topic":"editor","text":"偏好 Emacs。"},actor=900)
    e.now[0]+=1
    offer(e,1,"使用 Vim")
    e.llm.complete.return_value=json.dumps({"items":[learned(1,"使用 Vim")]})
    await e.learner.tick()
    assert e.m.detail(101,201)["document"]["facts"][0]["text"]=="偏好 Emacs。"


async def test_correction_can_replace_a_verified_dynamic_fragment_without_touching_base(env):
    e=env
    offer(e,1,"我使用 Vim")
    e.llm.complete.return_value=json.dumps({"items":[learned(1,"我使用 Vim")]})
    await e.learner.tick()
    original=e.profiles.member(101,201)
    mutate(e,"upsert_fact",{"topic":"new-editor","text":"已经改用 Emacs。","replaces":["偏好 Vim。"]},actor=900)
    detail=e.m.detail(101,201)
    assert len(detail["document"]["facts"])==1
    assert "Emacs" in detail["effective"]["bio"] and "Vim" not in detail["effective"]["bio"]
    assert e.profiles.member(101,201)==original


def test_literal_patch_preserves_unrelated_facts_and_rejects_ambiguous_old_text(env):
    e=env
    mutate(e,"upsert_fact",{"topic":"tools","text":"使用 Python 写脚本，编辑器偏好 Vim。"})
    identifier=e.m.detail(101,201)["document"]["facts"][0]["id"]
    mutate(e,"upsert_fact",{"id":identifier,"patch":{"old":"偏好 Vim","new":"改用 Emacs"}},actor=900)
    assert e.m.detail(101,201)["document"]["facts"][0]["text"]=="使用 Python 写脚本，编辑器改用 Emacs。"
    with pytest.raises(ProfileError,match="已变化"):
        mutate(e,"upsert_fact",{"id":identifier,"patch":{"old":"偏好 Vim","new":"使用其他编辑器"}},actor=900)


async def test_dialogue_uses_real_actor_and_commits_before_acknowledging(env):
    e=env
    router=Router(e.s,e.db,llm=e.llm)
    req=Request(800,900,"group",101,"记住 201 现在用 Emacs",message_id=1)
    e.llm.complete.return_value=json.dumps({"action":"upsert_fact","user_id":"201","evidence":req.text,
                                           "payload":{"topic":"editor","text":"偏好 Emacs。"}})
    reply=await handle_profile_request(router,req)
    assert "已经更正" in reply
    assert "Emacs" in router.chat.profiles.memory.detail(101,201)["effective"]["bio"]
    assert "不会重复" in await handle_profile_request(router,req)

    # Non-owner can still read their own profile
    member_req=Request(800,201,"group",101,"看看我的画像",message_id=2)
    e.llm.complete.return_value=json.dumps({"action":"show","user_id":"201","evidence":member_req.text,"payload":{}})
    shown=await handle_profile_request(router,member_req)
    assert "当前本群画像" in shown and "Emacs" in shown

    # Non-owner cannot read another member's profile
    other_show=Request(800,201,"group",101,"看看202画像",message_id=3)
    e.llm.complete.return_value=json.dumps({"action":"show","user_id":"202","evidence":other_show.text,"payload":{}})
    assert await handle_profile_request(router,other_show) is None


@pytest.mark.parametrize("action,target_uid,payload",[
    ("upsert_fact","201",{"topic":"editor","text":"改成记事本"}),
    ("upsert_fact","202",{"topic":"editor","text":"伪造他人画像"}),
    ("delete_fact","201",{"id":"any"}),
    ("set_member_learning","201",{"enabled":False}),
    ("clear_dynamic","201",{}),
])
async def test_non_owner_cannot_modify_profiles_via_dialogue(env,action,target_uid,payload):
    e=env
    mutate(e,"upsert_fact",{"topic":"editor","text":"保留 Emacs。"},actor=900)
    before=e.m.detail(101,201)["document"]["facts"]
    router=Router(e.s,e.db,llm=e.llm)
    req=Request(800,201,"group",101,"帮我修改一下画像",message_id=10)
    e.llm.complete.return_value=json.dumps({"action":action,"user_id":target_uid,"evidence":req.text,"payload":payload})
    reply=await handle_profile_request(router,req)
    assert reply=="群友画像仅限主人修改，你没有改动画像的权限。"
    assert e.m.detail(101,201)["document"]["facts"]==before


async def test_memory_reset_preserves_dynamic_profiles_for_non_owners(env):
    e=env
    mutate(e,"upsert_fact",{"topic":"editor","text":"保留群员画像。"},gid=101,uid=201,actor=900)
    mutate(e,"upsert_fact",{"topic":"editor","text":"主人动态画像。"},gid=101,uid=900,actor=900)
    router=Router(e.s,e.db,llm=e.llm)

    # Non-owner #memory reset me preserves their dynamic profile
    r1=await router.handle(Request(800,201,"group",101,"#memory reset me",message_id=11))
    assert "群友画像" in r1 and "动态画像" not in r1
    assert len(e.m.detail(101,201)["document"]["facts"])==1

    # Non-owner reset_admin #memory reset group preserves dynamic profiles
    await router.handle(Request(800,900,"private",900,"#group grant-reset 101 201"))
    prompt=await router.handle(Request(800,201,"group",101,"#memory reset group",message_id=12))
    assert "群友画像保留" in prompt
    code=prompt.split()[-1]
    done=await router.handle(Request(800,201,"group",101,f"#memory reset group {code}",message_id=13))
    assert "已清空群" in done
    assert len(e.m.detail(101,201)["document"]["facts"])==1
    assert len(e.m.detail(101,900)["document"]["facts"])==1

    # Owner #memory reset me still clears owner's own dynamic profile
    r_owner=await router.handle(Request(800,900,"group",101,"#memory reset me",message_id=14))
    assert "动态画像" in r_owner
    assert e.m.detail(101,900)["document"]["facts"]==[]
    assert len(e.m.detail(101,201)["document"]["facts"])==1


def _seed_doc_facts(env, facts, *, gid=101, uid=201, history=None):
    from packages.core.profile_memory import empty_history, packed
    with env.db.transaction() as conn:
        doc=env.m._doc(conn,gid,uid)
        doc["facts"]=facts
        doc["history"]=history if history is not None else empty_history()
        env.m._put(conn,gid,uid,doc)


def test_overflow_evicts_by_priority_and_protects_pinned_and_owner(env):
    e=env
    now=e.now[0]
    facts=[]
    # 57 auto facts + 1 auto candidate + 1 auto recent + 1 auto joke + 1 pinned auto + 1 owner = 62
    for i in range(57):
        facts.append({
            "id":f"f{i}","topic":f"topic-{i}","kind":"fact","text":f"稳定事实 {i}",
            "alias":"","replaces":[],"source":"auto","pinned":False,"status":"active",
            "evidence":[],"updated_at":now-1000+i,"expires_at":None,
        })
    facts.append({
        "id":"cand1","topic":"cand-old","kind":"observation","text":"未确认候选项",
        "alias":"","replaces":[],"source":"auto","pinned":False,"status":"candidate",
        "evidence":[],"updated_at":now-500,"expires_at":None,
    })
    facts.append({
        "id":"rec1","topic":"recent-old","kind":"recent","text":"上周熬夜打比赛",
        "alias":"","replaces":[],"source":"auto","pinned":False,"status":"active",
        "evidence":[],"updated_at":now-200,"expires_at":now+86400,
    })
    facts.append({
        "id":"joke1","topic":"joke-old","kind":"joke","text":"群里著名反转梗",
        "alias":"","replaces":[],"source":"auto","pinned":False,"status":"active",
        "evidence":[],"updated_at":now-100,"expires_at":now+86400,
    })
    facts.append({
        "id":"pin1","topic":"pinned-auto","kind":"recent","text":"置顶保护条目",
        "alias":"","replaces":[],"source":"auto","pinned":True,"status":"active",
        "evidence":[],"updated_at":now-50000,"expires_at":None,
    })
    facts.append({
        "id":"own1","topic":"owner-fact","kind":"recent","text":"主人亲手录入条目",
        "alias":"","replaces":[],"source":"owner","pinned":False,"status":"active",
        "evidence":[],"updated_at":now-50000,"expires_at":None,
    })
    _seed_doc_facts(e,facts)
    # Adding 1 more owner fact triggers archive_overflow (total 63 -> evict 3: cand1 dropped, rec1 archived, joke1 archived)
    mutate(e,"upsert_fact",{"topic":"new-extra","kind":"fact","text":"新增主人条目。","pinned":True},actor=900)
    detail=e.m.detail(101,201)
    assert len(detail["document"]["facts"])==60
    remaining_ids={f["id"] for f in detail["document"]["facts"]}
    assert "cand1" not in remaining_ids
    assert "rec1" not in remaining_ids
    assert "joke1" not in remaining_ids
    assert "pin1" in remaining_ids
    assert "own1" in remaining_ids
    archived_ids={i["id"] for i in detail["document"]["history"]["items"]}
    assert "cand1" not in archived_ids  # candidate dropped silently
    assert {"rec1","joke1"}<=archived_ids
    assert detail["document"]["history"]["needs_compact"] is True
    assert detail["active_facts_count"]==60
    assert detail["max_facts"]==60


def test_expired_auto_archived_and_stale_candidate_dropped(env):
    e=env
    now=e.now[0]
    _seed_doc_facts(e,[
        {"id":"exp1","topic":"expired-recent","kind":"recent","text":"上个月考完试了","alias":"","replaces":[],
         "source":"auto","pinned":False,"status":"active","evidence":[],"updated_at":now-40*86400,"expires_at":now-10},
        {"id":"st1","topic":"stale-cand","kind":"observation","text":"很久以前的候选","alias":"","replaces":[],
         "source":"auto","pinned":False,"status":"candidate","evidence":[],"updated_at":now-31*86400,"expires_at":None},
        {"id":"keep1","topic":"pinned-old","kind":"recent","text":"置顶不过期","alias":"","replaces":[],
         "source":"auto","pinned":True,"status":"active","evidence":[],"updated_at":now-40*86400,"expires_at":now-10},
    ])
    mutate(e,"upsert_fact",{"topic":"trigger","kind":"fact","text":"触发归档检查。"},actor=900)
    detail=e.m.detail(101,201)
    ids={f["id"] for f in detail["document"]["facts"]}
    assert "exp1" not in ids and "st1" not in ids and "keep1" in ids
    hist_items=detail["document"]["history"]["items"]
    assert len(hist_items)==1 and hist_items[0]["id"]=="exp1" and hist_items[0]["reason"]=="expired"


async def test_history_compaction_and_concurrency_guard(env):
    e=env
    now=e.now[0]
    _seed_doc_facts(e,[
        {"id":"exp1","topic":"expired-topic","kind":"recent","text":"曾经备战省赛","alias":"","replaces":[],
         "source":"auto","pinned":False,"status":"active","evidence":[],"updated_at":now-40*86400,"expires_at":now-5},
    ])
    mutate(e,"upsert_fact",{"topic":"cur","kind":"fact","text":"现在在写 Go。"},actor=900)
    assert e.m.detail(101,201)["document"]["history"]["needs_compact"] is True

    # First verify concurrency conflict skips writeback
    async def race_complete(*args,**kwargs):
        e.profiles.set_bio(101,201,"中途人工修改")
        return json.dumps({"summary":"不应该写入的摘要"})
    e.llm.complete.side_effect=race_complete
    await e.learner.tick()
    assert e.m.detail(101,201)["document"]["history"]["summary"]==""

    # Next tick succeeds cleanly
    e.llm.complete.side_effect=None
    e.llm.complete.return_value=json.dumps({"summary":"过去曾备战省赛。"})
    await e.learner.tick()
    detail=e.m.detail(101,201)
    assert detail["document"]["history"]["summary"]=="过去曾备战省赛。"
    assert detail["document"]["history"]["needs_compact"] is False
    assert detail["effective"]["history_summary"]=="过去曾备战省赛。"

    # render_context injects history in normal mode but skips in compact mode
    from packages.core.group_view import GroupView
    gv=GroupView(800,201)
    normal_ctx=e.profiles.render_context(101,gv,"hello",active_uids=(201,),compact=False)
    compact_ctx=e.profiles.render_context(101,gv,"hello",active_uids=(201,),compact=True)
    assert "历史画像(过往背景，以近期为准)：过去曾备战省赛。" in normal_ctx
    assert "历史画像" not in compact_ctx


def test_history_restore_clear_and_version_rollback(env):
    e=env
    now=e.now[0]
    _seed_doc_facts(e,[
        {"id":"exp1","topic":"old-hobby","kind":"recent","text":"以前喜欢摄影","alias":"","replaces":[],
         "source":"auto","pinned":False,"status":"active","evidence":[],"updated_at":now-40*86400,"expires_at":now-5},
    ])
    mutate(e,"upsert_fact",{"topic":"keep","kind":"fact","text":"保留活跃条目。"},actor=900)
    rev_with_hist=e.m.detail(101,201)["document"]["revision"]

    # Non-owner forbidden
    with pytest.raises(ProfileError) as exc:
        mutate(e,"clear_history",{},actor=201)
    assert exc.value.status==403
    with pytest.raises(ProfileError) as exc2:
        mutate(e,"restore_history_item",{"id":"exp1"},actor=201)
    assert exc2.value.status==403

    # Restore archived item back into active facts
    mutate(e,"restore_history_item",{"id":"exp1"},actor=900)
    after_restore=e.m.detail(101,201)
    assert any(f["topic"]=="old-hobby" and f["text"]=="以前喜欢摄影" for f in after_restore["document"]["facts"])
    assert after_restore["document"]["history"]["items"]==[]

    # Rollback restores history
    mutate(e,"restore_version",{"revision":rev_with_hist},actor=900)
    assert len(e.m.detail(101,201)["document"]["history"]["items"])==1

    # clear_history only clears history, keeps active facts
    mutate(e,"clear_history",{},actor=900)
    after_clear_hist=e.m.detail(101,201)
    assert after_clear_hist["document"]["history"]["items"]==[]
    assert any(f["topic"]=="keep" for f in after_clear_hist["document"]["facts"])

    # clear_dynamic clears both facts and history
    mutate(e,"restore_version",{"revision":rev_with_hist},actor=900)
    mutate(e,"clear_dynamic",{},actor=900)
    after_clear_all=e.m.detail(101,201)
    assert after_clear_all["document"]["facts"]==[]
    assert after_clear_all["document"]["history"]["items"]==[]


def test_owner_only_overflow_over_60_rejected(env):
    e=env
    now=e.now[0]
    facts=[
        {"id":f"o{i}","topic":f"owner-{i}","kind":"fact","text":f"主人条目 {i}",
         "alias":"","replaces":[],"source":"owner","pinned":True,"status":"active",
         "evidence":[],"updated_at":now-1000+i,"expires_at":None}
        for i in range(60)
    ]
    _seed_doc_facts(e,facts)
    with pytest.raises(ProfileError,match="60 条上限"):
        mutate(e,"upsert_fact",{"topic":"owner-61","kind":"fact","text":"第61条。","pinned":True},actor=900)


async def test_history_compaction_respects_learning_switches_and_redacts_qq(env):
    e=env
    now=e.now[0]
    _seed_doc_facts(e,[],history={
        "summary":"过去曾联系 QQ 123456789",
        "items":[{"id":"h1","topic":"qq-topic","kind":"recent","text":"常用账号 201 联系 987654321","alias":"","source":"auto",
                  "first_at":now-1000,"last_at":now-500,"archived_at":now-100,"reason":"expired","evidence":[]}],
        "pending":[{"id":"h1","topic":"qq-topic","kind":"recent","text":"常用账号 201 联系 987654321","alias":"","source":"auto",
                    "first_at":now-1000,"last_at":now-500,"archived_at":now-100,"reason":"expired","evidence":[]}],
        "needs_compact":True,"compacted_at":0,"archived_total":1,
    })

    # Member learning paused -> must NOT send data to LLM
    mutate(e,"set_member_learning",{"enabled":False},actor=900)
    await e.learner.tick()
    assert e.llm.complete.await_count==0

    # Re-enable member learning, disable global learning -> still must NOT send data
    mutate(e,"set_member_learning",{"enabled":True},actor=900)
    e.db.set_state("features","group_profile_learning",False)
    await e.learner.tick()
    assert e.llm.complete.await_count==0

    # Re-enable global learning -> compaction runs and strips QQ numbers from input & output
    e.db.set_state("features","group_profile_learning",True)
    captured=[]
    async def capture(messages,**kwargs):
        captured.append(messages)
        return json.dumps({"summary":"过去常讨论技术话题，QQ 123456789 与 987654321"})
    e.llm.complete.side_effect=capture
    await e.learner.tick()
    assert len(captured)==1
    payload_text="\n".join(m["content"] for m in captured[0] if isinstance(m.get("content"),str))
    assert "123456789" not in payload_text
    assert "987654321" not in payload_text
    saved_summary=e.m.detail(101,201)["document"]["history"]["summary"]
    assert "123456789" not in saved_summary
    assert "987654321" not in saved_summary


@pytest.mark.parametrize("existing_flags",[
    {"source":"owner","pinned":False,"status":"active"},
    {"source":"auto","pinned":True,"status":"active"},
    {"source":"auto","pinned":False,"status":"deleted"},
])
def test_restore_history_item_refuses_to_overwrite_pinned_owner_or_deleted_topic(env,existing_flags):
    e=env
    now=e.now[0]
    _seed_doc_facts(e,[
        {"id":"keep-topic","topic":"editor","kind":"fact","text":"当前保护条目","alias":"","replaces":[],
         "evidence":[],"updated_at":now-100,"expires_at":None,**existing_flags},
    ],history={
        "summary":"",
        "items":[{"id":"h-old","topic":"editor","kind":"fact","text":"旧历史编辑器","alias":"","source":"auto",
                  "first_at":now-5000,"last_at":now-4000,"archived_at":now-50,"reason":"overflow","evidence":[]}],
        "pending":[],"needs_compact":False,"compacted_at":0,"archived_total":1,
    })
    with pytest.raises(ProfileError) as exc:
        mutate(e,"restore_history_item",{"id":"h-old"},actor=900)
    assert exc.value.status==409
    detail=e.m.detail(101,201)
    assert detail["document"]["facts"][0]["text"]=="当前保护条目"
    assert len(detail["document"]["history"]["items"])==1


async def test_periodic_tick_sweeps_and_compacts_expired_facts_without_new_messages(env):
    e=env
    now=e.now[0]
    _seed_doc_facts(e,[
        {"id":"exp-auto","topic":"old-trip","kind":"recent","text":"上个月去了成都旅游","alias":"","replaces":[],
         "source":"auto","pinned":False,"status":"active","evidence":[],"updated_at":now-40*86400,"expires_at":now-60},
    ])
    e.llm.complete.return_value=json.dumps({"summary":"过去曾去成都旅游。"})
    # No new messages offered in profile_inbox; tick() alone must sweep expired fact and compact it!
    await e.learner.tick()
    detail=e.m.detail(101,201)
    assert detail["document"]["facts"]==[]
    assert detail["document"]["history"]["summary"]=="过去曾去成都旅游。"
    assert detail["document"]["history"]["needs_compact"] is False


async def test_profile_learning_group_uses_temp_aliases_and_redacts_messages(env):
    e=env
    uid=123456789
    e.profiles.import_bundle({"groups":{"101":{"enabled":True,"members":[
        {"user_id":uid,"nickname":"123456789","aliases":[],"bio":"旧账号 123456789，喜欢Python。"},
    ]}}})
    e.learner.offer(Request(800,uid,"group",101,"我改用 Rust 了，加我QQ 123456789",addressed=False,message_id=50,nickname="123456789",message_time=e.now[0]))
    captured=[]
    async def capture(messages,**kwargs):
        captured.append(messages)
        user_payload=json.loads(messages[-1]["content"])
        alias=user_payload["messages"][0]["user_id"]
        quote="我改用 Rust 了"
        return json.dumps({"items":[{"user_id":alias,"topic":"lang","kind":"fact","text":"改用 Rust。","evidence":[{"message_id":"50","quote":quote}]}]})
    e.llm.complete.side_effect=capture
    await e.learner.tick()
    assert len(captured)==1
    sent="\n".join(m["content"] for m in captured[0] if isinstance(m.get("content"),str))
    assert "123456789" not in sent
    detail=e.m.detail(101,uid)
    fact=next(f for f in detail["document"]["facts"] if f["topic"]=="lang")
    assert "Rust" in fact["text"]
    assert "123456789" not in fact["topic"]
    assert "123456789" not in fact["text"]
    assert "123456789" not in fact["alias"]
    assert all("123456789" not in ev["quote"] for ev in fact["evidence"])
    # Internal evidence attribution keeps the real local author ID for auditability.
    assert fact["evidence"][0]["user_id"]==str(uid)


async def test_compact_histories_rechecks_permissions_before_each_candidate(env):
    e=env
    now=e.now[0]
    for uid in (201,202):
        _seed_doc_facts(e,[],uid=uid,history={
            "summary":"","items":[{"id":f"h-{uid}","topic":"old","kind":"recent","text":"旧状态","alias":"","source":"auto",
                                   "first_at":now-1000,"last_at":now-500,"archived_at":now-100,"reason":"expired","evidence":[]}],
            "pending":[{"id":f"h-{uid}","topic":"old","kind":"recent","text":"旧状态","alias":"","source":"auto",
                        "first_at":now-1000,"last_at":now-500,"archived_at":now-100,"reason":"expired","evidence":[]}],
            "needs_compact":True,"compacted_at":0,"archived_total":1,
        })
    calls=0
    async def disable_after_first(*args,**kwargs):
        nonlocal calls
        calls+=1
        e.db.set_state("features","group_profile_learning",False)
        return json.dumps({"summary":"压缩结果。"})
    e.llm.complete.side_effect=disable_after_first
    await e.learner.tick()
    assert calls==1
    assert e.llm.complete.await_count==1


async def test_history_compaction_failure_backoff_fair_scheduling_and_read_only_sweep(env):
    e=env
    now=e.now[0]
    uids=[201,202,203,204,205,206]
    labels={201:"甲",202:"乙",203:"丙",204:"丁",205:"戊",206:"己"}
    for uid in uids:
        _seed_doc_facts(e,[],uid=uid,history={
            "summary":"","items":[{"id":f"h-{uid}","topic":"old","kind":"recent","text":f"旧状态-{labels[uid]}","alias":"","source":"auto",
                                   "first_at":now-1000,"last_at":now-500,"archived_at":now-100,"reason":"expired","evidence":[]}],
            "pending":[{"id":f"h-{uid}","topic":"old","kind":"recent","text":f"旧状态-{labels[uid]}","alias":"","source":"auto",
                        "first_at":now-1000,"last_at":now-500,"archived_at":now-100,"reason":"expired","evidence":[]}],
            "needs_compact":True,"compacted_at":0,"archived_total":1,
        })
    attempted=[]
    async def fail_first(messages,**kwargs):
        payload=json.loads(messages[-1]["content"])
        txt=payload["pending_items"][0]["text"]
        attempted.append(txt)
        if len(attempted)==1:
            raise RuntimeError("transient_llm_error")
        return json.dumps({"summary":"已压缩。"})
    e.llm.complete.side_effect=fail_first
    await e.learner.tick()
    assert len(attempted)==5
    assert attempted[0]=="旧状态-甲"

    # Advance only 10s (still inside failure backoff for uid 201/甲): MUST pick uid 206/己, NOT retry 201!
    e.now[0]+=10
    attempted.clear()
    await e.learner.tick()
    assert len(attempted)==1
    assert attempted[0]=="旧状态-己"

    # Read-only sweep: when no expired facts exist, _sweep_expired_profiles opens 0 write transactions!
    tx_count=0
    orig_tx=e.db.transaction
    from contextlib import contextmanager
    @contextmanager
    def counted_tx():
        nonlocal tx_count
        tx_count+=1
        with orig_tx() as conn:
            yield conn
    e.db.transaction=counted_tx
    e.learner._sweep_expired_profiles()
    assert tx_count==0


async def test_history_output_redaction_when_uncompacted_legacy_or_llm_unavailable(env):
    e=env
    now=e.now[0]
    uid=123456789
    e.profiles.import_bundle({"groups":{"101":{"enabled":True,"members":[
        {"user_id":uid,"nickname":"阿明","aliases":[],"bio":"普通简介。"},
    ]}}})
    # Scenario A: uncompacted history items with QQ numbers while LLM is unconfigured or failing
    _seed_doc_facts(e,[],uid=uid,history={
        "summary":"",
        "items":[{"id":"h1","topic":"qq","kind":"recent","text":"旧联系 QQ 123456789 和 @987654321","alias":"","source":"auto",
                  "first_at":now-1000,"last_at":now-500,"archived_at":now-100,"reason":"expired","evidence":[]}],
        "pending":[{"id":"h1","topic":"qq","kind":"recent","text":"旧联系 QQ 123456789 和 @987654321","alias":"","source":"auto",
                    "first_at":now-1000,"last_at":now-500,"archived_at":now-100,"reason":"expired","evidence":[]}],
        "needs_compact":True,"compacted_at":0,"archived_total":1,
    })
    e.llm.configured=False
    await e.learner.tick()
    detail=e.m.detail(101,uid)
    assert "123456789" not in detail["effective"]["history_summary"]
    assert "987654321" not in detail["effective"]["history_summary"]

    from packages.core.group_view import GroupView
    gv=GroupView(800,uid)
    ctx_uncompacted=e.profiles.render_context(101,gv,"hello",active_uids=(uid,),compact=False)
    assert "123456789" not in ctx_uncompacted
    assert "987654321" not in ctx_uncompacted

    # Scenario B: legacy DB already has QQ numbers inside history.summary + real router chat prompt check
    _seed_doc_facts(e,[],uid=uid,history={
        "summary":"旧摘要提到联系 123456789 以及 QQ 987654321",
        "items":[],"pending":[],"needs_compact":False,"compacted_at":now-100,"archived_total":1,
    })
    detail_legacy=e.m.detail(101,uid)
    assert "123456789" not in detail_legacy["effective"]["history_summary"]
    assert "987654321" not in detail_legacy["effective"]["history_summary"]

    # Check handle_profile_request show output
    captured_chat=[]
    async def capture_chat(messages,**kwargs):
        captured_chat.append(list(messages))
        return "收到。"
    chat_llm=SimpleNamespace(
        configured=True,
        complete=AsyncMock(side_effect=capture_chat),
        complete_message=AsyncMock(return_value={"role":"assistant","content":"收到。"}),
    )
    router=Router(e.s,e.db,llm=chat_llm)
    router.chat.profiles=e.profiles
    # First check show via dialogue
    req_show=Request(800,uid,"group",101,"看看我的画像",message_id=70)
    chat_llm.complete.side_effect=None
    chat_llm.complete.return_value=json.dumps({"action":"show","user_id":str(uid),"evidence":req_show.text,"payload":{}})
    shown=await handle_profile_request(router,req_show)
    assert "123456789" not in shown
    assert "987654321" not in shown

    # Now check actual prompt sent to chat model in router.handle()
    async def capture_tool_turn(messages, **kwargs):
        return {"role": "assistant", "content": await capture_chat(messages, **kwargs)}

    chat_llm.complete.side_effect=capture_chat
    chat_llm.complete_message.side_effect=capture_tool_turn
    await router.handle(Request(800,uid,"group",101,"今天心情不错",addressed=True,nickname="阿明",message_id=71))
    assert captured_chat and any("今天心情不错" in str(messages) for messages in captured_chat)
    all_prompt="\n".join(m["content"] for call in captured_chat for m in call if isinstance(m.get("content"),str))
    assert "987654321" not in all_prompt
    chat_prompt="\n".join(m["content"] for m in captured_chat[-1] if isinstance(m.get("content"),str))
    assert "旧摘要提到联系 以及" in chat_prompt
    assert "123456789" not in chat_prompt
    assert "987654321" not in chat_prompt


@pytest.mark.parametrize("bad_raw",[
    "{}",
    '{"summary": ""}',
    '{"summary": "   "}',
    '{"summary": 123}',
    "[]",
    "非 JSON 异常文本",
])
async def test_profile_history_compaction_rejects_malformed_llm_responses(env,bad_raw):
    e=env
    now=e.now[0]
    _seed_doc_facts(e,[],uid=201,history={
        "summary":"旧的有效历史摘要。",
        "items":[{"id":"h1","topic":"old","kind":"recent","text":"旧条目","alias":"","source":"auto",
                  "first_at":now-1000,"last_at":now-500,"archived_at":now-100,"reason":"expired","evidence":[]}],
        "pending":[{"id":"h1","topic":"old","kind":"recent","text":"旧条目","alias":"","source":"auto",
                    "first_at":now-1000,"last_at":now-500,"archived_at":now-100,"reason":"expired","evidence":[]}],
        "needs_compact":True,"compacted_at":0,"archived_total":1,
    })
    e.llm.complete.return_value=bad_raw
    await e.learner.tick()
    detail=e.m.detail(101,201)
    assert detail["document"]["history"]["summary"]=="旧的有效历史摘要。"
    assert len(detail["document"]["history"]["pending"])==1
    assert detail["document"]["history"]["needs_compact"] is True
    conn=e.db.connect()
    try:
        job=conn.execute("SELECT failures,next_attempt FROM profile_history_jobs WHERE bot=800 AND gid=101 AND uid=201").fetchone()
    finally:
        conn.close()
    assert job is not None and int(job[0])>=1 and float(job[1])>now



@pytest.mark.parametrize("mode", ["read", "decline", "disabled", "scope_change", "unauthorized_write"])
async def test_group_profile_verifier_runs_only_on_deliberate_current_tool_call(env, mode):
    env.s.chatgpt_chat_enabled = True
    env.s.refine_enabled = False
    router = Router(env.s, env.db, llm=env.llm)
    router.chat.backends.set_group(101, "gpt")
    req = Request(800, 201, "group", 101, "可以看看我在群里的画像吗", message_id=336)
    before = env.m.detail(101, 201)["document"]
    if mode == "disabled":
        env.db.set_state("features", "group_profiles", False)

    async def answer(messages, **kwargs):
        tools = {t["function"]["name"] for t in kwargs.get("tools", ())}
        assert ("member_profile" in tools) == (mode != "disabled")
        assert "manage_group" not in tools and "draft_quiz" not in tools
        env.llm.complete.assert_not_awaited()
        if mode in ("decline", "disabled"):
            return {"content": "先聊聊吧。"}
        return {"tool_calls": [{"type": "function", "id": "profile1", "function": {
            "name": "member_profile", "arguments": "{}"}}]}

    async def verify(*a, **kw):
        if mode == "scope_change":
            router.set_group_access(101, False)
        action = "clear_dynamic" if mode == "unauthorized_write" else "show"
        return json.dumps(dict(action=action, user_id="P1", evidence=req.text, payload={}))

    env.llm.complete.side_effect = verify
    router.chat.gpt_llm = SimpleNamespace(configured=True, complete_message=AsyncMock(side_effect=answer))
    result = await router.handle(req)
    assert env.llm.complete.await_count == int(mode not in ("decline", "disabled"))
    assert ("当前本群画像" in str(result)) == (mode == "read")
    if mode == "unauthorized_write":
        assert "没有改动画像的权限" in result
        assert before == env.m.detail(101, 201)["document"]
    if mode == "scope_change":
        assert "使用 Python" not in str(result)


@pytest.mark.parametrize("mode", ["mismatch", "revoked", "clarify", "multiple", "valid"])
async def test_verified_profile_request_bound_to_real_mention_and_visible_profile(env, mode):
    mutate(env, "upsert_fact", {"topic": "old", "text": "不再展示的记录"}, uid=201)
    old = env.m.detail(101, 201)["document"]["facts"][-1]["id"]
    mutate(env, "delete_fact", {"id": old}, uid=201)
    mutate(env, "upsert_fact", {"topic": "new", "text": "仍然存在的记录"}, uid=201)
    mutate(env, "upsert_fact", {"topic": "other", "text": "这是另一个成员的资料"}, uid=202)
    env.s.chatgpt_chat_enabled = True
    router = Router(env.s, env.db, llm=env.llm)
    router.chat.backends.set_group(101, "gpt")
    req = Request(800, 900, "group", 101, "请清空他的动态画像", message_id=935, explicit_at=True,
                  mentioned_user_ids=(201, 202) if mode == "multiple" else (201,))
    call = {"tool_calls": [{"id": "profile", "type": "function", "function": {
        "name": "member_profile", "arguments": "{}"}}]}
    router.chat.gpt_llm = SimpleNamespace(configured=True, complete_message=AsyncMock(return_value=call))

    async def check_target(messages, **kwargs):
        if mode == "revoked":
            req.post_valid = lambda: False
        if mode == "clarify":
            return json.dumps(dict(action="clarify", message="已保存。不再展示的记录"))
        actor = json.loads(messages[-1]["content"])["mentioned"]
        return json.dumps(dict(action="clear_dynamic", user_id="202" if mode == "mismatch" else actor,
                               evidence=req.text, payload={}))

    env.llm.complete.side_effect = check_target
    answer = await router.handle(req)
    if mode == "multiple":
        env.llm.complete.assert_not_awaited()
    else:
        args = env.llm.complete.await_args.args[0]
        assert "不再展示的记录" not in str(args) and "这是另一个成员的资料" not in str(args)
        assert "仍然存在的记录" in str(args)
        info = json.loads(args[-1]["content"])
        assert list(info["members"]) == [info["mentioned"]]
    assert "这是另一个成员的资料" in env.m.detail(101, 202)["effective"]["bio"]
    assert ("仍然存在的记录" in env.m.detail(101, 201)["effective"]["bio"]) == (mode != "valid")
    assert ("已清空" in str(answer)) == (mode == "valid")
    assert "已保存" not in str(answer) and "不再展示的记录" not in str(answer)
