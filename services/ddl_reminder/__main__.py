import asyncio

from packages.core.config import Settings
from packages.core.worker import serve
from services.ddl_reminder import ReminderService


def task(settings, db):
    service = ReminderService(settings, db)
    return service.tick, settings.ddl_poll_seconds, 45


async def main():
    await serve({"ddl": task}, Settings())


if __name__ == "__main__":
    asyncio.run(main())
