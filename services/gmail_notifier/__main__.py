from __future__ import annotations

import asyncio

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.llm import LLMClient
from packages.core.worker import run_worker
from .service import GmailNotifier


def main() -> None:
    settings = Settings()
    db = Database(settings.database_path)
    notifier = GmailNotifier(settings, db, LLMClient(settings))
    from .reader import ReadWorker

    async def serve():
        reader = asyncio.create_task(ReadWorker(settings, db, notifier.api).serve())
        try:
            await run_worker("gmail", notifier.tick, settings.gmail_poll_seconds, settings, db)
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)

    asyncio.run(serve())


if __name__ == "__main__":
    main()
