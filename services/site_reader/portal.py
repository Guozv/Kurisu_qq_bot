"""Structural diagnostics for the approved HUB menu. No HTML, row text or account data."""

from __future__ import annotations

from contextlib import suppress
from urllib.parse import urlsplit

from . import qr
from .hub import APP


class Shape:
    def __init__(self):
        self.info = {}
        self.targets = {}
        self.denied = set()

    def observe(self, page):
        def failed(request):
            if request.resource_type not in {"document", "xhr", "fetch"}:
                return
            u = urlsplit(request.url)
            label = "other"
            if u.netloc in APP:
                label = "plain" if u.scheme == "http" else "post" if request.method == "POST" else "hub"
            self.denied.add(label)

        page.on("requestfailed", failed)

    async def portal(self, page):
        if self.info.get("matches"):
            return
        with suppress(Exception):
            u = urlsplit(page.url)
            qr.eligible_url(page.url)
            self.info = await page.evaluate(
                r"""labels=>{
              const count=s=>Math.min(document.querySelectorAll(s).length,99);
              const text=document.body.innerText.slice(0,2000);
              const nodes=Array.from(document.querySelectorAll('a,button,li,div,span,[role=menuitem]')).slice(0,3000);
              const matches={};
              for (const [key, choices] of Object.entries(labels)){
                const n=nodes.filter(n=>!n.closest("table,form") && choices.includes(n.textContent.replace(/\s+/g,"")));
                if(n.length)matches[key]=[n.length,n.filter(n=>n.getClientRects().length).length];
              }
              return {menus:count(".el-menu-item,[role=menuitem]"),headers:count(".el-submenu__title"),
                      frames:count("iframe"), links:count("a"), tables:count("table"),
                      login:/登录系统|统一身份认证|请登录|重新登录/.test(text),
                      error:/系统异常|无权访问|拒绝访问|禁止访问|请求失败|系统错误|页面不存在|出错了/.test(text),
                      empty:!text.trim(),matches};
            }""",
                qr.LINKS,
            )
            self.info["location"] = "root" if u.path == "/" else "app"
            self.info["fragment"] = bool(u.fragment)

    def report(self):
        return {"layout": self.info, "checks": self.targets, "requests": sorted(self.denied)}
