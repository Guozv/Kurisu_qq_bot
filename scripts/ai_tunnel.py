"""Private fixed upstream bridge. Never inspect traffic or accept a destination from a client."""

import asyncio
import contextlib
import ipaddress
import socket
import sys
from pathlib import Path


async def _pump(reader, writer):
    while data := await reader.read(65536):
        writer.write(data)
        await writer.drain()
    if writer.can_write_eof():
        writer.write_eof()


async def relay(reader, writer, dial):
    peer = None
    tasks = []
    try:
        async with asyncio.timeout(6):
            source, peer = await dial()
        tasks = [asyncio.create_task(_pump(reader, peer)), asyncio.create_task(_pump(source, writer))]
        async with asyncio.timeout(660):
            await asyncio.gather(*tasks)
    except (OSError, TimeoutError):
        pass
    finally:
        for task in tasks:
            task.cancel()
        for stream in (peer, writer):
            if stream:
                stream.close()


async def run(config=None):
    if config is None:
        async def dial():
            return await asyncio.open_unix_connection("/run/bridge/upstream.sock")

        return await asyncio.start_server(lambda r, w: relay(r, w, dial), "127.0.0.1", 19746)
    ip, port, interface = (config / "upstream").read_text().split()
    if not ipaddress.IPv4Address(ip).is_global or not 1 <= int(port) <= 65535:
        raise ValueError("Expected a public upstream endpoint")
    socket.if_nametoindex(interface)

    async def dial():
        sock = socket.socket()
        try:
            sock.setblocking(False)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode() + b"\0")
            await asyncio.get_running_loop().sock_connect(sock, (ip, int(port)))
            return await asyncio.open_connection(sock=sock)
        except BaseException:
            sock.close()
            raise

    private = config / "run"
    private.mkdir(mode=0o700, exist_ok=True)
    if private.is_symlink() or private.stat().st_mode & 0o077:
        raise PermissionError("Unsafe bridge directory")
    path = private / "upstream.sock"
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
    return await asyncio.start_unix_server(lambda r, w: relay(r, w, dial), path=path)


async def main():
    server = await run(Path(sys.argv[1]) if len(sys.argv) > 1 else None)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
