import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.hustrun import HustStore, HustError
from packages.core.hustrun_routes import (current_route,historical_route,render_route,caption,MAP_FILE,ROUTE_DIR,VERSION)
from packages.core.hustrun_geo import gcj_to_wgs,wgs_to_gcj,xy,inside
from packages.core.hustrun_web import SportsWebAuth
from services.admin_web.server import create_app,AdminConfig
from services.admin_web.auth import password_hash
from scripts.migrate_west_routes import migrate,rollback

ORIGIN='https://admin.example'

@pytest.fixture
def setup(tmp_path):
    s=Settings(_env_file=None,data_dir=tmp_path,bot_qq=800,owner_qq=900,hustrun_public_url=ORIGIN)
    db=Database(s.database_path);store=HustStore(s,db)
    for qq in (900,901):
        if qq!=900:store.bind(qq,store.invite(900,'friend'))
        store.profile(qq,'synthetic user','hand',2452)
        store.login_saved(qq,store.user(qq)['revision'],'account-'+str(qq),'U***01',store.clock()+3600)
    return s,db,store


def session_file(store,qq):
    jid=store.enqueue(qq)
    directory=Path(store.s.data_dir)/'hustrun'/str(store.bot)/str(qq)/str(jid)
    directory.mkdir(parents=True)
    points=json.loads((ROUTE_DIR/'route_hand.json').read_text())
    record={'record':{'points':[{'a':a,'o':o} for a,o in points], 'dllc':'2.452','start_date':'2026-11-10 19:00:00',
                      'xh':'PRIVATE-STUDENT-ID','name':'PRIVATE-NAME'}}
    (directory/'session.json').write_text(json.dumps(record))
    return jid,directory/'session.json'


def test_corrected_route_inside_west_track_even_after_pipeline_smoothing(setup):
    _,_,store=setup
    data=json.loads(MAP_FILE.read_text());inner=list(map(xy,data['inner']));outer=list(map(xy,data['outer']))
    view=current_route(store,900)
    assert view.version==VERSION and 390<view.lap_m<440
    for p in view.points:
        q=xy(gcj_to_wgs(*p))
        assert inside(q,outer) and not inside(q,inner)
    # Same geometry as the runner, not a separately invented preview curve.
    from services.hustrun.runtime import UPSTREAM
    from hustrun.generator import load_route
    actual=load_route(ROUTE_DIR/'route_hand.json')
    assert len(actual.points)==len(view.points)
    assert max(abs(a-b) for p,q in zip(actual.points,view.points) for a,b in zip(p,q))<1e-10


def test_coordinate_conversion_round_trip_and_position():
    source=(30.51494,114.40096)
    converted=wgs_to_gcj(*source)
    assert converted!=source
    assert gcj_to_wgs(*converted)==pytest.approx(source,abs=1e-8)
    assert wgs_to_gcj(0,0)==(0,0)


def test_history_original_points_missing_file_and_cross_user(setup):
    _,_,store=setup;jid,path=session_file(store,900)
    data=json.loads(path.read_text());data['record']['points'][0]={'a':30.511,'o':114.413};path.write_text(json.dumps(data))
    before=path.read_bytes();view=historical_route(store,900,jid)
    assert view.points[0]==(30.511,114.413) and view.historical
    assert 'PRIVATE' not in json.dumps(view.metadata())
    assert path.read_bytes()==before
    with pytest.raises(HustError):historical_route(store,901,jid)
    path.unlink()
    with pytest.raises(HustError,match='未留存'):historical_route(store,900,jid)


def test_render_and_no_map_fallback(setup,monkeypatch):
    from packages.core import hustrun_routes as routes
    _,_,store=setup;view=current_route(store,900)
    raw=render_route(view);image=Image.open(io.BytesIO(raw))
    assert image.size==(1200,950) and len(raw)<8*1024*1024
    monkeypatch.setattr(routes,'MAP_FILE',Path('/nonexistent-map'))
    assert render_route(view)!=raw


def test_history_symlinks_and_account_rebind_are_rejected(setup):
    _,db,store=setup;jid,path=session_file(store,900)
    target=path.with_suffix('.backup');path.rename(target);path.symlink_to(target)
    with pytest.raises(HustError):historical_route(store,900,jid)
    path.unlink();target.rename(path)
    with db.transaction() as c:c.execute('UPDATE hust_users SET revision=revision+1 WHERE qq=900')
    with pytest.raises(HustError):historical_route(store,900,jid)


