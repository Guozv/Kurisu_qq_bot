import logging

import uvicorn

from services.chatgpt_web.server import create_app


def main():
    # HTTP request bodies and browser data must never enter access/debug logs.
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for name in ("httpx", "httpcore", "playwright"):
        logging.getLogger(name).setLevel(logging.WARNING)
    uvicorn.run(create_app(), host="0.0.0.0", port=8090, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
