"""Local ASR keeps media bounded, authenticated and outside persistent storage."""
import asyncio
import hashlib
import io
import subprocess
import tarfile
import threading
import wave
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from packages.core.speech import SpeechClient, SpeechUnavailable
from scripts import prepare_speech_model as preparation
from services.speech_recognizer.server import AudioError, create_app, decode_audio


def settings(tmp_path, **changes):
    values = dict(speech_url="http://speech.test:8091", speech_access_token=SecretStr("synthetic-token"),
                  speech_timeout_seconds=2, speech_max_audio_bytes=10 * 1024 * 1024,
                  speech_model_dir=tmp_path / "model", speech_threads=2)
    values.update(changes)
    return SimpleNamespace(**values)


def wav(seconds=0.01, *, rate=16000, channels=1):
    output = io.BytesIO()
    with wave.open(output, "wb") as target:
        target.setnchannels(channels)
        target.setsampwidth(2)
        target.setframerate(rate)
        target.writeframes(b"\x01\x00" * int(seconds * rate) * channels)
    return output.getvalue()


class FakeEngine:
    ready = True

    def __init__(self):
        self.calls = []

    def transcribe(self, audio, fmt):
        self.calls.append((audio, fmt))
        return {"text": "你好，今天的报告已经完成。", "language": "zh"}


async def test_client_sends_raw_wav_with_token_and_does_not_send_filename(tmp_path):
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"text": " hello ", "language": "en"})

    client = SpeechClient(settings(tmp_path), transport=httpx.MockTransport(respond))
    audio = wav()
    assert await client.transcribe(audio, filename="../../private.wav", mime_type="audio/wav") == "hello"
    assert calls[0].content == audio
    assert calls[0].headers["authorization"] == "Bearer synthetic-token"
    assert calls[0].headers["x-audio-format"] == "wav"
    assert "private" not in str(calls[0].headers)


@pytest.mark.parametrize("status", [401, 403, 413, 415, 422, 429, 503, 504, 500])
async def test_client_errors_hide_response_bodies_and_audio(tmp_path, status):
    def respond(request):
        return httpx.Response(status, text="private-transcript synthetic-token")

    client = SpeechClient(settings(tmp_path), transport=httpx.MockTransport(respond))
    with pytest.raises(SpeechUnavailable) as caught:
        await client.transcribe(wav())
    assert "private-transcript" not in str(caught.value) and "synthetic-token" not in str(caught.value)


@pytest.mark.parametrize("body", [{"text": ""}, {"text": None}, [], {"text": "x" * 6001}])
async def test_client_requires_bounded_nonempty_transcription(tmp_path, body):
    client = SpeechClient(settings(tmp_path), transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body)))
    with pytest.raises(SpeechUnavailable):
        await client.transcribe(wav())


async def test_client_rejects_invalid_oversize_and_unconfigured_without_request(tmp_path):
    def unexpected(request):
        raise AssertionError("No request expected")

    transport = httpx.MockTransport(unexpected)
    for config, audio in ((settings(tmp_path), b""), (settings(tmp_path), b"https://private/playlist"),
                          (settings(tmp_path, speech_max_audio_bytes=8), wav()),
                          (settings(tmp_path, speech_access_token=SecretStr("")), wav())):
        with pytest.raises(SpeechUnavailable):
            await SpeechClient(config, transport).transcribe(audio)


async def test_service_auth_model_readiness_and_success(tmp_path):
    engine = FakeEngine()
    app = create_app(settings(tmp_path), engine)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/healthz")).status_code == 200
        assert (await client.post("/transcribe", content=wav())).status_code == 401
        response = await client.post("/transcribe", content=wav(), headers={"Authorization": "Bearer synthetic-token",
                                                                            "X-Audio-Format": "wav"})
        assert response.status_code == 200 and response.json()["language"] == "zh"
        assert len(engine.calls) == 1
        engine.ready = False
        assert (await client.get("/healthz")).status_code == 503
        assert (await client.post("/transcribe", content=wav(), headers={"Authorization": "Bearer synthetic-token"})).status_code == 503


