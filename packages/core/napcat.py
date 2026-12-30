import asyncio
import base64
import hashlib
import json
import re
import secrets
import tempfile
import time
from pathlib import PurePosixPath

import httpx

from packages.core.bilibili import BiliError
from packages.core.pixiv import PixivError

# NeroNet 2.2.2 accepts 64 MiB JSON requests and 8 MiB decoded stream chunks.
_NERONET_JSON_BUDGET = 32 * 1024 * 1024
_NERONET_STREAM_CHUNK = 4 * 1024 * 1024
_BILI_TICKET = re.compile(r"http://bilibili:8092/media/[A-Za-z0-9_-]{40,64}")
_PIXIV_TICKET = re.compile(r"http://pixiv:8093/media/[A-Za-z0-9_-]{40,64}")
_PIXIV_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}


def _json_bytes(value):
    # Match the JSON serialization used by httpx for the actual request body.
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _base64_bytes(size):
    return 4 * ((size + 2) // 3)


def _inline(content):
    return "base64://" + base64.b64encode(content).decode("ascii")


_MESSAGE_ACTIONS = {"send_private_msg", "send_group_msg", "send_private_forward_msg", "send_group_forward_msg"}
_FILE_ACTIONS = {"upload_private_file", "upload_group_file"}
_FORWARD_REJECTIONS = {
    "NERONET_ACTION_DISABLED", "NERONET_ACTION_FORBIDDEN",
    "NERONET_ACTION_UNSUPPORTED", "NERONET_MEDIA_TOO_LARGE",
}
_ROUTE_REJECTIONS = {"NERONET_SEND_REJECTED", "NERONET_TARGET_UNKNOWN", "NERONET_USER_NOT_FOUND"}
_BILI_SOURCE_REJECTIONS = {
    "NERONET_DOWNLOAD_REFUSED": "source_refused", "NERONET_LOCAL_FILE_REFUSED": "source_refused",
    "NERONET_MEDIA_TOO_LARGE": "too_large", "NERONET_MEDIA_SOURCE_INVALID": "invalid_media",
}


class SendRejected(RuntimeError):
    pass


class PrivateRouteRejected(SendRejected):
    """NeroNet definitively rejected this private destination before delivery."""


class TempSessionUnavailable(SendRejected):
    """The recipient has no usable inbound temporary session for this group."""


class SendUncertain(RuntimeError):
    def __init__(self, *args, reason="acknowledgement_missing"):
        super().__init__(*args)
        self.reason = reason


def require_receipt(data, field="message_id"):
    """Validate the action-specific ID before confirming a delivery."""
    value = data.get(field) if isinstance(data, dict) else None
    if field == "message_id":
        if type(value) in (str, int) and re.fullmatch(r"-?[1-9][0-9]{0,19}", str(value)):
            return value
    elif field == "file_id":
        # File IDs can be opaque tokens. Zero and -1 are upload failure sentinels.
        if type(value) is int and value > 0:
            return value
        if (isinstance(value, str) and value and value.isprintable() and not any(c.isspace() for c in value)
                and not re.fullmatch(r"0+|-[0-9]+", value)):
            return value
    raise SendUncertain("Invalid OneBot delivery receipt")


def _error_code(data):
    """Do not let an explicit refusal mask a contradictory transport error."""
    details = [data[k] for k in ("message", "wording") if data.get(k) is not None]
    if any(not isinstance(value, str) for value in details):
        raise SendUncertain("Invalid OneBot error details")
    if any("rich media transfer failed" in value.lower() for value in details):
        raise SendUncertain("Media transfer not confirmed", reason="qq_media_transfer_failed")
    codes = {value.strip().partition(":")[0] for value in details if value.strip().startswith("NERONET_")}
    if len(codes) > 1 or any("NERONET_" in v.strip().removeprefix("NERONET_") for v in details):
        raise SendUncertain("Contradictory OneBot error codes")
    return next(iter(codes), None)


def _failed_without_receipt(data):
    return (isinstance(data, dict) and data.get("status") == "failed"
            and type(data.get("retcode")) is int and data["retcode"] > 0
            and data.get("data") in (None, {}) and "message_id" not in data and "file_id" not in data)


def rejected_forward(data):
    """Only definite failures before sending are safe to replace with plain text."""
    if not _failed_without_receipt(data) or data["retcode"] not in (1400, 1404):
        return False
    try:
        return _error_code(data) in _FORWARD_REJECTIONS
    except SendUncertain:
        return False


def _ack_object(pairs):
    # The default JSON decoder silently keeps the last contradictory key.
    data = dict(pairs)
    if len(data) != len(pairs):
        raise SendUncertain("Duplicate OneBot acknowledgement field")
    return data


def _delivery_ack(action, data, *, media, bili_source, neronet):
    if not isinstance(data, dict) or type(data.get("retcode")) is not int:
        raise SendUncertain("Invalid OneBot send acknowledgement")
    code = _error_code(data)
    if data.get("status") == "ok" and data["retcode"] == 0 and not code:
        receipt = data.get("data")
        field = "file_id" if action in _FILE_ACTIONS else "message_id"
        identifier = require_receipt(receipt, field)
        if field in data and (type(data[field]) is not type(identifier) or data[field] != identifier):
            raise SendUncertain("Conflicting OneBot delivery receipts")
        return receipt
    if not _failed_without_receipt(data):
        raise SendUncertain("Contradictory OneBot send acknowledgement")

    if bili_source and code in _BILI_SOURCE_REJECTIONS:
        raise BiliError(_BILI_SOURCE_REJECTIONS[code])
    if action == "send_private_msg" and neronet and not media:
        if code in _ROUTE_REJECTIONS:
            raise PrivateRouteRejected("Private destination rejected")
        if code in {"NERONET_ACTION_FORBIDDEN", "NERONET_ACTION_DISABLED"}:
            raise SendRejected("Private action not permitted")
        if code == "NERONET_TEMP_SESSION_UNKNOWN":
            raise TempSessionUnavailable("No active group temporary session")
    if code in _FORWARD_REJECTIONS and data["retcode"] in (1400, 1404):
        raise SendRejected("OneBot action rejected before execution")
    if code in _ROUTE_REJECTIONS or code == "NERONET_ACCOUNT_OR_NETWORK_UNAVAILABLE":
        raise SendRejected("OneBot send rejected")
    if not media and not neronet and not code and data["retcode"] == 100:
        # Compatible OneBot v11 uses 100 for invalid parameters. A generic
        # failed media response can also be a post-send transfer failure.
        raise SendRejected("OneBot send rejected")
    raise SendUncertain("OneBot delivery outcome not confirmed")


def _check_http_rejection(response, action, bili_source):
    """An HTTP refusal cannot override a conflicting OneBot delivery result."""
    body = response.content.strip()
    if not body:
        return
    try:
        data = json.loads(body, object_pairs_hook=_ack_object)
    except (ValueError, RecursionError):
        # A proxy may serve a plain-text or HTML rejection before OneBot.
        if (body.startswith((b"{", b"[")) or "json" in response.headers.get("content-type", "").lower()
                or b"message_id" in body or b"file_id" in body
                or b"NERONET_" in body or b"rich media transfer failed" in body.lower()):
            raise SendUncertain("Malformed OneBot acknowledgement on HTTP failure") from None
        return
    if isinstance(data, dict) and not data.keys() & {"data", "message_id", "file_id", "status", "retcode"}:
        if not _error_code(data):
            return  # A proxy error object without OneBot fields.
    # Definite OneBot refusals still raise SendRejected. Success in a failed
    # HTTP response cannot be considered either delivered or safe to resend.
    _delivery_ack(action, data, media=True, bili_source=bili_source, neronet=False)
    raise SendUncertain("Conflicting HTTP and OneBot delivery results")


class NapCatClient:
    def __init__(self, settings, transport=None):
        self.settings = settings
        self.transport = transport
        self._temp_membership_misses = {}
        self._temp_lookup_lock = asyncio.Lock()
        self._http_client: httpx.AsyncClient | None = None
        self._http_loop = None

    def _get_http_client(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        if self._http_client is None or self._http_client.is_closed or self._http_loop is not loop:
            self._http_client = httpx.AsyncClient(
                transport=self.transport,
                limits=httpx.Limits(max_connections=20, max_keepalive_connections=10, keepalive_expiry=30.0),
            )
            self._http_loop = loop
        return self._http_client

    async def close(self):
        client = self._http_client
        self._http_client = None
        self._http_loop = None
        if client is not None and not client.is_closed:
            await client.aclose()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self.close()

    async def call(self, action, params, *, timeout=20, media=False, max_response_bytes=None, bili_source=False):
        url = self.settings.napcat_http_url.rstrip("/") + "/" + action
        headers = {"Authorization": "Bearer " + self.settings.onebot_access_token.get_secret_value()}
        client = self._get_http_client()
        delivery = action in _MESSAGE_ACTIONS or action in _FILE_ACTIONS
        if max_response_bytes is None:
            response = await client.post(url, headers=headers, json=params, timeout=timeout)
            response.raise_for_status()
            body = response.content
        else:
            headers["Accept-Encoding"] = "identity"
            async with client.stream("POST", url, headers=headers, json=params, timeout=timeout) as response:
                response.raise_for_status()
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise SendRejected("Unsupported OneBot response encoding")
                length = response.headers.get("content-length")
                if length is not None and (not re.fullmatch(r"[0-9]{1,12}", length)
                                           or int(length) > max_response_bytes):
                    raise SendRejected("OneBot response was too large")
                body = bytearray()
                async for chunk in response.aiter_bytes(64 * 1024):
                    if len(body) + len(chunk) > max_response_bytes:
                        raise SendRejected("OneBot response was too large")
                    body.extend(chunk)
        if delivery:
            try:
                data = json.loads(body, object_pairs_hook=_ack_object)
            except (ValueError, RecursionError):
                raise SendUncertain("Invalid OneBot acknowledgement JSON") from None
            return _delivery_ack(action, data, media=media, bili_source=bili_source,
                                 neronet=getattr(self.settings, "qq_protocol_backend", "napcat") == "neronet")
        data = json.loads(body)
        if (not isinstance(data, dict) or data.get("status") != "ok"
                or type(data.get("retcode")) is not int or data["retcode"] != 0):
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

    async def _shared_group(self, user_id, allowed_groups):
        # Only read explicitly allowed groups. Cache misses, never use a stale positive as permission.
        async with self._temp_lookup_lock:
            now = time.monotonic()
            misses = self._temp_membership_misses
            for key in [k for k, expiry in misses.items() if expiry <= now]:
                del misses[key]
            for group in allowed_groups():
                if type(group) is not int or group <= 0 or (group, user_id) in misses or group not in allowed_groups():
                    continue
                try:
                    rows = await self.call("get_group_member_list", {"group_id": group, "no_cache": True},
                                           timeout=5, max_response_bytes=4 * 1024 * 1024)
                except (SendRejected, httpx.HTTPError, ValueError, TypeError, TimeoutError):
                    continue
                if not isinstance(rows, list):
                    continue
                needed = {str(user_id), str(self.settings.bot_qq)}
                for row in rows:
                    if isinstance(row, dict) and str(row.get("group_id")) == str(group):
                        needed.discard(str(row.get("user_id")))
                        if not needed:
                            return group
                misses[group, user_id] = time.monotonic() + 60
        return None

    async def send(self, kind, target_id, body, *, temporary_groups=None):
        params = {"message": [{"type": "text", "data": {"text": body}}]}
        params["user_id" if kind == "private" else "group_id"] = target_id
        try:
            try:
                return await self.call("send_private_msg" if kind == "private" else "send_group_msg", params)
            except PrivateRouteRejected:
                if (kind != "private" or temporary_groups is None or
                        getattr(self.settings, "qq_protocol_backend", "napcat") != "neronet"):
                    raise
                group = await self._shared_group(target_id, temporary_groups)
                if group is None or group not in temporary_groups():
                    raise
                # Keep the private recipient and literal text; never redirect the body to a group.
                return await self.call("send_private_msg", {**params, "group_id": group})
        except SendRejected:
            raise
        except (httpx.HTTPError, ValueError, KeyError, TypeError, TimeoutError, RecursionError):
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

    async def send_forward(self, kind, target_id, title, nodes, *, name="Kurisu · Pixiv", require_receipt=False):
        if kind not in {"private", "group"} or type(target_id) is not int or target_id <= 0:
            raise ValueError("Invalid forward target")
        messages = self._forward_messages(title, nodes, name)
        target = "user_id" if kind == "private" else "group_id"
        action = "send_private_forward_msg" if kind == "private" else "send_group_forward_msg"
        if require_receipt:
            return await self._media_call(action, {target: target_id, "messages": messages}, timeout=60)
        try:
            return await self.call(action, {target: target_id, "messages": messages})
        except SendRejected:
            raise
        except (httpx.HTTPError, ValueError, KeyError, TypeError, TimeoutError, RecursionError):
            raise SendUncertain("Missing forward acknowledgement") from None

    async def send_mail_forward(self, owner, title, nodes, images):
        """Only locally decoded mail assets. Text is always a literal segment."""
        if owner != self.settings.owner_qq or not images or len(images) + len(nodes) > 49:
            raise ValueError("Invalid mail forward")
        messages = self._forward_messages(title, nodes or [title], "Kurisu")[:1+len(nodes)]
        for data in images:
            messages.append({"type":"node","data":{"name":"Kurisu", "uin":str(self.settings.bot_qq),
                             "content":[{"type":"image","data":{"file":"base64://"+data}}]}})
        return await self._media_call("send_private_forward_msg", {"user_id":owner,"messages":messages}, timeout=60)

    async def send_group_forward(self, group_id, title, nodes):
        if not isinstance(group_id, int) or isinstance(group_id, bool) or group_id <= 0:
            raise ValueError("Invalid forward notification")
        return await self.send_forward("group", group_id, title, nodes, name="Kurisu · Steam")

    async def send_cs_result(self, group_id, summary, images, source_url, captions=None, *, owner_preview=False):
        # A finished series can include classic and detailed tables for both the last map and the series.
        if (type(group_id) is not int or group_id <= 0 or not isinstance(images, list) or len(images) > 4
                or any(type(image) is not bytes or len(image) > 1024 * 1024
                       or not image.startswith(b"\x89PNG\r\n\x1a\n") for image in images)
                or captions is not None and (not isinstance(captions, list) or len(captions) != len(images))
                or not isinstance(source_url, str)
                or not re.fullmatch(r"https://www\.hltv\.org/matches/[1-9][0-9]{0,11}(?:/[a-zA-Z0-9_-]{1,240})?/?",
                                    source_url)):
            raise ValueError("Invalid CS2 group result payload")
        name = "Kurisu · CS2"
        nodes = self._forward_messages(summary, [f"数据来源：HLTV\n{source_url}"], name)
        image_nodes = [{"type": "node", "data": {"name": name, "uin": str(self.settings.bot_qq), "content": [
            {"type": "image", "data": {"file": "base64://" + base64.b64encode(image).decode("ascii")}},
        ]}} for image in images]
        for node, caption in zip(image_nodes, captions or [], strict=False):
            node["data"]["content"].append({"type": "text", "data": {"text": caption}})
        action, destination = "send_group_forward_msg", "group_id"
        if owner_preview:
            if group_id != self.settings.owner_qq:
                raise ValueError("Private CS preview requires the configured owner")
            action, destination = "send_private_forward_msg", "user_id"
        return await self._media_call(action, {destination: group_id,
                                    "messages": [*nodes[:-1], *image_nodes, nodes[-1]]}, timeout=90)

    async def send_owner_pdf(self, name, content):
        """The caller revalidates the source and active owner just before delivery."""
        from packages.core.pdf_delivery import name_for_export
        target = self.settings.owner_qq
        if (not self.settings.bot_qq or not target or target == self.settings.bot_qq
                or not isinstance(content, bytes) or not content.startswith(b"%PDF-")
                or len(content) > 20 * 1024**2):
            raise SendRejected("Invalid private PDF")
        return await self._upload_owner_file(target, name_for_export(name), content)

    async def send_owner_table(self, name, content):
        from packages.core.workflow_delivery import valid_file
        target = self.settings.owner_qq
        if (not self.settings.bot_qq or not target or target == self.settings.bot_qq
                or not valid_file(name, content)):
            raise SendRejected("Invalid private spreadsheet")
        return await self._upload_owner_file(target, name, content)

    async def _upload_owner_file(self, target, name, content):
        params = {"user_id": target, "name": name, "file": _inline(content), "upload_file": True}
        if _json_bytes(params) > _NERONET_JSON_BUDGET:
            raise SendRejected("Private file exceeds upload budget")
        reply = await self._media_call("upload_private_file", params, timeout=90, receipt_field="file_id")
        receipt = str(reply["file_id"])
        return hashlib.sha256(receipt.encode()).hexdigest()

    async def send_media(self, kind, target_id, url, name, *, as_file=False, provider="bili", before_send=None,
                         expected_size=None, expected_sha256=None, check_staging=None):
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
        if getattr(self.settings, "qq_protocol_backend", "napcat") == "neronet":
            if as_file:
                parameters["upload_file"] = True
            return await self._send_neronet_media(action, parameters, url, timeout, provider, as_file,
                                                  expected_size, expected_sha256, check_staging, before_send)
        return await self._media_call(action, parameters, timeout=timeout,
                                      receipt_field="file_id" if as_file else "message_id")

    async def send_images(self, kind, target_id, images, caption, *, forward=False, before_send=None):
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
        if getattr(self.settings, "qq_protocol_backend", "napcat") == "neronet":
            return await self._send_neronet_pixiv_images(action, parameters, target, images, forward, before_send)
        return await self._media_call(action, parameters, timeout=self.settings.pixiv_media_timeout)

    async def _copy_ticket(self, client, url, file, limit, allowed_types, digest=None, *, ticket=_PIXIV_TICKET,
                           expected_size=None):
        if not ticket.fullmatch(url):
            raise ValueError("Invalid NeroNet media ticket origin")
        try:
            async with client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response:
                response.raise_for_status()
                if response.status_code != 200:
                    raise ValueError("Expected a complete media response")
                mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                encoding = response.headers.get("content-encoding", "identity").lower()
                length = response.headers.get("content-length")
                if mime not in allowed_types or encoding != "identity":
                    raise ValueError("Invalid media response")
                if length is not None and (not re.fullmatch(r"[0-9]{1,12}", length) or not 0 < int(length) <= limit):
                    raise ValueError("Invalid media length")
                if expected_size is not None and length is not None and int(length) != expected_size:
                    raise ValueError("Unexpected media length")
                size = 0
                async for chunk in response.aiter_bytes(256 * 1024):
                    size += len(chunk)
                    if size > limit:
                        raise ValueError("Media exceeds delivery limit")
                    file.write(chunk)
                    if digest is not None:
                        digest.update(chunk)
                if not size or (length is not None and size != int(length)) or (expected_size is not None and size != expected_size):
                    raise ValueError("Incomplete media")
                return size
        except httpx.HTTPError:
            # No OneBot send has taken place while retrieving the ticket.
            raise SendRejected("Media could not be read") from None

    async def _send_neronet_pixiv_images(self, action, parameters, target, images, forward, before_send):
        timeout = self.settings.pixiv_media_timeout
        maximum = min(self.settings.pixiv_max_image_bytes, 30 * 1024 * 1024)
        with tempfile.TemporaryFile() as file:
            offsets = []
            try:
                async with (asyncio.timeout(timeout),
                            httpx.AsyncClient(transport=self.transport, trust_env=False, timeout=20) as client):
                    for image in images:
                        offset = file.tell()
                        size = await self._copy_ticket(
                            client, image["url"], file, min(maximum, self.settings.pixiv_max_job_bytes - offset),
                            _PIXIV_IMAGE_TYPES)
                        offsets.append((offset, size))
            except TimeoutError:
                raise SendRejected("Pixiv media download timed out") from None

            key = "messages" if forward else "message"
            base = {target: parameters[target], key: []}
            overhead = _json_bytes(base)
            batches, batch, total = [], [], overhead
            for entry, (offset, size) in zip(parameters[key], offsets, strict=True):
                data = entry["data"]["content"][1]["data"] if forward else entry["data"]
                data["file"] = "base64://"
                encoded = _json_bytes(entry) + _base64_bytes(size)
                if overhead + encoded > _NERONET_JSON_BUDGET:
                    raise ValueError("Pixiv image cannot fit a NeroNet request")
                if batch and total + encoded + 1 > _NERONET_JSON_BUDGET:
                    batches.append(batch)
                    batch, total = [], overhead
                total += encoded + bool(batch)
                batch.append((entry, data, offset, size))
            batches.append(batch)

            receipt = None
            for batch in batches:
                try:
                    for _entry, data, offset, size in batch:
                        file.seek(offset)
                        raw = file.read(size)
                        if len(raw) != size:
                            raise OSError("Incomplete media spool")
                        data["file"] = _inline(raw)
                        del raw
                    if before_send is not None:
                        before_send()
                    receipt = await self._media_call(action, {**base, key: [b[0] for b in batch]}, timeout=timeout)
                except (SendRejected, PixivError, OSError, ValueError):
                    if receipt is not None:
                        # A retry of the whole job would duplicate confirmed batches.
                        raise SendUncertain("Pixiv forward was partially delivered") from None
                    raise
                finally:
                    for _entry, data, _offset, _size in batch:
                        data["file"] = "base64://"
            return receipt

    async def _send_neronet_media(self, action, parameters, url, timeout, provider, as_file,
                                  expected_size, expected_sha256, check_staging, before_send):
        bili = provider == "bili"
        if bili:
            maximum = self.settings.bili_max_file_bytes
            if not as_file:
                maximum = min(maximum, self.settings.bili_video_max_bytes)
            if (type(expected_size) is not int or expected_size <= 0 or not isinstance(expected_sha256, str)
                    or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256)):
                raise BiliError("invalid_media")
            if expected_size > maximum:
                raise BiliError("too_large")
            limit, types, ticket, filename = expected_size, {"video/mp4"}, _BILI_TICKET, "media.mp4"
        else:
            limit = min(self.settings.pixiv_max_job_bytes, 200 * 1024 * 1024) + 65536
            types, ticket, filename = _PIXIV_IMAGE_TYPES | {"application/zip", "text/plain"}, _PIXIV_TICKET, "asset"

        digest = hashlib.sha256()
        sending = False
        try:
            async with asyncio.timeout(timeout):
                if check_staging:
                    check_staging()
                with tempfile.TemporaryFile() as file:
                    async with httpx.AsyncClient(transport=self.transport, trust_env=False, follow_redirects=False, timeout=20) as client:
                        size = await self._copy_ticket(client, url, file, limit, types, digest, ticket=ticket,
                                                       expected_size=expected_size)
                    checksum = digest.hexdigest()
                    if bili and checksum != expected_sha256:
                        raise BiliError("invalid_media")
                    file.seek(0)
                    field = parameters if as_file else parameters["message"][0]["data"]
                    field["file"] = "base64://"
                    if _json_bytes(parameters) + _base64_bytes(size) <= _NERONET_JSON_BUDGET:
                        content = file.read(size)
                        if len(content) != size:
                            raise OSError("Incomplete media spool")
                        field["file"] = _inline(content)
                        del content
                    else:
                        field["file"] = await self._stage_neronet_file(file, size, checksum, filename, timeout, check_staging)
                if before_send:
                    before_send()
                sending = True
                return await self._media_call(action, parameters, timeout=timeout,
                                              receipt_field="file_id" if as_file else "message_id", bili_source=bili)
        except (BiliError, PixivError):
            raise
        except TimeoutError:
            if sending:
                raise SendUncertain("Missing media acknowledgement") from None
            raise SendRejected("Media preparation timed out") from None
        except ValueError:
            if sending:
                raise SendUncertain("Invalid final acknowledgement") from None
            if bili:
                raise BiliError("invalid_media") from None
            raise
        except OSError:
            if sending:
                raise SendUncertain("Media action outcome unknown") from None
            raise SendRejected("Media spool unavailable") from None

    async def _stage_neronet_file(self, file, size, sha256, filename, timeout, check_staging):
        stream_id = secrets.token_hex(16)
        chunks = (size + _NERONET_STREAM_CHUNK - 1) // _NERONET_STREAM_CHUNK
        complete = False
        try:
            async with asyncio.timeout(timeout):
                for index in range(chunks):
                    if check_staging:
                        check_staging()
                    amount = min(_NERONET_STREAM_CHUNK, size - index * _NERONET_STREAM_CHUNK)
                    chunk = file.read(amount)
                    if len(chunk) != amount:
                        raise OSError("Incomplete media spool")
                    params = {"stream_id": stream_id, "chunk_index": index,
                              "chunk_data": base64.b64encode(chunk).decode("ascii")}
                    if index == 0:
                        params.update(total_chunks=chunks, file_size=size, expected_sha256=sha256,
                                      filename=filename)
                    # Finish separately. Acknowledgement loss during staging cannot deliver to QQ.
                    data = await self.call("upload_file_stream", params, timeout=min(20, timeout), max_response_bytes=65536)
                    if not self._stream_ack(data, stream_id, chunks, index + 1, "stream", "chunk_received"):
                        raise SendRejected("NeroNet did not acknowledge the media chunk")
                if check_staging:
                    check_staging()
                data = await self.call("upload_file_stream", {"stream_id": stream_id, "is_complete": True,
                                       "file_retention": 15 * 60 * 1000}, timeout=min(60, timeout), max_response_bytes=65536)
                if (not self._stream_ack(data, stream_id, chunks, chunks, "response", "file_complete")
                        or type(data.get("file_size")) is not int or data["file_size"] != size or data.get("sha256") != sha256
                        or data.get("file_name") != filename):
                    raise SendRejected("NeroNet did not verify the media file")
                path = data.get("file_path")
                parsed = PurePosixPath(path) if isinstance(path, str) else PurePosixPath()
                if (not parsed.is_absolute() or str(parsed) != path or path.startswith("//") or ".." in parsed.parts or "\\" in path
                        or parsed.parts[-4:] != ("stream", "files", stream_id, filename)):
                    raise SendRejected("NeroNet returned an invalid media path")
                complete = True
                return path
        except (BiliError, PixivError):
            raise
        except (httpx.HTTPError, TimeoutError, TypeError, ValueError, AttributeError):
            raise SendRejected("NeroNet media stream did not complete") from None
        finally:
            if not complete:
                # Reset only our stream, never the shared NeroNet stream directory.
                try:
                    await self.call("upload_file_stream", {"stream_id": stream_id, "reset": True}, timeout=3)
                except (SendRejected, httpx.HTTPError, TypeError, ValueError, AttributeError):
                    pass

    @staticmethod
    def _stream_ack(data, stream_id, chunks, received, kind, status):
        return (isinstance(data, dict) and data.get("stream_id") == stream_id
                and data.get("type") == kind and data.get("status") == status
                and type(data.get("total_chunks")) is int and data["total_chunks"] == chunks
                and type(data.get("received_chunks")) is int and data["received_chunks"] == received)

    async def _media_call(self, action, parameters, *, timeout, receipt_field="message_id", bili_source=False):
        try:
            async with asyncio.timeout(timeout):
                data = await self.call(action, parameters, timeout=timeout, media=True, bili_source=bili_source)
            require_receipt(data, receipt_field)
            return data
        except (SendRejected, SendUncertain, BiliError):
            raise
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise SendRejected("Media connection was not established") from None
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in {401, 403, 413} or (not bili_source and exc.response.status_code == 400):
                _check_http_rejection(exc.response, action, bili_source)
                raise SendRejected("Media request was rejected before execution") from None
            raise SendUncertain("Media HTTP result was not confirmed") from None
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, RecursionError):
            raise SendUncertain("Missing media acknowledgement") from None
