from fastapi import Depends, HTTPException, Request

from packages.core.profile_memory import ProfileError
from packages.core.sticker_notes import StickerNotes
from .profiles import read_body


def install(app,settings,db,authenticated):
    notes=StickerNotes(settings,db)

    def call(function,*args,**kwargs):
        try:
            return function(*args,**kwargs)
        except ProfileError as exc:
            raise HTTPException(exc.status,str(exc)) from None

    @app.get('/api/management/stickers',dependencies=[Depends(authenticated)])
    async def listing(query:str="",offset:int=0,group:str|None=None,review_only:bool=False,scope:str="",auto:str="",phase:str=""):
        return call(notes.list,query,offset,group=group,review_only=review_only,scope=scope,auto=auto,phase=phase)

    @app.get('/api/management/stickers/policy',dependencies=[Depends(authenticated)])
    async def policy():
        return notes.policies()

    @app.post('/api/management/stickers/policy',dependencies=[Depends(authenticated)])
    async def set_policy(request:Request):
        body=await read_body(request)
        if set(body)!={"group_id","enabled","level"}:
            raise HTTPException(422,"自动配图设置不完整。")
        return call(notes.set_policy,body["group_id"],body["enabled"],body["level"])

    @app.get('/api/management/stickers/diagnostics',dependencies=[Depends(authenticated)])
    async def diagnostics():
        return {"items":notes.diagnostics()}

    @app.post('/api/management/stickers/describe',dependencies=[Depends(authenticated)])
    async def describe(request:Request):
        body=await read_body(request)
        if set(body)-{"ids","retry"} or type(body.get("retry",False)) is not bool:
            raise HTTPException(422,"识别参数无效。")
        return call(notes.enqueue,body.get("ids"),retry=body.get("retry",False))

    @app.post('/api/management/stickers/describe/pause',dependencies=[Depends(authenticated)])
    async def pause(request:Request):
        body=await read_body(request)
        if set(body)!={"paused"}:
            raise HTTPException(422,"暂停参数无效。")
        call(notes.pause,body["paused"])
        return {"paused":body["paused"]}

    @app.get('/api/management/stickers/{identifier}',dependencies=[Depends(authenticated)])
    async def detail(identifier:str):
        return call(notes.detail,identifier)

    @app.post('/api/management/stickers/{identifier}/annotation',dependencies=[Depends(authenticated)])
    async def save(identifier:str,request:Request):
        body=await read_body(request)
        if set(body)!={"manual","auto_enabled","revision","operation_id"}:
            raise HTTPException(422,"保存参数不完整。")
        return call(notes.save,identifier,body["manual"],body["auto_enabled"],body["revision"],body["operation_id"])
