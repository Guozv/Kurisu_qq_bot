"""Small read-only Gmail REST client. Exceptions never include token material."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import httpx
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials

from .auth import SCOPES, credential_revision, save_credentials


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
        self._revision = None
        self._generation = 0
        self._bound_generation = ContextVar("gmail_profile_generation", default=None)
        self.on_change = None

    def check_authorization(self):
        """A token path can be re-authorized while either consumer is processing a batch."""
        try:
            current = credential_revision(self.token_file)
        except OSError:
            current = None
        if self._revision is not None and current != self._revision:
            self._credentials = None
            self._generation += 1
            self._revision = None
            if self.on_change:
                self.on_change()
        return current

    def ensure_current(self):
        self.check_authorization()
        generation = self._bound_generation.get()
        if generation is not None and generation != self._generation:
            raise AuthorizationRequired("Gmail authorization changed")

    def configured(self) -> bool:
        self.check_authorization()
        return self.token_file.is_file()

    async def _token(self) -> str:
        async with self._lock:
            try:
                revision = self.check_authorization()
                if revision is None:
                    raise AuthorizationRequired("Gmail authorization required")
                if self._credentials is None:
                    self._revision = revision
                    self._credentials = Credentials.from_authorized_user_file(str(self.token_file), SCOPES)
                    if self.check_authorization() != revision:
                        raise AuthorizationRequired("Gmail authorization changed")
                creds = self._credentials
                if not creds.valid:
                    if not creds.refresh_token:
                        raise AuthorizationRequired("Gmail authorization required")
                    await asyncio.to_thread(creds.refresh, Request())
                    if self.check_authorization() != revision or self._credentials is not creds:
                        raise AuthorizationRequired("Gmail authorization changed")
                    self._revision = save_credentials(self.token_file, creds.to_json(), expected=revision)
                return str(creds.token)
            except (RefreshError, ValueError, OSError):
                self._credentials = None
                raise AuthorizationRequired("Gmail authorization required") from None

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict:
        token = await self._token()
        generation = self._generation
        if path != "profile":
            self.ensure_current()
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
        self.check_authorization()
        if self._generation != generation:
            raise AuthorizationRequired("Gmail authorization changed")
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
        profile = await self._get("profile")
        self._bound_generation.set(self._generation)
        return profile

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

    async def patrol_page(self, query: str, token: str) -> dict:
        """Independent from interactive search and ordinary forwarding/history state."""
        params = {"q": query, "maxResults": 10, "includeSpamTrash": "false"}
        if token:
            params["pageToken"] = token
        return await self._get("messages", params)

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
