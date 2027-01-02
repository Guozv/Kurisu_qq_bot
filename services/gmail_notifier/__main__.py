from __future__ import annotations

import asyncio
from contextlib import closing

from packages.core.model_center.runtime import ModelRouter
from packages.core.personal_delivery import route
from packages.core.config import Settings
from packages.core.db import Database
from packages.core.llm import LLMClient
from packages.core.worker import run_worker
from .service import GmailNotifier


def _models(settings, db, llm):
    # The notifier owns the mailbox, not the QQ identity. Only the active owner's
    # published route can supply the bot ID. Never borrow another owner's router.
    with closing(db.connect()) as c:
        bot = route(c, settings).get("bot")
    if type(bot) is int and bot > 0 and bot != settings.owner_qq:
        return ModelRouter(settings.model_copy(update={"bot_qq": bot}), db, original=llm)
    return None


def main() -> None:
    settings = Settings()
    db = Database(settings.database_path)
    notifier = GmailNotifier(settings, db, LLMClient(settings))
    from .reader import ReadWorker

    async def serve():
        if models := _models(settings, db, notifier.llm):
            models.install()
        reader = asyncio.create_task(ReadWorker(settings, db, notifier.api).serve())
        try:
            await run_worker("gmail", notifier.tick, settings.gmail_poll_seconds, settings, db)
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    asyncio.run(serve())


if __name__ == "__main__":
    main()
