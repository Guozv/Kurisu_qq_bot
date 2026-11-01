import asyncio
import os
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from packages.core.config import Settings
from packages.core.db import Database
from packages.core.worker import run_worker


def backup(db, directory, day):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"bot-{day}.sqlite3"
    tmp = path.with_suffix(".tmp")
    source = db.connect()
    try:
        with sqlite3.connect(tmp) as target:
            source.backup(target)
        os.chmod(tmp, 0o600)
        tmp.replace(path)
    finally:
        source.close()
    for old in sorted(directory.glob("bot-*.sqlite3"), reverse=True)[7:]:
        old.unlink()
    return path


async def main():
    settings = Settings()
    db = Database(settings.database_path)

    async def tick():
        local = datetime.now(ZoneInfo(settings.timezone))
        day = local.date().isoformat()
        if db.get_state("maintenance", "backup_day") != day:
            backup(db, settings.data_dir / "backups", day)
            db.set_state("maintenance", "backup_day", day)
        return "ok"

    await run_worker("maintenance", tick, 300, settings, db)


if __name__ == "__main__":
    asyncio.run(main())
