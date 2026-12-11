"""The NeroNet web QR adapter only uses the container's local display and readiness port."""
import asyncio
import struct
from pathlib import Path

from services.qq_supervisor.mail import QrUnavailable


class NeroNetQR:
    def __init__(self, container="kurisu-neronet"):
        self.container = container
        self.script = Path(__file__).with_name("neronet_qr.cjs").read_bytes()

    async def _run(self, action):
        proc = None
        try:
            async with asyncio.timeout(15):
                proc = await asyncio.create_subprocess_exec(
                    "docker", "exec", "-i", "-e", "DISPLAY=:99", self.container,
                    "timeout", "12", "/opt/neronet/NeroNet/node", "-", action,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                payload, _ = await proc.communicate(self.script)
        except TimeoutError:
            raise QrUnavailable("qr_timeout") from None
        except OSError:
            raise QrUnavailable() from None
        finally:
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
        if proc.returncode == 10:
            raise QrUnavailable("qr_stale")
        if proc.returncode == 11:
            raise QrUnavailable("qr_generating")
        if proc.returncode:
            raise QrUnavailable()
        return payload

    async def waiting(self):
        try:
            return await self._run("state") == b"waiting"
        except QrUnavailable:
            return False

    async def capture(self, *, refresh=False):
        png = await self._run("refresh" if refresh else "read")
        if not (33 <= len(png) <= 128_000 and png[:16] == b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
            raise QrUnavailable("qr_invalid")
        width, height = struct.unpack_from(">II", png, 16)
        if not 120 <= width == height <= 640:
            raise QrUnavailable("qr_invalid")
        return png
