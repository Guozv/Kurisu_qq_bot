import asyncio

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.worker import run_worker
from services.ddl_reminder import ReminderService


async def main() -> None:
    settings = Settings()
    db = Database(settings.database_path)
    service = ReminderService(settings, db)
    await run_worker("ddl", service.tick, settings.ddl_poll_seconds, settings, db)


if __name__ == "__main__":
    asyncio.run(main())
