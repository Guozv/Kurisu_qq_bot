"""Authenticated internal ASR; inference is local, bounded and serial."""
from __future__ import annotations

import asyncio
import hmac
import io
import re
import shutil
import subprocess
import tempfile
import wave
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from packages.core.config import Settings
from packages.core.speech import audio_format

from .model import MODEL_ID, validate_model

SAMPLE_RATE = 16000
MAX_SECONDS = 120
MAX_PCM_BYTES = SAMPLE_RATE * MAX_SECONDS * 2


class AudioError(RuntimeError):
    def __init__(self, status, code):
        self.status, self.code = status, code
        super().__init__(code)


def decode_audio(audio: bytes, fmt: str, *, executable=None):
    """Return mono 16 kHz PCM; uploaded names and decoder stderr are never used."""
    if fmt == "silk":
        # QQ's supported get_record(out_format=wav) performs its native SILK conversion.
        raise AudioError(415, "audio_requires_wav_conversion")
    if fmt not in {"wav", "mp3", "ogg"} or audio_format(audio) != fmt:
        raise AudioError(415, "unsupported_audio_format")
    if fmt == "wav":
        try:
            with wave.open(io.BytesIO(audio), "rb") as source:
                duration = source.getnframes() / source.getframerate()
                if duration > MAX_SECONDS:
                    raise AudioError(413, "audio_too_long")
                if (source.getnchannels(), source.getsampwidth(), source.getframerate(), source.getcomptype()) == (1, 2, SAMPLE_RATE, "NONE"):
                    frames = source.readframes(SAMPLE_RATE * MAX_SECONDS + 1)
                    if not frames or len(frames) % 2 or len(frames) > MAX_PCM_BYTES:
                        raise AudioError(422, "audio_invalid")
                    return frames
        except AudioError:
            raise
        except (EOFError, wave.Error, ValueError, ZeroDivisionError):
            raise AudioError(422, "audio_invalid") from None
    command = executable or shutil.which("ffmpeg")
    if not command:
        raise AudioError(503, "audio_decoder_unavailable")
    with tempfile.TemporaryDirectory(prefix="kurisu-speech-") as temporary:
        directory = Path(temporary)
        directory.chmod(0o700)
        source = directory / ("input." + fmt)
        source.write_bytes(audio)
        source.chmod(0o600)
        # Fixed demuxer plus protocol allowlist prevents playlists and network reads.
        args = [command, "-nostdin", "-hide_banner", "-loglevel", "error", "-protocol_whitelist", "file,pipe",
                "-threads", "1", "-f", fmt, "-i", str(source), "-map", "0:a:0", "-vn", "-sn", "-dn", "-threads", "1",
                "-ac", "1", "-ar", str(SAMPLE_RATE), "-t", "120.01", "-f", "s16le", "-acodec", "pcm_s16le", "pipe:1"]
        try:
            result = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=False)
        except subprocess.TimeoutExpired:
            raise AudioError(422, "audio_decode_timeout") from None
        except OSError:
            raise AudioError(503, "audio_decoder_unavailable") from None
        if result.returncode or not result.stdout or len(result.stdout) % 2:
            raise AudioError(422, "audio_invalid")
        if len(result.stdout) > MAX_PCM_BYTES:
            raise AudioError(413, "audio_too_long")
        return result.stdout


class SenseVoiceEngine:
    def __init__(self, directory, threads=2):
        self.directory, self.threads = Path(directory), max(1, min(int(threads), 4))
        self.ready = False
        self.recognizer = None

    def load(self):
        self.ready = False
        if not validate_model(self.directory):
            return
        try:
            import sherpa_onnx

            self.recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(self.directory / "model.int8.onnx"), tokens=str(self.directory / "tokens.txt"),
                num_threads=self.threads, sample_rate=SAMPLE_RATE, feature_dim=80,
                decoding_method="greedy_search", debug=False, provider="cpu", language="auto", use_itn=True,
            )
            self.ready = True
        except Exception:
            self.recognizer = None

    def transcribe(self, audio, fmt):
        if not self.ready or self.recognizer is None:
            raise AudioError(503, "speech_model_unavailable")
        import numpy as np

        raw = decode_audio(audio, fmt)
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        if not samples.size or np.max(np.abs(samples)) < 1e-5:
            raise AudioError(422, "no_speech_detected")
        stream = self.recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE, samples)
        self.recognizer.decode_stream(stream)
        result = stream.result
        text = re.sub(r"<\|[^<>]{0,80}\|>", "", result.text or "").strip()
        if not text or len(text) > 6000:
            raise AudioError(422, "no_speech_detected")
        response = {"text": text}
        language = getattr(result, "lang", None)
        if language in {"zh", "en", "ja", "ko", "yue"}:
            response["language"] = language
        return response


