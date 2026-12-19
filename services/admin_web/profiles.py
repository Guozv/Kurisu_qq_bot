"""Authenticated profile administration; no model calls in the web process."""
import json

from fastapi import Depends, HTTPException, Request

from packages.core.profile_memory import ProfileError, ProfileMemory


async def read_body(request,limit=16384):
    raw=bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw)>limit:
            raise HTTPException(413,"请求内容过长。")
    try:
        body=json.loads(raw)
        if not isinstance(body,dict):
            raise ValueError
        return body
    except (ValueError,UnicodeDecodeError):
        raise HTTPException(422,"请求格式无效。") from None


def install(app,settings,db,authenticated):
    memory=ProfileMemory(settings,db)

    def invoke(fn,*args,**kwargs):
        try:
            return fn(*args,**kwargs)
        except ProfileError as exc:
            raise HTTPException(exc.status,str(exc)) from None

    @app.get('/api/profiles/groups',dependencies=[Depends(authenticated)])
    async def groups():
        return {"groups":memory.groups()}

    @app.get('/api/profiles/groups/{gid}/members',dependencies=[Depends(authenticated)])
    async def members(gid:str,query:str="",offset:int=0):
        if not 0<=offset<=100000 or len(query)>80:
            raise HTTPException(422,"搜索条件无效。")
        return invoke(memory.members,gid,query,offset)

    @app.get('/api/profiles/groups/{gid}/members/{uid}',dependencies=[Depends(authenticated)])
    async def member(gid:str,uid:str):
        return invoke(memory.detail,gid,uid)

    @app.get('/api/profiles/groups/{gid}/members/{uid}/history',dependencies=[Depends(authenticated)])
    async def history(gid:str,uid:str):
        return {"items":invoke(memory.history,gid,uid)}

    @app.post('/api/profiles/mutate',dependencies=[Depends(authenticated)])
    async def mutate(request:Request):
        body=await read_body(request)
        required={"group_id","user_id","operation","payload","revision","operation_id"}
        if set(body)!=required:
            raise HTTPException(422,"操作参数不完整。")
        return invoke(memory.mutate,body["group_id"],body["user_id"],body["operation"],body["payload"],
                      actor=settings.owner_qq,expected_revision=body["revision"],operation_id=body["operation_id"])
