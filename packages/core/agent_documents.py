"""Read bounded text PDFs in a disposable process. Never give it bot credentials."""

import asyncio
import os
import sys
from urllib.parse import urlsplit


async def read_pdf(url, body):
    from packages.core.link_reader import LinkReadUnavailable, Page

    if not body.startswith(b"%PDF-") or len(body) > 20 * 1024 * 1024:
        raise LinkReadUnavailable("文件不是受支持的 PDF 或已超出 20 MB。")
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-B",
        "-s",
        os.path.abspath(__file__),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd="/",
        env={"PYTHONPATH": os.environ.get("PYTHONPATH", ""), "PYTHONUTF8": "1"},
    )
    try:
        data, _ = await asyncio.wait_for(proc.communicate(body), 10)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode or not data:
        raise LinkReadUnavailable(
            {2: "PDF 已加密。", 3: "PDF 超出 200 页。", 4: "未提取到文字，可能为扫描件。"}.get(
                proc.returncode, "PDF 提取失败。"
            )
        )
    return Page(
        url, urlsplit(url).path.split("/")[-1][:100] or "PDF", data.decode(), truncated=len(data) >= 60000
    )


if __name__ == "__main__":
    import io
    import resource

    resource.setrlimit(resource.RLIMIT_CPU, (7, 8))
    resource.setrlimit(resource.RLIMIT_AS, (512 * 1024**2, 512 * 1024**2))
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(sys.stdin.buffer.read(20 * 1024 * 1024)))
    if reader.is_encrypted:
        sys.exit(2)
    if len(reader.pages) > 200:
        sys.exit(3)
    parts = []
    for index, page in enumerate(reader.pages, 1):
        text = (page.extract_text() or "").strip()
        if text:
            parts.append(f"第 {index} 页\n{text[:5000]}")
    if not parts:
        sys.exit(4)
    sys.stdout.buffer.write("\n".join(parts)[:60000].encode("utf8", "replace"))