def create_app(settings=None, engine=None):
    settings = settings or Settings()
    engine = engine or SenseVoiceEngine(settings.speech_model_dir, settings.speech_threads)
    slot = asyncio.Semaphore(1)
    workers = set()

    @asynccontextmanager
    async def lifespan(app):
        if not engine.ready:
            await asyncio.to_thread(engine.load)
        yield
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine = engine

    @app.get("/healthz")
    async def health():
        ready = engine.ready and bool(settings.speech_access_token.get_secret_value())
        return JSONResponse({"status": "ready" if ready else "model_unavailable", "model": MODEL_ID},
                            status_code=200 if ready else 503)

    @app.post("/transcribe")
    async def transcribe(request: Request):
        expected = settings.speech_access_token.get_secret_value()
        supplied = request.headers.get("authorization", "")
        if not expected or not hmac.compare_digest(supplied.encode(), ("Bearer " + expected).encode()):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if not engine.ready:
            return JSONResponse({"error": "speech_model_unavailable"}, status_code=503)
        if slot.locked():
            return JSONResponse({"error": "speech_busy"}, status_code=429)
        await slot.acquire()
        work = None
        release = True

        async def finish_and_release(task):
            try:
                await task
            except BaseException:
                pass
            finally:
                slot.release()

        try:
            length = request.headers.get("content-length")
            if length:
                try:
                    if int(length) > settings.speech_max_audio_bytes:
                        raise AudioError(413, "audio_too_large")
                except ValueError:
                    raise AudioError(400, "invalid_content_length") from None
            data = bytearray()
            async with asyncio.timeout(min(settings.speech_timeout_seconds, 30)):
                async for chunk in request.stream():
                    if len(data) + len(chunk) > settings.speech_max_audio_bytes:
                        raise AudioError(413, "audio_too_large")
                    data.extend(chunk)
            fmt = request.headers.get("x-audio-format", "").lower()
            detected = audio_format(data)
            if not detected or fmt not in {"", "wav", "mp3", "ogg", "silk"} or (fmt and fmt != detected):
                raise AudioError(415, "unsupported_audio_format")
            if detected == "silk":
                raise AudioError(415, "audio_requires_wav_conversion")
            work = asyncio.create_task(asyncio.to_thread(engine.transcribe, bytes(data), detected))
            try:
                result = await asyncio.wait_for(asyncio.shield(work), timeout=settings.speech_timeout_seconds)
            finally:
                if not work.done():
                    # A timed-out C++ worker still owns the only inference slot.
                    release = False
                    waiter = asyncio.create_task(finish_and_release(work))
                    workers.add(waiter)
                    waiter.add_done_callback(workers.discard)
            text = result.get("text") if isinstance(result, dict) else None
            if not isinstance(text, str) or not text.strip() or len(text) > 6000:
                raise AudioError(422, "no_speech_detected")
            response = {"text": text.strip()}
            if result.get("language") in {"zh", "en", "ja", "ko", "yue"}:
                response["language"] = result["language"]
            return response
        except AudioError as exc:
            return JSONResponse({"error": exc.code}, status_code=exc.status)
        except TimeoutError:
            return JSONResponse({"error": "speech_timeout"}, status_code=504)
        except Exception:
            return JSONResponse({"error": "speech_processing_failed"}, status_code=500)
        finally:
            if release:
                slot.release()

    return app
