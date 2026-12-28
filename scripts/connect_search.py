"""Loopback-only, operator-started UI for Kurisu's independent ChatGPT connection."""

import argparse
import html
import secrets
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from packages.core.chatgpt_login import DEFAULT_DIR, ChatGPTLogin, LoginError

ERRORS = {
    "refresh_uncertain": "授权刷新结果无法确认，已停止重试，请重新连接。",
    "invalid_grant": "这次授权码已经失效。请重新连接，使用新的授权页面。",
    "invalid_client": "应用注册未被接受，请检查当前注册。",
    "token": "OpenAI 没有返回可用的访问凭据，请核对套餐授权。",
    "token_format": "OpenAI 返回的凭据类型或有效期无法识别。",
    "refresh": "OpenAI 没有返回可用的续期凭据。",
    "configuration": "本地连接设置格式不正确，请检查私有配置目录。",
    "local": "本机保存连接失败，请检查目录权限和可用空间。",
    "callback": "授权回调内容不完整，请重新打开连接页面。",
    "region": "OpenAI 提示当前地区暂不支持此服务。公开查询仍可使用百炼搜索。",
    "state": "登录链接已失效，请从本页重新连接。",
    "denied": "没有完成授权，原设置保持不变。",
    "client": "没有取得匹配的应用注册，请重新连接。",
    "identity": "账号校验失败，请用首次授权的账号重新连接。",
    "scope": "没有授权使用套餐，请重新连接。",
    "unauthorized": "授权失效或账号不具备此权限，请重新连接。",
    "models": "尚未获得可选模型，请刷新模型列表。",
    "expired": "授权已过期，请重新连接。",
    "directory_permissions": "需要权限为 0700 的独立凭据目录。",
}


def notice(error):
    code = (
        str(error) if isinstance(error, LoginError) else "local" if isinstance(error, OSError) else "callback"
    )
    if code in ERRORS:
        return code, ERRORS[code]
    stage, _, reason = code.partition("_")
    operation = {"exchange": "授权码交换", "keys": "签名公钥获取", "service": "模型服务连接"}.get(stage)
    if operation:
        if reason.startswith("http_") and reason[5:].isdigit() and len(reason) == 8:
            return code, f"{operation}失败（HTTP {reason[5:]}）。"
        why = {"network": "网络连接失败", "timeout": "请求超时", "json": "响应格式异常"}.get(reason)
        if why:
            return code, operation + "失败（" + why + "）。"
    return "callback", ERRORS["callback"]


