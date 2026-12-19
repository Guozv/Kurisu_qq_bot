"""Administrator-only transport to the isolated login browser."""
from pathlib import Path
import httpx
from fastapi import Depends, HTTPException, Request, Response


def install(app, root, authenticated):
    async def proxy(path, body=None):
        token_file = Path(root)/'data/gemini-relay/access-token'
        if not token_file.exists(): raise HTTPException(503, 'Gemini 登录浏览器尚未启动。')
        async with httpx.AsyncClient(trust_env=False, timeout=15) as client:
            try:
                headers={'Authorization':'Bearer '+token_file.read_text().strip()}
                if body is None: r=await client.get('http://127.0.0.1:16410/'+path, headers=headers)
                else: r=await client.post('http://127.0.0.1:16410/'+path, headers=headers, json=body)
            except httpx.HTTPError:
                raise HTTPException(503, '登录浏览器暂不可用。') from None
        if r.status_code != 200: raise HTTPException(502, '浏览器操作未完成。')
        return Response(r.content, media_type=r.headers.get('content-type','application/json'))

    @app.get('/api/gemini-login/screen', dependencies=[Depends(authenticated)])
    async def screen(): return await proxy('screen')

    @app.post('/api/gemini-login/input', dependencies=[Depends(authenticated)])
    async def interact(request: Request):
        from .profiles import read_body
        body=await read_body(request)
        if set(body)-{'action','text','x','y'}: raise HTTPException(422)
        return await proxy('input',body)
