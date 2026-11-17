import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from packages.core.db import Database
from services.admin_web.recovery import ManualRecovery


def make(tmp_path, **changes):
    db=Database(tmp_path/'db.sqlite3')
    calls=[]
    current={'ready':False,'status':'core_unhealthy','login_phase':'ready',**changes}
    async def status():
        return current
    async def restart(service, **options):
        calls.append((service,options))
        return True
    return ManualRecovery(db,SimpleNamespace(restart=restart),status,lambda:10000),db,calls


async def test_parallel_clicks_start_one_recovery_and_cooldown_survives_restart(tmp_path):
    recovery,db,calls=make(tmp_path)
    results=await asyncio.gather(recovery.begin(),recovery.begin(),return_exceptions=True)
    assert sum(isinstance(r,HTTPException) and r.status_code in (409,429) for r in results)==1
    await recovery.task
    assert len(calls)==1 and calls[0][0]=='napcat'
    assert recovery.status()['status']=='completed'
    other,_,_=make(tmp_path)
    with pytest.raises(HTTPException) as error:
        await other.begin()
    assert error.value.status_code==429
    assert 'id' not in recovery.status()


@pytest.mark.parametrize('changes', [{'ready':True},{'login_phase':'qrcode_scanned'},{'login_phase':'initializing'}, {'status':'reauth_required'}])
async def test_healthy_or_authorization_in_progress_does_not_restart(tmp_path,changes):
    recovery,_,calls=make(tmp_path,**changes)
    with pytest.raises(HTTPException):
        await recovery.begin()
    assert calls==[]


@pytest.mark.parametrize('key,value', [('maintenance',{'until':11000}),('engine',{'pending_action':'napcat'})])
async def test_maintenance_and_existing_recovery_budget_prevent_overlap(tmp_path,key,value):
    recovery,db,calls=make(tmp_path)
    db.set_state('qq_supervisor',key,value)
    with pytest.raises(HTTPException):
        await recovery.begin()
    assert calls==[]


async def test_uncertain_restart_keeps_budget_and_does_not_leak_exception(tmp_path):
    recovery,db,_=make(tmp_path)
    async def failure(*args,**options):
        raise RuntimeError('PRIVATE-SENSITIVE-CREDENTIAL')
    recovery.probe=SimpleNamespace(restart=failure)
    await recovery.begin()
    await recovery.task
    assert recovery.status()['status']=='uncertain'
    assert 'PRIVATE' not in str(db.get_state('qq_supervisor','manual_recovery'))
    with pytest.raises(HTTPException):
        await recovery.begin()
