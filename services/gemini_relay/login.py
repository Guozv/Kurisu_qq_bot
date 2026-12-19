"""Owner-operated browser preflight. Never logs page contents or credentials."""
import asyncio
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
import subprocess

from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from playwright.async_api import async_playwright
import uvicorn

TOKEN = Path('/app/data/access-token').read_text().strip()

class Input(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: str
    text: str = Field(default='', max_length=2048)
    x: int = Field(default=0, ge=0, le=1280)
    y: int = Field(default=0, ge=0, le=900)

@asynccontextmanager
async def lifespan(app):
    display = subprocess.Popen(['Xvfb', ':99', '-screen', '0', '1280x900x24', '-nolisten', 'tcp'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            if Path('/tmp/.X11-unix/X99').exists(): break
            await asyncio.sleep(.1)
        async with async_playwright() as p:
            context = await p.chromium.launch_persistent_context('/app/data/profile', headless=False, viewport={'width':1280,'height':900})
            app.state.context = context
            app.state.lock = asyncio.Lock()
            app.state.page = context.pages[0] if context.pages else await context.new_page()
            await app.state.page.goto('https://gemini.google.com/', wait_until='domcontentloaded', timeout=60000)
            yield
            await context.close()
    finally:
        display.terminate()
        display.wait(timeout=10)

app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

def authorize(value):
    if not TOKEN or not secrets.compare_digest(value, 'Bearer '+TOKEN):
        raise HTTPException(401)

@app.get('/screen')
async def screen(authorization: str = Header(default='')):
    authorize(authorization)
    async with app.state.lock:
        page = app.state.context.pages[-1]
        return Response(await page.screenshot(type='jpeg', quality=75), media_type='image/jpeg', headers={'Cache-Control':'no-store'})

@app.post('/input')
async def interact(value: Input, authorization: str = Header(default='')):
    authorize(authorization)
    async with app.state.lock:
        page = app.state.context.pages[-1]
        if value.action == 'click': await page.mouse.click(value.x, value.y)
        elif value.action == 'text': await page.keyboard.insert_text(value.text)
        elif value.action == 'key' and value.text in {'Enter','Tab','Backspace','Escape','Control+A','ArrowDown','ArrowUp'}: await page.keyboard.press(value.text)
        elif value.action == 'scroll': await page.mouse.wheel(0, 600 if value.text == 'down' else -600)
        else: raise HTTPException(422)
    return {'ok': True, 'forwarding': False}

@app.get('/healthz')
async def health(): return {'ok': True, 'forwarding': False}

if __name__ == '__main__':
    os.umask(0o077)
    uvicorn.run(app, host='0.0.0.0', port=8094, access_log=False)
