"""Forward only the short-lived login UI to loopback. OAuth stays in the bot namespace."""

import argparse
import asyncio
import secrets
from pathlib import Path


async def main(port, seconds):
    name = secrets.token_hex(12)
    path = Path("secrets/kurisu-search") / (name + ".sock")

    async def forward(reader, writer):
        async def copy(source, destination):
            while data := await source.read(65536):
                destination.write(data)
                await destination.drain()
            destination.write_eof()

        peer = None
        try:
            async with asyncio.timeout(150):
                source, peer = await asyncio.open_unix_connection(path)
                await asyncio.gather(copy(reader, peer), copy(source, writer))
        except (TimeoutError, OSError):
            pass
        finally:
            writer.close()
            if peer:
                peer.close()

    server = await asyncio.start_server(forward, "127.0.0.1", port, start_serving=False)
    async with server:
        try:
            child = await asyncio.create_subprocess_exec(
                "docker", "exec", "myllm-qqbot-qqbot-1", "python", "-B", "-m", "scripts.connect_search",
                "--port", str(port), "--seconds", str(seconds), "--socket-name", name,
            )
            for _ in range(100):
                if path.is_socket():
                    await server.start_serving()
                    raise SystemExit(await child.wait())
                if child.returncode is not None:
                    break
                await asyncio.sleep(0.1)
            raise SystemExit("Login helper did not start")
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=16456)
    parser.add_argument("--seconds", type=int, default=3600)
    args = parser.parse_args()
    asyncio.run(main(args.port, args.seconds))
