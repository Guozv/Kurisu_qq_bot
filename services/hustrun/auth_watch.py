"""Periodic read-only campus authentication checks; never replays CAS login."""

import asyncio
import time

from .runtime import home
from hustrun.config import load_auth_config
import httpx
from types import SimpleNamespace
from .records import RecordsService, RecordsError, PATHS
from hustrun.signer import PythonSigner


class AuthWatch:
    def __init__(self, store, *, probe=None, loader=None):
        self.store = store
        self.probe = probe or self.remote_probe
        self.loader = loader or (
            lambda u: load_auth_config(str(home(store.s, u["qq"], u["revision"]) / "config.yaml"))
        )
        self.slots = asyncio.Semaphore(2)
        self.reader = RecordsService(store)

    async def remote_probe(self, auth):
        # A real authenticated business read, not merely a server clock endpoint.
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
            with PythonSigner() as signer:
                try:
                    await self.reader.get(client, auth, signer, PATHS["summary"], {"xh": auth.xh})
                    return SimpleNamespace(ok=True, api_code=None, http_status=200)
                except RecordsError as exc:
                    return SimpleNamespace(
                        ok=False, api_code=None, http_status=0, credentials_unavailable=exc.code == "auth"
                    )

    async def scan(self):
        if not self.store.enabled():
            return "disabled"
        with self.store.db.transaction() as c:
            users = [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM hust_users WHERE bot=? AND active=1 AND configured=1 AND account IS NOT NULL",
                    (self.store.bot,),
                )
            ]
        unknown = 0
        invalid = 0

        async def check(user):
            nonlocal unknown, invalid
            async with self.slots:
                try:
                    if user["token_exp"] <= self.store.clock():
                        self.store.invalidate_login(user)
                        invalid += 1
                        return
                    auth = self.loader(user)
                    if not auth.token or not auth.secret or auth.is_token_expired:
                        self.store.invalidate_login(user)
                        invalid += 1
                        return
                    result = await self.probe(auth)
                    if (
                        str(result.api_code) == "2001"
                        or result.http_status == 401
                        or getattr(result, "credentials_unavailable", False)
                    ):
                        self.store.invalidate_login(user)
                        invalid += 1
                    elif not result.ok:
                        unknown += 1
                except Exception:
                    # Network and filesystem errors are not proof of revoked authorization.
                    unknown += 1

        await asyncio.gather(*(check(u) for u in users))
        status = "partial" if unknown else "ok"
        self.store.db.set_state(
            "health",
            "hustrun_auth",
            {
                "at": self.store.clock(),
                "status": status,
                "checked": len(users),
                "invalid": invalid,
                "unknown": unknown,
            },
        )
        return status

    async def run(self):
        while True:
            try:
                await self.scan()
            except Exception as exc:
                self.store.db.set_state(
                    "health",
                    "hustrun_auth",
                    {"at": time.time(), "status": "error", "error": type(exc).__name__},
                )
            await asyncio.sleep(300)
