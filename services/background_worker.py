"""Combined process for the three independent notification and backup clocks."""
import asyncio

from packages.core.config import Settings
from packages.core.health import WORKER_START
from packages.core.maintenance import task as maintenance
from packages.core.worker import serve
from services.ddl_reminder.__main__ import task as ddl
from services.steam_notifier.__main__ import task as steam

TASKS = {"steam": steam, "ddl": ddl, "maintenance": maintenance}


if __name__ == "__main__":
    asyncio.run(serve(TASKS, Settings(), started_file=WORKER_START))
