import asyncio
import base64
import re

import httpx


class SendRejected(RuntimeError):
    pass


class SendUncertain(RuntimeError):
    def __init__(self, *args, reason="acknowledgement_missing"):
        super().__init__(*args)
        self.reason = reason


class NapCatClient:
    def __init__(self, settings, transport=None):
        self.settings = settings
        self.transport = transport

    async def call(self, action, params, *, timeout=20, media=False):
        async with httpx.AsyncClient(timeout=timeout, transport=self.transport) as client:
            response = await client.post(self.settings.napcat_http_url.rstrip("/") + "/" + action,
                                         headers={"Authorization": "Bearer " + self.settings.onebot_access_token.get_secret_value()},
                                         json=params)
            response.raise_for_status()
            data = response.json()
            if data.get("status") != "ok" or data.get("retcode") != 0:
                if media:
                    details = " ".join(value for value in (data.get("message"), data.get("wording")) if isinstance(value, str))
                    reason = ("qq_media_transfer_failed" if "rich media transfer failed" in details.lower()
                              else "acknowledgement_missing")
                    raise SendUncertain("Media action result was not confirmed", reason=reason)
                raise SendRejected("OneBot rejected action")
            return data.get("data")

    async def ready(self):
        if not self.settings.bot_qq or not self.settings.onebot_access_token.get_secret_value():
            return False
        try:
            data = await self.call("get_login_info", {})
            status = await self.call("get_status", {})
            return int(data.get("user_id", 0)) == self.settings.bot_qq and status.get("online") is True
        except (httpx.HTTPError, ValueError, KeyError, TypeError, SendRejected):
            return False

    async def send(self, kind, target_id, body):
        params = {"message": [{"type": "text", "data": {"text": body}}]}
        params["user_id" if kind == "private" else "group_id"] = target_id
        try:
            return await self.call("send_private_msg" if kind == "private" else "send_group_msg", params)
        except SendRejected:
            raise
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            # No acknowledgement: sending may already have succeeded.
            raise SendUncertain("Missing send acknowledgement") from None

    def _forward_messages(self, title, nodes, name):
        if (not isinstance(title, str) or not 1 <= len(title) <= 1000
                or not isinstance(nodes, list) or not 1 <= len(nodes) <= 49
                or any(not isinstance(text, str) or not 1 <= len(text) <= 3500 for text in nodes)
                or not isinstance(name, str) or not 1 <= len(name) <= 100
                or not self.settings.bot_qq):
            raise ValueError("Invalid forward notification")
        return [{"type": "node", "data": {
            "name": name, "uin": str(self.settings.bot_qq),
            "content": [{"type": "text", "data": {"text": text}}],
        }} for text in [title, *nodes]]

    async def send_forward(self, kind, target_id, title, nodes, *, name="Kurisu · Pixiv"):
        if kind not in {"private", "group"} or type(target_id) is not int or target_id <= 0:
            raise ValueError("Invalid forward target")
        messages = self._forward_messages(title, nodes, name)
        target = "user_id" if kind == "private" else "group_id"
        action = "send_private_forward_msg" if kind == "private" else "send_group_forward_msg"
        try:
            return await self.call(action, {target: target_id, "messages": messages})
        except SendRejected:
            raise
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise SendUncertain("Missing forward acknowledgement") from None

    async def send_group_forward(self, group_id, title, nodes):
        if not isinstance(group_id, int) or isinstance(group_id, bool) or group_id <= 0:
            raise ValueError("Invalid forward notification")
        return await self.send_forward("group", group_id, title, nodes, name="Kurisu · Steam")

    async def send_cs_result(self, group_id, summary, images, source_url, player_notes=None):
        if (type(group_id) is not int or group_id <= 0 or not isinstance(images, list) or not 1 <= len(images) <= 5
                or any(type(image) is not bytes or len(image) > 1024 * 1024
                       or not image.startswith(b"\x89PNG\r\n\x1a\n") for image in images)
                or player_notes is not None and (not isinstance(player_notes, list) or len(player_notes) > 2)
                or not isinstance(source_url, str)
                or not re.fullmatch(r"https://www\.hltv\.org/matches/[1-9][0-9]{0,11}(?:/[a-zA-Z0-9_-]{1,240})?/?",
                                    source_url)):
            raise ValueError("Invalid CS2 group result payload")
        name = "Kurisu · CS2"
        nodes = self._forward_messages(summary, [*(player_notes or []), f"数据来源：HLTV\n{source_url}"], name)
        image_nodes = [{"type": "node", "data": {"name": name, "uin": str(self.settings.bot_qq), "content": [
            {"type": "image", "data": {"file": "base64://" + base64.b64encode(image).decode("ascii")}},
        ]}} for image in images]
        return await self._media_call("send_group_forward_msg", {"group_id": group_id,
                                    "messages": [*nodes[:-1], *image_nodes, nodes[-1]]}, timeout=90)

    async def send_media(self, kind, target_id, url, name, *, as_file=False, provider="bili"):
        if provider == "bili":
            base = self.settings.bili_internal_url
        elif provider == "pixiv" and as_file:
            base = self.settings.pixiv_internal_url
        else:
            raise ValueError("Invalid media provider")
        prefix = base.rstrip("/") + "/media/"
        if (kind not in {"private", "group"} or not isinstance(target_id, int) or isinstance(target_id, bool) or target_id <= 0
                or not isinstance(url, str) or not url.startswith(prefix)
                or not re.fullmatch(r"[A-Za-z0-9_-]{40,64}", url[len(prefix):])
                or not isinstance(name, str) or not 1 <= len(name.encode("utf-8")) <= 240
                or any(character in name for character in ("/", "\\", "\n", "\r", "\0"))):
            raise ValueError("Invalid scoped media notification")
        target = "user_id" if kind == "private" else "group_id"
        if as_file:
            action = "upload_private_file" if kind == "private" else "upload_group_file"
            parameters = {target: target_id, "file": url, "name": name}
            if provider == "pixiv":
                parameters["upload_file"] = True
        else:
            action = "send_private_msg" if kind == "private" else "send_group_msg"
            parameters = {target: target_id, "message": [{"type": "video", "data": {"file": url, "name": name}}]}
        timeout = self.settings.pixiv_media_timeout if provider == "pixiv" else self.settings.bili_media_timeout
        return await self._media_call(action, parameters, timeout=timeout,
                                      receipt_field="file_id" if as_file else "message_id")

    async def send_images(self, kind, target_id, images, caption, *, forward=False):
        prefix = self.settings.pixiv_internal_url.rstrip("/") + "/media/"
        if (kind not in {"private", "group"} or type(target_id) is not int or target_id <= 0
                or not isinstance(images, list) or not 1 <= len(images) <= self.settings.pixiv_max_pages
                or not isinstance(caption, str) or not 1 <= len(caption) <= 2000 or not self.settings.bot_qq
                or (not forward and len(images) != 1)):
            raise ValueError("Invalid scoped image notification")
        for image in images:
            if (not isinstance(image, dict) or type(image.get("page")) is not int or image["page"] <= 0
                    or not isinstance(image.get("url"), str) or not image["url"].startswith(prefix)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{40,64}", image["url"][len(prefix):])):
                raise ValueError("Invalid scoped image reference")
        target = "user_id" if kind == "private" else "group_id"
        if forward:
            nodes = [{"type": "node", "data": {
                "name": "Kurisu · Pixiv", "uin": str(self.settings.bot_qq), "content": [
                    {"type": "text", "data": {"text": caption + f"\nP{image['page']}"}},
                    {"type": "image", "data": {"file": image["url"]}},
                ],
            }} for image in images]
            action = "send_private_forward_msg" if kind == "private" else "send_group_forward_msg"
            parameters = {target: target_id, "messages": nodes}
        else:
            action = "send_private_msg" if kind == "private" else "send_group_msg"
            parameters = {target: target_id, "message": [{"type": "image", "data": {"file": images[0]["url"]}}]}
        return await self._media_call(action, parameters, timeout=self.settings.pixiv_media_timeout)

    async def _media_call(self, action, parameters, *, timeout, receipt_field="message_id"):
        try:
            async with asyncio.timeout(timeout):
                data = await self.call(action, parameters, timeout=timeout, media=True)
            receipt = data.get(receipt_field) if isinstance(data, dict) else None
            if not isinstance(receipt, (int, str)) or isinstance(receipt, bool) or receipt == "":
                raise SendUncertain("Media receipt was missing")
            return data
        except (SendRejected, SendUncertain):
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise SendRejected("Media connection was not established") from None
        except httpx.HTTPStatusError as exc:
            if 400 <= exc.response.status_code < 500:
                raise SendRejected("Media request was rejected before execution") from None
            raise SendUncertain("Media HTTP result was not confirmed") from None
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError):
            raise SendUncertain("Missing media acknowledgement") from None
