import httpx


class SendRejected(RuntimeError):
    pass


class SendUncertain(RuntimeError):
    pass


class NapCatClient:
    def __init__(self, settings, transport=None):
        self.settings = settings
        self.transport = transport

    async def call(self, action, params):
        async with httpx.AsyncClient(timeout=20, transport=self.transport) as client:
            response = await client.post(self.settings.napcat_http_url.rstrip("/") + "/" + action,
                                         headers={"Authorization": "Bearer " + self.settings.onebot_access_token.get_secret_value()},
                                         json=params)
            response.raise_for_status()
            data = response.json()
            if data.get("status") != "ok" or data.get("retcode") != 0:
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