def test_migration_only_bound_accounts_preserves_settings_and_history(setup):
    _,db,store=setup
    store.profile(900,'synthetic user','track',2452)
    store.profile(901,'synthetic user','stadium',3000)
    store.bind(902,store.invite(900,'unbound'))
    jid,path=session_file(store,900);before=path.read_bytes()
    with db.transaction() as c:c.execute("UPDATE hust_jobs SET state='accepted' WHERE id=?",(jid,))
    queued=store.enqueue(901)
    old={q:store.user(q) for q in (900,901,902)}
    token=store.preview_upload(900)['confirmation']
    with pytest.raises(HustError):migrate(store)
    db.set_state('deployment','hustrun_web_hold',{'until':store.clock()+600})
    assert migrate(store)=={'users':2,'queued_jobs':1}
    assert migrate(store)=={'already_applied':True}
    for q in (900,901):assert store.user(q)=={**old[q],'route':'hand'}
    assert store.user(902)==old[902] and path.read_bytes()==before
    with db.connect() as c:
        assert json.loads(c.execute('SELECT payload FROM hust_jobs WHERE id=?',(queued,)).fetchone()[0])['route']=='hand'
        assert json.loads(c.execute('SELECT payload FROM hust_jobs WHERE id=?',(jid,)).fetchone()[0])['route']=='track'
    with pytest.raises(HustError):store.confirm_upload(900,token)
    assert rollback(store)=={'rolled_back':True}
    for q in old:assert store.user(q)==old[q]


async def test_web_images_auth_owner_isolation_expiry_and_admin(setup):
    s,db,store=setup;jid,_=session_file(store,900)
    app=create_app(s.data_dir,AdminConfig(ORIGIN,password_hash('synthetic-admin-pass')),settings=s)
    session=store.exchange(store.capability('web',900))
    other=store.exchange(store.capability('web',901))
    with db.transaction() as c:c.execute('UPDATE hust_users SET token_exp=0')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url=ORIGIN) as client:
        assert (await client.get('/sports/api/route/image')).status_code==401
        assert (await client.get('/api/sports/users/900/route/image')).status_code==401
        client.cookies.set('kurisu_sports',session)
        r=await client.get('/sports/api/route');assert r.status_code==200 and r.json()['version']==VERSION
        for path in ('/sports/api/route/image',f'/sports/api/jobs/{jid}/route/image'):
            r=await client.get(path);assert r.status_code==200 and r.headers['content-type']=='image/png'
            assert 'no-store' in r.headers['cache-control']
        client.cookies.set('kurisu_sports',other)
        assert (await client.get(f'/sports/api/jobs/{jid}/route/image')).status_code==400
        login=await client.post('/api/login',json={'password':'synthetic-admin-pass'},headers={'Origin':ORIGIN})
        assert login.status_code==200
        assert (await client.get('/api/sports/users/900/route/image')).status_code==200
        assert (await client.get(f'/api/sports/users/901/jobs/{jid}/route/image')).status_code==400
        store.revoke(901)
        assert (await client.get('/sports/api/route/image')).status_code==401


async def test_private_command_sends_image_only_for_own_tasks(setup):
    from apps.qqbot.plugins.hustrun import handle
    from packages.core.outbound_media import MediaReply,outbound_messages
    _,_,store=setup;jid,_=session_file(store,900)
    ctx=SimpleNamespace(user_id=900,router=SimpleNamespace(hustrun=store))
    reply=await handle(ctx,'校园跑','路线')
    assert isinstance(reply,MediaReply) and reply.image
    assert any('image' in str(message) for message,_ in outbound_messages(reply))
    assert isinstance(await handle(ctx,'校园跑',f'轨迹 {jid}'),MediaReply)
    ctx.user_id=901
    assert '无权' in await handle(ctx,'校园跑',f'轨迹 {jid}')
    assert '使用' in await handle(ctx,'校园跑','轨迹 nonsense')


@pytest.mark.parametrize('distance',[2000,2452,10000])
def test_execution_points_stay_on_track_at_supported_distances(distance):
    from services.hustrun.runtime import UPSTREAM
    from hustrun.generator import generate_route_record,load_route
    data=json.loads(MAP_FILE.read_text())
    inner=list(map(xy,data['inner']));outer=list(map(xy,data['outer']))
    record=generate_route_record(load_route(ROUTE_DIR/'route_hand.json'),start_ms=1800000000000,
                                 sport_id='synthetic',xh='synthetic',target_distance_m=distance,seed=42)
    for p in record.points:
        point=xy(gcj_to_wgs(p.a,p.o))
        assert inside(point,outer) and not inside(point,inner)