def page(status, csrf, notice=""):
    def form(action, label, controls="", secondary=False):
        style = ' class="minor"' if secondary else ""
        return (
            f'<form method="post" action="/{action}"><input type="hidden" name="csrf" value="{csrf}">'
            f"{controls}<button{style}>{label}</button></form>"
        )

    name = html.escape(str(status.get("email", "")))
    ready = status["plan"] and status["model"]
    state = "已连接" if ready else ("待确认" if status["connected"] else "尚未连接")
    actions = ""
    if status["plan"]:
        if status["models"]:
            options = "".join(
                f'<option value="{html.escape(slug)}" {"selected" if slug == status["model"] else ""}>'
                f"{html.escape(label)}</option>"
                for slug, label in status["models"].items()
            )
            actions += form(
                "select", "保存模型", '<select name="model" aria-label="搜索模型">' + options + "</select>"
            )
        actions += form("catalog", "刷新模型列表", secondary=True)
    elif status["connected"]:
        notice = notice or "已完成身份验证，但尚未授予 ChatGPT 套餐权限。"
    actions += form("connect", "重新授权" if status["connected"] else "连接 ChatGPT", secondary=bool(ready))
    if status["connected"]:
        actions += form("logout", "断开 Kurisu 的连接", secondary=True)
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Kurisu · 连接 ChatGPT</title>
<style>
*{{box-sizing:border-box}}body{{font:16px/1.7 system-ui,sans-serif;margin:0;background:#f4f6f3;color:#1b343b}}
main{{max-width:530px;margin:8vh auto;padding:32px;background:#fff;border-radius:18px;border:1px solid #d6e2dc}}
header{{display:flex;justify-content:space-between;font-weight:700;color:#01665a}}
h1{{font-size:26px}}p{{margin:12px 0}}aside{{color:#536667;font-size:14px}}
button,select{{font:inherit;border:1px solid #d0e0da;border-radius:10px;padding:11px;background:white}}
button{{background:#076556;color:white;cursor:pointer;flex:1}}button.minor{{background:#f5f7f6;color:#19433e}}
form{{display:flex;gap:8px;margin-top:14px}}select{{max-width:65%}}.msg{{color:#93502b}}
footer{{font-size:13px;margin-top:22px;color:#536667}}a{{color:#076556}}
</style></head><body><main><header>KURISU <span>{state}</span></header>
<h1>连接 ChatGPT 服务</h1>
<p>{name}</p><p class="msg">{html.escape(notice)}</p>
<p>连接后可用于 Kurisu 的 GPT 聊天切换（#gpt）以及资料不足时的联网补查。</p>
<aside>仅提交必要的对话或公开查询，不读取账号外其他会话记录。可随时在此断开或切换模型。</aside>
{actions}<footer>请在 OpenAI 页面确认授权。完成后可以关闭标签页。<br>
如果 OpenAI 提示地区不可用，请查看<a href="https://help.openai.com/en/articles/7947663-chatgpt-and-openai-api-supported-countries-and-territories" rel="noreferrer">官方地区说明</a>。未连接时使用百炼。<br>
<a href="https://chatgpt.com/#settings/Usage" rel="noreferrer">管理 ChatGPT 用量</a></footer>
</main></body></html>"""


def handler(login):
    sessions = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            # The callback URL must not appear in request or error logs.
            pass

        @property
        def origin(self):
            return f"http://127.0.0.1:{self.server.server_port}"

        def respond(self, status=200, *, location="", body="", cookie=""):
            data = body.encode()
            self.send_response(status)
            for key, value in {
                "Content-Type": "text/html; charset=utf-8",
                "Cache-Control": "no-store",
                # Chromium sends Origin: null on form POST under no-referrer.
                # Keep the form same-origin, strip referrers on both OAuth redirects.
                "Referrer-Policy": "same-origin" if cookie else "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
                "Content-Length": str(len(data)),
            }.items():
                self.send_header(key, value)
            if cookie:
                self.send_header(
                    "Set-Cookie", f"kurisu_connect={cookie}; HttpOnly; SameSite=Lax; Path=/; Max-Age=3600"
                )
            if location:
                self.send_header("Location", location)
            self.end_headers()
            if data:
                self.wfile.write(data)

        def process(self, post):
            if self.headers.get("Host") != self.origin[7:] or (
                post and self.headers.get("Origin") != self.origin
            ):
                return self.respond(403)
            path = urlsplit(self.path)
            jar = SimpleCookie(self.headers.get("Cookie", ""))
            key = jar["kurisu_connect"].value if "kurisu_connect" in jar else ""
            session = sessions.get(key)
            if session and session["expires"] < time.monotonic():
                session = None
            if not post and path.path == "/":
                if not session:
                    if len(sessions) >= 32:
                        sessions.pop(next(iter(sessions)))
                    key = secrets.token_hex(32)
                    session = sessions[key] = dict(
                        csrf=secrets.token_hex(32), expires=time.monotonic() + 3600
                    )
                return self.respond(
                    cookie=key, body=page(login.status(), session["csrf"], session.pop("notice", ""))
                )
            if not session:
                return self.respond(403, body="请在最初打开此页面的浏览器里重新连接。")
            try:
                if not post:
                    if path.path != "/auth/callback":
                        return self.respond(404)
                    fields = parse_qs(path.query, max_num_fields=20, keep_blank_values=True)
                    if any(len(v) != 1 for v in fields.values()):
                        return self.respond(400)
                    login.finish(session.pop("attempt", None), {k: v[0] for k, v in fields.items()})
                else:
                    size = int(self.headers.get("Content-Length", 0))
                    if (
                        not 0 < size <= 2048
                        or self.headers.get_content_type() != "application/x-www-form-urlencoded"
                    ):
                        return self.respond(400)
                    fields = parse_qs(self.rfile.read(size).decode(), max_num_fields=4)
                    if fields.get("csrf") != [session["csrf"]]:
                        return self.respond(403)
                    if path.path == "/connect":
                        session["attempt"], url = login.begin(self.server.server_port)
                        return self.respond(303, location=url)
                    if path.path == "/logout":
                        session.pop("attempt", None)
                        if not login.logout():
                            session["notice"] = "已在本地断开，请到 ChatGPT 设置核对应用授权是否已撤销。"
                    elif path.path == "/catalog":
                        login.catalog()
                    elif path.path == "/select":
                        login.select(fields.get("model", [""])[0])
                    else:
                        return self.respond(404)
            except (LoginError, ValueError, TypeError, OSError, KeyError) as exc:
                code, session["notice"] = notice(exc)
                print("Kurisu connection failed", code, flush=True)
            self.respond(303, location="/")

        def do_POST(self):
            self.process(True)

        def do_GET(self):
            self.process(False)

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=16456)
    parser.add_argument("--directory", type=Path, default=DEFAULT_DIR)
    parser.add_argument("--seconds", type=int, default=3600)
    parser.add_argument("--socket-name", help=argparse.SUPPRESS)
    args = parser.parse_args()
    from packages.core import ai_egress
    if (args.directory / ai_egress.MARKER).exists():
        from packages.core.config import Settings
        from packages.core.db import Database
        ai_egress.configure(Database(Settings().database_path), args.directory)
    login = handler(ChatGPTLogin(args.directory))
    if args.socket_name:
        from socketserver import ThreadingUnixStreamServer
        import re

        if not re.fullmatch(r"[0-9a-f]{24}", args.socket_name):
            parser.error("Invalid socket name")
        address = args.directory / (args.socket_name + ".sock")
        server = ThreadingUnixStreamServer(str(address), login)
        server.server_port = args.port
    else:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), login)
    with server as httpd:
        print(f"Kurisu 连接管理 http://127.0.0.1:{httpd.server_port}/", flush=True)
        httpd.timeout = 2
        end = time.monotonic() + args.seconds
        while time.monotonic() < end and (not args.socket_name or address.exists()):
            httpd.handle_request()


if __name__ == "__main__":
    main()
