"""Bounded yt-dlp processes using canonical Bilibili inputs and local MP4 output."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import signal
import sys
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from packages.core.bilibili import BiliError, parse_source
from packages.core.media import _resolve_public_host


def error_code(text):
    text = text.lower()
    if any(word in text for word in ("login", "log in", "登录", "cookies", "premium", "会员")):
        return "login"
    if any(word in text for word in ("geo", "region", "地区")):
        return "region"
    if any(word in text for word in ("404", "not found", "deleted", "不存在", "失效", "被删除")):
        return "unavailable"
    if any(word in text for word in ("timed out", "connection", "network", "503", "502", "429", "temporarily", "0 bytes")):
        return "network"
    if any(word in text for word in ("413", "larger than", "max-filesize", "too large")):
        return "too_large"
    return "unavailable"


def choices(info, settings):
    formats = info.get("formats", [])
    duration = info.get("duration") or 0

    def size(entry):
        known = entry.get("filesize") or entry.get("filesize_approx")
        if isinstance(known, (float, int)) and known > 0:
            return known
        return (entry.get("tbr") or entry.get("abr") or 0) * duration * 125

    valid = [entry for entry in formats if isinstance(entry, dict)
             and re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", str(entry.get("format_id", "")))
             and entry.get("protocol", "https") in {"http", "https", "http_dash_segments"}]
    audio = [entry for entry in valid if entry.get("vcodec") == "none" and entry.get("acodec") not in {None, "none"}]
    audio.sort(key=lambda entry: (str(entry.get("acodec", "")).startswith("mp4a"), entry.get("abr") or entry.get("tbr") or 0), reverse=True)
    video = [entry for entry in valid if entry.get("vcodec") not in {None, "none"}
             and isinstance(entry.get("height"), (int, float)) and 0 < entry["height"] <= settings.bili_max_height]
    video.sort(key=lambda entry: (str(entry.get("vcodec", "")).startswith(("avc", "h264")), entry["height"], entry.get("tbr") or 0), reverse=True)
    selected = []
    for entry in video:
        sound = audio[0] if entry.get("acodec") in {None, "none"} and audio else None
        estimate = size(entry) + (size(sound) if sound else 0)
        if estimate > settings.bili_max_file_bytes:
            continue
        expression = str(entry["format_id"]) + ("+" + str(sound["format_id"]) if sound else "")
        selected.append((expression, [entry, sound] if sound else [entry]))
    return selected


class Downloader:
    def __init__(self, settings, jobs):
        self.settings, self.jobs = settings, jobs

    async def resolve(self, source):
        if urlsplit(source).hostname != "b23.tv":
            return parse_source(source)
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
            current = source
            for _ in range(4):
                host = urlsplit(current).hostname
                if host not in {"b23.tv", "www.bilibili.com", "bilibili.com", "m.bilibili.com"}:
                    raise BiliError("input")
                if not await _resolve_public_host(host, 443, self.settings):
                    raise BiliError("input")
                if host != "b23.tv":
                    return parse_source(current)
                response = await client.get(current)
                if response.status_code not in {301, 302, 303, 307, 308} or not response.headers.get("location"):
                    raise BiliError("unavailable")
                current = urljoin(current, response.headers["location"])
                parsed = urlsplit(current)
                if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in {None, 443}:
                    raise BiliError("input")
        raise BiliError("unavailable")

    async def _process(self, arguments, job, directory, *, timeout, size_limit=True):
        process = await asyncio.create_subprocess_exec(*arguments, cwd=directory, stdout=asyncio.subprocess.PIPE,
                                                       stderr=asyncio.subprocess.PIPE, start_new_session=True)
        output = asyncio.create_task(process.communicate())
        started = time.monotonic()
        try:
            while not output.done():
                self.jobs.heartbeat(job["id"], job["worker_id"])
                if time.monotonic() - started > timeout:
                    raise BiliError("timeout")
                if size_limit:
                    total = 0
                    for path in directory.rglob("*"):
                        try:
                            if path.is_file():
                                total += path.stat().st_size
                        except FileNotFoundError:
                            continue
                    if total > self.settings.bili_max_file_bytes * 2 + 1024 * 1024:
                        raise BiliError("too_large")
                await asyncio.wait({output}, timeout=2)
            stdout, stderr = output.result()
            if len(stdout) > 8 * 1024 * 1024:
                raise BiliError("invalid_media")
            if process.returncode:
                raise BiliError(error_code(stderr.decode(errors="replace")))
            return stdout
        finally:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                    await asyncio.wait_for(asyncio.shield(output), timeout=3)
                except (ProcessLookupError, TimeoutError, asyncio.CancelledError):
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await process.wait()
            if not output.done():
                output.cancel()
            await asyncio.gather(output, return_exceptions=True)

    def _base(self):
        return [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-plugin-dirs", "--no-playlist",
                "--no-progress", "--no-warnings", "--quiet", "--socket-timeout", "10",
                "--retries", "0", "--extractor-retries", "0", "--fragment-retries", "0",
                "--use-extractors", "^BiliBili$", "--concurrent-fragments", "1"]

    async def metadata(self, job, directory):
        arguments = [*self._base(), "--skip-download", "--simulate", "--dump-single-json", "--", job["source"]]
        try:
            data = json.loads(await self._process(arguments, job, directory, timeout=90, size_limit=False))
        except BiliError:
            raise
        except (ValueError, TypeError):
            raise BiliError("unavailable") from None
        if not isinstance(data, dict) or data.get("is_live") or not isinstance(data.get("formats"), list):
            raise BiliError("unavailable")
        match = re.fullmatch(r"(BV[A-Za-z0-9]{10})(?:_p([1-9][0-9]*))?", str(data.get("id", "")))
        if not match or int(match[2] or 1) != job["part"]:
            raise BiliError("unavailable")
        if not job["bvid"]:
            self.jobs.resolved(job, f"https://www.bilibili.com/video/{match[1]}/?p={job['part']}", match[1], job["part"])
        elif match[1] != job["bvid"]:
            raise BiliError("unavailable")
        return data

    async def download(self, job, directory, metadata):
        candidates = choices(metadata, self.settings)
        if not candidates:
            unrestricted = self.settings.model_copy(update={"bili_max_file_bytes": float("inf")})
            raise BiliError("too_large" if choices(metadata, unrestricted) else "no_format")
        for expression, streams in candidates:
            for stream in streams:
                url = urlsplit(stream.get("url", ""))
                if url.scheme not in {"http", "https"} or not url.hostname or not await _resolve_public_host(url.hostname, url.port or 443, self.settings):
                    raise BiliError("unavailable")
            arguments = [*self._base(), "--format", expression, "--max-filesize", str(self.settings.bili_max_file_bytes),
                         "--merge-output-format", "mp4", "--remux-video", "mp4", "--no-part",
                         "--output", str(directory / "video.%(ext)s"),
                         "--postprocessor-args", "ffmpeg_i:-protocol_whitelist file,pipe",
                         "--postprocessor-args", "ffmpeg_o:-threads 2 -movflags +faststart", "--", job["source"]]
            try:
                await self._process(arguments, job, directory, timeout=self.settings.bili_download_timeout)
                path = directory / "video.mp4"
                if not path.is_file():
                    raise BiliError("too_large")
                if path.stat().st_size > self.settings.bili_max_file_bytes:
                    raise BiliError("too_large")
                return path
            except BiliError as exc:
                if exc.code != "too_large":
                    raise
                for path in directory.iterdir():
                    if path.is_file():
                        path.unlink()
        raise BiliError("too_large")

    async def probe(self, job, path):
        arguments = ["ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-show_entries",
                     "stream=codec_type,codec_name,width,height:format=duration", "-of", "json", str(path)]
        try:
            data = json.loads(await self._process(arguments, job, path.parent, timeout=20))
            video = next(stream for stream in data["streams"] if stream["codec_type"] == "video")
            audio = next((stream for stream in data["streams"] if stream["codec_type"] == "audio"), None)
            height = int(video["height"])
            if not 0 < height <= self.settings.bili_max_height or not 0 < path.stat().st_size <= self.settings.bili_max_file_bytes:
                raise ValueError
            return height, video["codec_name"] == "h264" and (audio is None or audio["codec_name"] == "aac"), float(data.get("format", {}).get("duration", 0))
        except BiliError:
            raise
        except (ValueError, TypeError, KeyError, StopIteration):
            raise BiliError("invalid_media") from None


def digest_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
