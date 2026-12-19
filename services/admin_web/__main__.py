"""Start the admin site independently of QQ containers and the supervisor."""
import os
from pathlib import Path

import uvicorn

from .server import create_app, load_config


def main():
    root = Path(os.environ.get("KURISU_ADMIN_ROOT") or Path(__file__).resolve().parents[2]).resolve()
    os.chdir(root)
    os.umask(0o077)
    config = load_config(root / "secrets/qq-admin.env")
    uvicorn.run(create_app(root, config), host="127.0.0.1", port=config.port,
                proxy_headers=False, access_log=False, server_header=False)


if __name__ == "__main__":
    main()
