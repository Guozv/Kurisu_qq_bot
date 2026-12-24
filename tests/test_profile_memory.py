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


def learned(mid,quote,*,kind="fact",topic="editor",value="偏好 Vim。"):
    return {"user_id":"201","topic":topic,"kind":kind,"text":value,"evidence":[{"message_id":str(mid),"quote":quote}]}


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

