"""Small authenticated client; audio and transcriptions never appear in logs."""
import httpx


class SpeechUnavailable(RuntimeError):
    pass


SpeechError = SpeechUnavailable


def audio_format(audio):
    if len(audio) >= 12 and audio[:4] == b"RIFF" and audio[8:12] == b"WAVE":
        return "wav"
    if audio.startswith(b"OggS"):
        return "ogg"
    if audio.startswith((b"#!SILK_V3", b"\x02#!SILK_V3")):
        return "silk"
    if audio.startswith(b"ID3") or (len(audio) >= 2 and audio[0] == 255 and audio[1] & 0xE0 == 0xE0):
        return "mp3"
    return None


class SpeechClient:
    def __init__(self, settings, transport=None):
        self.settings, self.transport = settings, transport

    @property
    def configured(self):
        return bool(self.settings.speech_url and self.settings.speech_access_token.get_secret_value())

    async def transcribe(self, audio: bytes, filename: str = "", mime_type: str = "") -> str:
        if not self.configured:
            raise SpeechError("语音识别服务尚未配置。")
        if not isinstance(audio, bytes) or not audio:
            raise SpeechError("没有取得有效语音，请重新发送。")
        if len(audio) > self.settings.speech_max_audio_bytes:
            raise SpeechError("这段语音文件太大，请缩短后重新发送。")
        fmt = audio_format(audio)
        if fmt is None:
            raise SpeechError("暂时无法识别这段语音的格式，请重新发送或改用文字。")
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(self.settings.speech_timeout_seconds, connect=5),
                                         transport=self.transport, trust_env=False) as client:
                response = await client.post(self.settings.speech_url.rstrip("/") + "/transcribe", content=audio,
                                             headers={"Authorization": "Bearer " + self.settings.speech_access_token.get_secret_value(),
                                                      "Content-Type": "application/octet-stream", "X-Audio-Format": fmt})
            messages = {
                401: "语音识别服务授权配置有误。", 403: "语音识别服务授权配置有误。",
                413: "这段语音过长或文件太大，请控制在两分钟内。",
                415: "暂时无法识别这段语音的格式，请重新发送或改用文字。",
                422: "这段语音没听清，可以再发一次或改用文字。",
                429: "正在识别另一段语音，请稍等片刻再发。", 503: "语音模型尚未就绪，请稍后再试。",
            }
            if response.status_code in messages:
                raise SpeechError(messages[response.status_code])
            response.raise_for_status()
            data = response.json()
            text = data.get("text") if isinstance(data, dict) else None
            if not isinstance(text, str) or not text.strip() or len(text) > 6000:
                raise ValueError("Invalid speech response")
            return text.strip()
        except SpeechError:
            raise
        except (httpx.HTTPError, ValueError, TypeError):
            raise SpeechError("语音识别暂时不可用，请稍后再试。") from None
