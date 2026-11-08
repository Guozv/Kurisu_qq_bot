import os
import uvicorn
from .server import create_app

if __name__ == "__main__":
    os.umask(0o077)
    uvicorn.run(create_app(), host="0.0.0.0", port=8094, access_log=False, server_header=False)