async def test_service_limits_streamed_body_and_rejects_spoofed_media(tmp_path):
    engine = FakeEngine()
    app = create_app(settings(tmp_path, speech_max_audio_bytes=64), engine)

    async def chunks():
        yield b"a" * 40
        yield b"b" * 40

    headers = {"Authorization": "Bearer synthetic-token"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/transcribe", content=chunks(), headers=headers)).status_code == 413
        assert (await client.post("/transcribe", content=b"#EXTM3U\nhttp://private/x", headers=headers)).status_code == 415
        assert (await client.post("/transcribe", content=b"OggS-data", headers={**headers, "X-Audio-Format": "wav"})).status_code == 415
        assert (await client.post("/transcribe", content=b"\x02#!SILK_V3data", headers=headers)).status_code == 415
    assert engine.calls == []


async def test_timeout_keeps_only_inference_slot_until_real_worker_finishes(tmp_path):
    entered, release = threading.Event(), threading.Event()

    class BlockingEngine(FakeEngine):
        def transcribe(self, audio, fmt):
            entered.set()
            release.wait(2)
            return {"text": "done"}

    app = create_app(settings(tmp_path, speech_timeout_seconds=0.03), BlockingEngine())
    headers = {"Authorization": "Bearer synthetic-token"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        first = asyncio.create_task(client.post("/transcribe", content=wav(), headers=headers))
        assert await asyncio.to_thread(entered.wait, 1)
        assert (await first).status_code == 504
        assert (await client.post("/transcribe", content=wav(), headers=headers)).status_code == 429
        release.set()
        await asyncio.sleep(0.05)
        assert (await client.post("/transcribe", content=wav(), headers=headers)).status_code == 200


def test_pcm_wav_fast_path_and_duration_cap():
    raw = decode_audio(wav(), "wav")
    assert raw == b"\x01\x00" * 160
    with pytest.raises(AudioError) as caught:
        decode_audio(wav(120.1), "wav")
    assert caught.value.status == 413


def test_ffmpeg_is_bounded_forced_demuxer_and_no_network(monkeypatch):
    called = []

    def run(args, **kwargs):
        called.append((args, kwargs))
        assert Path(args[args.index("-i") + 1]).is_file()
        return SimpleNamespace(returncode=0, stdout=b"\x01\x00" * 160, stderr=b"private-decoder-data")

    monkeypatch.setattr("services.speech_recognizer.server.subprocess.run", run)
    assert decode_audio(b"ID3synthetic", "mp3", executable="ffmpeg")
    args, kwargs = called[0]
    assert args[args.index("-protocol_whitelist") + 1] == "file,pipe"
    assert args[args.index("-f") + 1] == "mp3"
    assert args[args.index("-t") + 1] == "120.01"
    assert kwargs["timeout"] == 15
    assert not Path(args[args.index("-i") + 1]).exists()


@pytest.mark.parametrize("fault,status", [("timeout", 422), ("decoder", 422), ("too_long", 413)])
def test_decoder_failures_are_private(monkeypatch, fault, status):
    def run(args, **kwargs):
        if fault == "timeout":
            raise subprocess.TimeoutExpired(args, 15, stderr=b"private")
        return SimpleNamespace(returncode=1 if fault == "decoder" else 0,
                               stdout=b"x" * (16000 * 120 * 2 + 2), stderr=b"private")

    monkeypatch.setattr("services.speech_recognizer.server.subprocess.run", run)
    with pytest.raises(AudioError) as caught:
        decode_audio(b"ID3synthetic", "mp3", executable="ffmpeg")
    assert caught.value.status == status and "private" not in str(caught.value)


@pytest.mark.parametrize("name,link", [("../escape", False), ("/escape", False),
                                      (preparation.MODEL_ID + "/../escape", False),
                                      (preparation.MODEL_ID + "/tokens.txt", True)])
def test_model_archive_cannot_escape_or_install_links(tmp_path, name, link):
    package = tmp_path / "bad.tar.bz2"
    with tarfile.open(package, "w:bz2") as archive:
        info = tarfile.TarInfo(name)
        if link:
            info.type = tarfile.SYMTYPE
            info.linkname = "/outside"
            archive.addfile(info)
        else:
            info.size = 3
            archive.addfile(info, io.BytesIO(b"bad"))
    destination = tmp_path / "model"
    destination.mkdir()
    with pytest.raises(preparation.ModelPreparationError):
        preparation.extract_verified(package, destination)
    assert not (tmp_path / "escape").exists()


def test_model_artifacts_must_match_manifest_and_no_partial_publication(tmp_path, monkeypatch):
    package = tmp_path / "mini.tar.bz2"
    content = b"trusted-artifact"
    monkeypatch.setattr(preparation, "ARTIFACTS", {"tokens.txt": (len(content), hashlib.sha256(content).hexdigest())})
    with tarfile.open(package, "w:bz2") as archive:
        info = tarfile.TarInfo(preparation.MODEL_ID + "/tokens.txt")
        info.size = len(content)
        archive.addfile(info, io.BytesIO(content))
    destination = tmp_path / "verified"
    destination.mkdir()
    preparation.extract_verified(package, destination)
    assert (destination / "tokens.txt").read_bytes() == content
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "keep.txt").write_text("preserve")
    with pytest.raises(preparation.ModelPreparationError):
        preparation.prepare_model(existing, archive=package)
    assert (existing / "keep.txt").read_text() == "preserve"


def test_existing_verified_model_is_idempotent_without_network(tmp_path, monkeypatch):
    destination = tmp_path / "model"
    destination.mkdir()
    monkeypatch.setattr(preparation, "validate_model", lambda path: True)
    assert preparation.prepare_model(destination, downloader=lambda _: pytest.fail("No download expected")) == destination
