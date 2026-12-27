"""Small read-only Gmail REST client. Exceptions never include token material."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from .auth import SCOPES, save_credentials


class GmailError(Exception):
    pass


class AuthorizationRequired(GmailError):
    pass


class HistoryExpired(GmailError):
    pass


class GmailClient:
    def __init__(self, token_file: Path, *, transport: httpx.AsyncBaseTransport | None = None):
        self.token_file = Path(token_file)
        self._credentials: Credentials | None = None
        self._transport = transport
        self._lock = asyncio.Lock()

    def configured(self) -> bool:
        return self.token_file.is_file()

    async def _token(self) -> str:
        async with self._lock:
            try:
                if self._credentials is None:
                    self._credentials = Credentials.from_authorized_user_file(str(self.token_file), SCOPES)
                if not self._credentials.valid:
                    if not self._credentials.refresh_token:
                        raise AuthorizationRequired("Gmail authorization required")
                    await asyncio.to_thread(self._credentials.refresh, Request())
                    save_credentials(self.token_file, self._credentials.to_json())
                return str(self._credentials.token)
            except (RefreshError, ValueError, FileNotFoundError):
                self._credentials = None
                raise AuthorizationRequired("Gmail authorization required") from None

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict:
        token = await self._token()
        async with httpx.AsyncClient(
            base_url="https://gmail.googleapis.com/gmail/v1/users/me/",
            timeout=30,
            transport=self._transport,
            headers={"Authorization": f"Bearer {token}", "User-Agent": "myllm-qqbot/0.1"},
        ) as client:
            try:
                result = await client.get(path, params=params)
            except httpx.HTTPError:
                raise GmailError("Gmail connection failed") from None
        if result.status_code == 401:
            self._credentials = None
            raise AuthorizationRequired("Gmail authorization required")
        if result.status_code == 404 and path == "history":
            raise HistoryExpired("Gmail history expired")
        if result.status_code == 404:
            return {}
        if not result.is_success:
            raise GmailError(f"Gmail HTTP {result.status_code}")
        try:
            return result.json()
        except ValueError:
            raise GmailError("Gmail invalid response") from None

    async def profile(self) -> dict:
        return await self._get("profile")

    async def history(self, start: str) -> tuple[list[str], str]:
        ids: dict[str, None] = {}
        token = None
        last_history = start
        while True:
            params = {"startHistoryId": start, "historyTypes": "messageAdded", "maxResults": 500}
            if token:
                params["pageToken"] = token
            result = await self._get("history", params)
            for event in result.get("history", []):
                for item in event.get("messagesAdded", []):
                    message_id = item.get("message", {}).get("id")
                    if message_id:
                        ids[message_id] = None
            last_history = str(result.get("historyId", last_history))
            token = result.get("nextPageToken")
            if not token:
                return list(ids), last_history

    async def matching_ids(self, query: str, since: float) -> set[str]:
        """Delegate arbitrary Gmail filter syntax to Gmail itself."""
        ids: set[str] = set()
        token = None
        while True:
            params = {
                "q": f"({query}) after:{max(0, int(since))}",
                "maxResults": 500,
                "includeSpamTrash": "false",
            }
            if token:
                params["pageToken"] = token
            result = await self._get("messages", params)
            ids.update(item["id"] for item in result.get("messages", []))
            token = result.get("nextPageToken")
            if not token:
                return ids

    async def search(self, query: str) -> list[dict]:
        data = await self._get("messages", {"q": query, "maxResults": 10, "includeSpamTrash": "false"})
        return data.get("messages", [])

    async def metadata(self, message_id: str) -> dict:
        return await self._get(
            f"messages/{message_id}", {"format": "metadata", "metadataHeaders": ["From", "Subject"]}
        )

    async def thread(self, thread_id: str) -> list[dict]:
        result = await self._get(
            f"threads/{thread_id}", {"format": "metadata", "metadataHeaders": ["From", "Subject"]}
        )
        return result.get("messages", [])

    async def message(self, message_id: str) -> dict:
        return await self._get(f"messages/{message_id}", {"format": "full"})

    async def attachment(self, message_id: str, attachment_id: str) -> dict:
        from urllib.parse import quote

        return await self._get(
            f"messages/{quote(message_id, safe='')}/attachments/{quote(attachment_id, safe='')}"
        )