def test_perturbed_execution_stays_on_track_across_seeds_and_deviates_from_clean_preview(setup):
    import math
    from services.hustrun.runtime import UPSTREAM
    from hustrun.generator import DEFAULT_PERTURBATION_M,generate_route_record,load_route
    _,_,store=setup
    view=current_route(store,900)
    actual=load_route(ROUTE_DIR/'route_hand.json')
    assert len(actual.points)==len(view.points)
    assert max(abs(a-b) for p,q in zip(actual.points,view.points) for a,b in zip(p,q))<1e-10
    data=json.loads(MAP_FILE.read_text())
    inner=list(map(xy,data['inner']));outer=list(map(xy,data['outer']))
    center=[xy(gcj_to_wgs(*p)) for p in view.points]
    max_dev=0.0
    for seed in range(20):
        record=generate_route_record(actual,start_ms=1800000000000,sport_id='synthetic',xh='synthetic',
                                     target_distance_m=2452,seed=seed)
        for p in record.points:
            point=xy(gcj_to_wgs(p.a,p.o))
            assert inside(point,outer) and not inside(point,inner)
            dev=min(math.dist(point,c) for c in center)
            assert dev<=DEFAULT_PERTURBATION_M+0.25
            if dev>max_dev:max_dev=dev
    assert max_dev>0.8


