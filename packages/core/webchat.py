"""Owner-private client for the rendered ChatGPT browser bridge.

This module never forwards browser input to the model API. A timed-out chat
request can have been submitted already, so it is never retried automatically.
"""
import asyncio
import hashlib
import re
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from packages.core import ai_egress
from packages.core.gpt_recovery import GPTFailure
from packages.core.outbound_media import parse_chat_reply, sticker_chat_ok, sticker_prompt, strip_reply_controls


STATUSES = {
    "ready", "login_required", "verification_required", "unavailable", "busy",
    "bound", "new", "completed", "uncertain", "error",
}
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
CONVERSATION_PATH = re.compile(r"/c/[A-Za-z0-9_-]{8,128}\Z")


def conversation_url(value):
    """Only bind normal ChatGPT conversations; never accept an arbitrary URL."""
    try:
        url = urlsplit(value.strip())
        if (url.scheme != "https" or url.netloc != "chatgpt.com" or url.query or url.fragment
                or not CONVERSATION_PATH.fullmatch(url.path.rstrip("/"))):
            raise ValueError
    except (ValueError, AttributeError):
        raise ValueError("请提供 https://chatgpt.com/c/… 格式的对话链接。") from None
    return "https://chatgpt.com" + url.path.rstrip("/")


def web_request_id(bot_id, owner_id, message_id=None):
    if message_id is None:
        return "qq-" + uuid.uuid4().hex
    identity = f"{bot_id}:{owner_id}:{message_id}".encode()
    return "qq-" + hashlib.sha256(identity).hexdigest()


BRIDGE_BLOCKED = "GPT 专用线路已启用，网页聊天通道不可用。"


def bridge_blocked(settings, db):
    # The console runs outside the qqbot process. Check its shared policy and
    # marker too, even before the worker has observed a route transition.
    try:
        return (
            ai_egress.route()[0] is not None
            or db.get_state(ai_egress.NS, "policy") is not None
            or (Path(settings.chatgpt_search_dir) / ai_egress.MARKER).exists()
        )
    except (GPTFailure, OSError):
        return True


