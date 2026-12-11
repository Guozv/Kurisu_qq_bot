import asyncio
import time

from packages.core.config import Settings
from packages.core.worker import serve
from services.steam_notifier import SteamService
from services.steam_notifier.board_data import publish_if_due


def task(settings, db):
    service = SteamService(settings, db)

    async def tick():
        status = await service.tick()
        if status in {"ok", "awaiting_configuration", "rate_limited"}:
            catalog = await service.queries.warm()
            if catalog in {"ok", "partial"}:
                await publish_if_due(service)
            if catalog in {"disabled", "not_configured"}:
                db.set_state("health", "steam_catalog", {"at": time.time(), "status": catalog})
        else:
            db.set_state("health", "steam_catalog", {"at": time.time(), "status": status})
        return status

    # Check the daily send schedule every minute; SteamService independently
    # persists and enforces the hourly external price refresh interval.
    return tick, 60, 600


async def main():
    await serve({"steam": task}, Settings())


if __name__ == "__main__":
    asyncio.run(main())