def test_runner_saves_perturbed_west_route_and_history_keeps_exact_coordinates(setup,tmp_path,monkeypatch):
    import sys
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from services.hustrun import runner
    from hustrun.generator import DEFAULT_PERTURBATION_M,PERTURBATION_MODE
    from hustrun.http_client import InSportTimeResult,ServerProbe,SportsIdResult
    import hustrun.pipeline as pipeline
    s,db,store=setup
    old_jid,old_path=session_file(store,900)
    old_bytes=old_path.read_bytes()
    with db.transaction() as c:
        c.execute("UPDATE hust_jobs SET state='accepted',record_day='2026-11-10',day='2026-11-10' WHERE id=?",(old_jid,))
    jid=store.enqueue(900)
    with db.transaction() as c:
        c.execute("UPDATE hust_jobs SET state='running' WHERE id=?",(jid,))
    creds=tmp_path/'fake-auth';creds.mkdir()
    (creds/'USERINFO.xml').write_text('<map><string name="USERNAME">synthetic</string></map>')
    (creds/'config.yaml').write_text('paths:\n  header_xml: '+str(creds/'HEADER.xml')+'\n  userinfo_xml: '+str(creds/'USERINFO.xml')+'\n')
    server_ms=int(datetime(2026,11,11,10,0,0,tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()*1000)
    class DummySigner:
        def __enter__(self):return self
        def __exit__(self,*_):return False
    async def available(*args,**kwargs):return {'available':True}
    def fake_submit(config,session_path=None,**kwargs):
        return SimpleNamespace(result=SimpleNamespace(success=True,is_valid='1',sensor_zip_ok=True,http_status=200,api_code='200'))
    monkeypatch.setattr('services.hustrun.availability.check_day',available)
    monkeypatch.setattr(runner,'Settings',lambda:s)
    monkeypatch.setattr(runner,'HustStore',lambda *a,**k:store)
    monkeypatch.setattr(runner,'home',lambda *a:creds)
    monkeypatch.setattr(sys,'argv',['runner',str(jid)])
    monkeypatch.setattr(pipeline,'_require_auth',lambda *_:SimpleNamespace(xh='USYNTHETIC',name='synthetic',token='t',secret='s',is_token_expired=False))
    monkeypatch.setattr(pipeline,'open_signer',lambda *_:DummySigner())
    monkeypatch.setattr(pipeline,'probe_server_time',lambda *_:ServerProbe(server_time=server_ms))
    monkeypatch.setattr(pipeline,'request_in_sport_time',lambda *_:InSportTimeResult(allowed=True))
    monkeypatch.setattr(pipeline,'request_sports_id',lambda *_:SportsIdResult(sport_id='11111111-2222-4333-8444-555555555555'))
    monkeypatch.setattr(pipeline,'submit_session',fake_submit)
    monkeypatch.setattr(pipeline,'SESSION_DIR',pipeline.SESSION_DIR)
    monkeypatch.setattr(pipeline,'SUBMIT_CHECKPOINT',pipeline.SUBMIT_CHECKPOINT)
    monkeypatch.setattr(pipeline,'ACCEPTED_CHECKPOINT',pipeline.ACCEPTED_CHECKPOINT)
    runner.main()
    directory=Path(s.data_dir)/'hustrun'/str(store.bot)/'900'/str(jid)
    sessions=[p for p in directory.glob('*.json') if p.name!='result.json']
    assert len(sessions)==1
    payload=json.loads(sessions[0].read_text())
    assert payload['coordinate_system']=='GCJ-02'
    assert payload['route_version']==VERSION
    assert payload['generator_version']==PERTURBATION_MODE
    assert payload['perturbation_mode']==PERTURBATION_MODE
    assert payload['perturbation_m']==DEFAULT_PERTURBATION_M
    saved_points=tuple((float(p['a']),float(p['o'])) for p in payload['record']['points'])
    data=json.loads(MAP_FILE.read_text())
    inner=list(map(xy,data['inner']));outer=list(map(xy,data['outer']))
    for p in saved_points:
        q=xy(gcj_to_wgs(*p))
        assert inside(q,outer) and not inside(q,inner)
    before=sessions[0].read_bytes()
    hist=historical_route(store,900,jid)
    assert hist.points==saved_points and hist.version==VERSION and hist.historical
    assert hist.generator_version==PERTURBATION_MODE
    assert hist.perturbation_m==DEFAULT_PERTURBATION_M
    assert VERSION in caption(hist) and PERTURBATION_MODE in caption(hist)
    assert sessions[0].read_bytes()==before
    assert old_path.read_bytes()==old_bytes
    legacy_hist=historical_route(store,900,old_jid)
    assert legacy_hist.generator_version==''
    assert '生成逻辑' not in caption(legacy_hist)
    current=current_route(store,900)
    assert current.version==VERSION and current.generator_version==PERTURBATION_MODE
    assert current.metadata()['route_version']==VERSION
    assert current.metadata()['generator_version']==PERTURBATION_MODE
    assert current.metadata()['preview_point_count']==len(current.preview_points)>0
    with pytest.raises(HustError):historical_route(store,901,jid)


def test_configured_route_preview_renders_perturbed_trajectory_and_dual_versions(setup):
    import dataclasses
    import math
    from services.hustrun.runtime import UPSTREAM
    from hustrun.generator import DEFAULT_PERTURBATION_M,PERTURBATION_MODE
    _,_,store=setup
    view=current_route(store,900)
    assert view.version==VERSION and view.generator_version==PERTURBATION_MODE
    assert view.perturbation_m==DEFAULT_PERTURBATION_M
    assert len(view.preview_points)>0
    data=json.loads(MAP_FILE.read_text())
    inner=list(map(xy,data['inner']));outer=list(map(xy,data['outer']))
    center=[xy(gcj_to_wgs(*p)) for p in view.points]
    max_dev=0.0
    for p in view.preview_points:
        q=xy(gcj_to_wgs(*p))
        assert inside(q,outer) and not inside(q,inner)
        max_dev=max(max_dev,min(math.dist(q,c) for c in center))
    assert 0.8<max_dev<=DEFAULT_PERTURBATION_M+0.25
    text=caption(view)
    assert VERSION in text and PERTURBATION_MODE in text and '±' in text
    base_only=dataclasses.replace(view,preview_points=())
    assert render_route(view)!=render_route(base_only)


def test_runner_rejects_invalid_distance_before_external_check(setup,monkeypatch):
    import sys
    from services.hustrun import runner
    import hustrun.pipeline as pipeline
    _,db,store=setup
    jid=store.enqueue(900)
    with db.transaction() as c:
        row=c.execute('SELECT payload FROM hust_jobs WHERE id=?',(jid,)).fetchone()
        payload=json.loads(row[0]);payload['distance']=50
        c.execute("UPDATE hust_jobs SET state='running',payload=? WHERE id=?",(json.dumps(payload),jid))
    async def forbid_check(*args,**kwargs):
        pytest.fail('Invalid job options must fail before external school check')
    monkeypatch.setattr('services.hustrun.availability.check_day',forbid_check)
    monkeypatch.setattr(runner,'Settings',lambda:store.s)
    monkeypatch.setattr(runner,'HustStore',lambda *a,**k:store)
    monkeypatch.setattr(sys,'argv',['runner',str(jid)])
    monkeypatch.setattr(pipeline,'prepare_route',lambda *a,**k:pytest.fail('Must not call prepare_route'))
    runner.main()
    job=store.job(900,jid)
    assert job['state']=='failed' and '参数无效' in job['result']
