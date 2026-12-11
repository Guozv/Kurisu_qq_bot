import asyncio

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.worker import run_worker
from services.steam_notifier import SteamService


async def main():
    settings = Settings()
    db = Database(settings.database_path)
    service = SteamService(settings, db)

    async def tick():
        status = await service.tick()
        if status in {"ok", "awaiting_configuration", "rate_limited"}:
            await service.queries.warm()
        return status

    # Check the daily send schedule every minute; SteamService independently
    # persists and enforces the hourly external price refresh interval.
    await run_worker("steam", tick, 60, settings, db)


if __name__ == "__main__":
    asyncio.run(main())
