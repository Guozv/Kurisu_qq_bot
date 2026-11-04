import os

import uvicorn

from packages.core.config import Settings
from packages.core.db import Database
from .server import create_app


def main():
    os.umask(0o077)
    settings = Settings()
    uvicorn.run(create_app(settings, Database(settings.database_path)), host="0.0.0.0", port=8092,
                access_log=False, server_header=False)


if __name__ == "__main__":
    main()