class WebChatClient:
    def __init__(self, settings, db, transport=None):
        self.settings, self.db, self.transport = settings, db, transport
        self.lock = asyncio.Lock()

    @property
    def blocked(self):
        return bridge_blocked(self.settings, self.db)

    @property
    def enabled(self):
        if self.blocked:
            return False
        return bool(self.db.get_state("features", "web", True) and self.db.get_state(
            "chatgpt_web", "enabled", self.settings.chatgpt_web_enabled))

    def set_enabled(self, enabled):
        if enabled and self.blocked:
            return False
        self.db.set_state("chatgpt_web", "enabled", bool(enabled))
        return True

    def _remember(self, result):
        self.db.set_state("health", "chatgpt_web", {"at": time.time(), "status": result["status"]})
        return result

    async def _request(self, action, **payload):
        if self.blocked:
            return {"status": "unavailable", "error_code": "dedicated_egress"}
        token = self.settings.chatgpt_web_token.get_secret_value()
        if not token or not self.settings.owner_qq:
            return self._remember({"status": "unavailable", "error_code": "not_configured"})
        data = {"owner_id": self.settings.owner_qq, "scope": "private", **payload}
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self.settings.chatgpt_web_timeout_seconds + 30, connect=10),
                transport=self.transport,
            ) as client:
                response = await client.post(
                    self.settings.chatgpt_web_url.rstrip("/") + "/" + action,
                    headers={"Authorization": "Bearer " + token}, json=data,
                )
            if response.status_code in {401, 403}:
                return self._remember({"status": "unavailable", "error_code": "authorization_failed"})
            if response.status_code == 409:
                return self._remember({"status": "busy"})
            if not response.is_success:
                # Error response bodies can contain prompts, URLs or browser details.
                status = "uncertain" if action == "chat" and response.status_code >= 500 else "error"
                return self._remember({"status": status, "error_code": "bridge_request_failed"})
            result = response.json()
            if not isinstance(result, dict) or result.get("status") not in STATUSES:
                raise ValueError("Invalid bridge response")
            safe = {"status": result["status"]}
            if result["status"] == "completed":
                reply = result.get("reply")
                if not isinstance(reply, str) or not reply.strip():
                    raise ValueError("Empty browser reply")
                safe["reply"] = reply[:24000]
                if len(reply) > 24000:
                    safe["reply"] += "\n\n（回复超过 24,000 字符，剩余内容请在已绑定的 ChatGPT 网页对话中查看。）"
            if isinstance(result.get("conversation_url"), str):
                try:
                    safe["conversation_url"] = conversation_url(result["conversation_url"])
                except ValueError:
                    pass
            if result["status"] == "completed" and len(result["reply"]) > 24000 and safe.get("conversation_url"):
                safe["reply"] += "\n" + safe["conversation_url"]
            error = result.get("error_code")
            if isinstance(error, str) and re.fullmatch(r"[a-z0-9_]{1,64}", error):
                safe["error_code"] = error
            return self._remember(safe)
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            return self._remember({"status": "uncertain" if action == "chat" else "unavailable",
                                   "error_code": "bridge_connection_failed"})

    async def status(self):
        return await self._request("status")

    async def bind(self, url):
        url = conversation_url(url)
        async with self.lock:
            return await self._request("bind", url=url)

    async def new(self):
        async with self.lock:
            return await self._request("new")

    async def result(self, request_id):
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            raise ValueError("请求编号格式无效。")
        return await self._request("result", request_id=request_id)

    async def send(self, text, request_id):
        if not isinstance(text, str) or not text.strip() or len(text) > 6000:
            raise ValueError("请发送 1 到 6,000 字符的文字。")
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            raise ValueError("请求编号格式无效。")
        async with self.lock:
            self.remember_request(request_id, "running")
            result = await self._request("chat", text=text, request_id=request_id)
            self.remember_request(request_id, result["status"])
            return result

    def remember_request(self, request_id, status):
        # Only request metadata is retained; prompts and replies stay in the conversation.
        key = f"{self.settings.bot_qq}:web_requests:{self.settings.owner_qq}"
        records = self.db.get_state("admin_workspace", key, [])
        previous = next((item for item in records if item["id"] == request_id), None)
        records = [item for item in records if item["id"] != request_id]
        self.db.set_state("admin_workspace", key, [{"id": request_id, "status": status,
                           "at": previous["at"] if previous else time.time()}, *records][:30])

    async def reply(self, text, *, bot_id, message_id=None, sticker_labels=(), inline_faces=False):
        request_id = web_request_id(bot_id, self.settings.owner_qq, message_id)
        if not sticker_chat_ok(text):
            sticker_labels, inline_faces = (), False
        if sticker_labels or inline_faces:
            text = text + "\n\n（本轮回复格式：" + sticker_prompt(sticker_labels, inline=inline_faces) + "）"
        result = await self.send(text, request_id)
        if result["status"] == "completed":
            parsed = parse_chat_reply(result["reply"], sticker_labels, inline=inline_faces)
            if parsed.mood or parsed.inline:
                return parsed
        return self.render(result, request_id=request_id)

    @staticmethod
    def render(result, request_id=None):
        status = result.get("status", "unavailable")
        if result.get("error_code") == "dedicated_egress":
            return BRIDGE_BLOCKED
        if status == "completed":
            return strip_reply_controls(result["reply"]) or "没能生成正文，请稍后再试。"
        if status == "ready":
            message = "ChatGPT 网页已就绪。"
        elif status == "bound":
            message = "已绑定 ChatGPT 对话；接下来的私聊会继续这条对话。"
        elif status == "new":
            message = "已切换到新的 ChatGPT 对话；原来的网页对话保留。"
        elif status == "login_required":
            message = "ChatGPT 网页需要登录，请通过服务器的浏览器登录入口完成登录，再发送 #web status 检查。"
        elif status == "verification_required":
            if result.get("error_code") == "external_auth_blocked":
                message = "Google 已拒绝当前浏览器的登录，网页转发已暂停。请使用账号支持的其他正常登录方式，或改用官方授权/API 接入。"
            else:
                message = "ChatGPT 网页正在等待人工验证，请在服务器浏览器中完成验证，再发送 #web status 检查。"
        elif status == "busy":
            message = "ChatGPT 网页正在处理上一条消息，请等待完成后再操作。"
        elif status == "uncertain":
            message = "这条消息可能已发到 ChatGPT，但尚未取得完整回复。请勿直接重发，以免重复提交。"
            if result.get("error_code") == "manual_verification":
                message += "\n网页需要人工验证，请在服务器浏览器中完成验证，再用 #web status 检查页面。"
            elif result.get("error_code") == "manual_sign_in":
                message += "\n网页登录已失效，请在服务器浏览器中重新登录，再用 #web status 检查页面。"
            if request_id:
                message += f"\n请求编号：{request_id}\n稍后用 #web result {request_id} 查询。"
        elif result.get("error_code") == "not_configured":
            message = "ChatGPT 网页桥接尚未配置，请先配置服务及连接令牌。"
        elif result.get("error_code") == "authorization_failed":
            message = "ChatGPT 网页桥接连接授权失败，请检查服务的连接令牌。"
        elif status == "error":
            message = "ChatGPT 网页未完成这次操作，请先用 #web status 检查页面状态。"
        else:
            message = "ChatGPT 网页桥接暂时不可用，请检查浏览器服务后用 #web status 重试。"
        if result.get("conversation_url"):
            message += "\n当前对话：" + result["conversation_url"]
        return message
