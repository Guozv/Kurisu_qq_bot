import uvicorn

from .server import create_app


def main():
    uvicorn.run(create_app(), host="0.0.0.0", port=8091, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
