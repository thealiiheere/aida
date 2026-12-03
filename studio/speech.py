"""Speech to text and back for the studio's step-by-step mode.

Audio from the page is 16 kHz 16-bit mono PCM. Speech comes back as (PCM, sample rate).
"""

import asyncio
import base64
import io
import json
import re
import wave

import httpx2
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from voice.config import VoiceSettings

MIC_RATE = 16000
GEMINI = "https://generativelanguage.googleapis.com/v1beta/models"
NAMES = {"uz": "Uzbek", "ru": "Russian", "en": "English"}


class SpeechError(Exception):
    pass


def _wav(pcm: bytes) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(MIC_RATE)
        wav.writeframes(pcm)
    return out.getvalue()


class Speech:
    def __init__(self, config):
        self._config = config

    async def transcribe(self, pcm: bytes) -> str:
        return await self._guard(self._config.get("stt"), "_hear_", pcm)

    async def speak(self, text: str) -> tuple[bytes, int]:
        return await self._guard(self._config.get("tts"), "_say_", text)

    async def _guard(self, provider: str, prefix: str, value):
        settings: VoiceSettings = self._config.settings()
        if not getattr(settings, f"{provider}_api_key"):
            raise SpeechError(f"{provider} kaliti kiritilmagan. \"AI va ovoz\" bo'limida API kalitni kiriting.")
        try:
            return await getattr(self, prefix + provider)(settings, value)
        except SpeechError:
            raise
        except (httpx2.HTTPError, WebSocketException, OSError, TimeoutError, ValueError,
                KeyError, IndexError) as exc:  # fmt: skip
            raise SpeechError(f"{provider}: {type(exc).__name__} {str(exc)[:150]}") from None

    async def _post(self, url: str, **request) -> httpx2.Response:
        async with httpx2.AsyncClient(timeout=60) as client:
            response = await client.post(url, **request)
        if response.is_error:
            found = re.search(r'"message"\s*:\s*"([^"]{0,200})', response.text)
            raise SpeechError(f"HTTP {response.status_code}: {found[1] if found else ''}")
        return response

    # --- Gemini -----------------------------------------------------------------

    async def _gemini(self, settings, model: str, body: dict) -> dict:
        response = await self._post(
            f"{GEMINI}/{model}:generateContent",
            headers={"x-goog-api-key": settings.gemini_api_key.get_secret_value()},
            json=body,
        )
        return response.json()["candidates"][0].get("content") or {}

    async def _hear_gemini(self, settings, pcm: bytes) -> str:
        ask = (
            "Write down exactly what the main, closest speaker says in this recording. The "
            f"language is most likely {NAMES[settings.voice_language]}. Ignore background "
            "voices. Reply with the words only; reply with nothing if nobody speaks."
        )
        audio = {"mimeType": "audio/wav", "data": base64.b64encode(_wav(pcm)).decode()}
        body = {"contents": [{"parts": [{"text": ask}, {"inlineData": audio}]}]}
        content = await self._gemini(settings, settings.gemini_model, body)
        return " ".join(p.get("text", "") for p in content.get("parts") or []).strip()

    async def _say_gemini(self, settings, text: str) -> tuple[bytes, int]:
        voice = {"prebuiltVoiceConfig": {"voiceName": settings.gemini_voice}}
        body = {
            "contents": [{"parts": [{"text": text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": voice},
            },
        }
        content = await self._gemini(settings, self._config.get("gemini_tts_model"), body)
        parts = [p["inlineData"] for p in content.get("parts") or [] if "inlineData" in p]
        if not parts:
            raise SpeechError("Gemini ovoz qaytarmadi.")
        kind = parts[0].get("mimeType", "")
        audio = b"".join(base64.b64decode(p["data"]) for p in parts)
        if audio[:4] == b"RIFF":
            with wave.open(io.BytesIO(audio)) as wav:
                return wav.readframes(wav.getnframes()), wav.getframerate()
        rate = re.search(r"rate=(\d+)", kind)
        return audio, int(rate[1]) if rate else 24000

    # --- OpenAI -----------------------------------------------------------------

    async def _hear_openai(self, settings, pcm: bytes) -> str:
        response = await self._post(
            settings.openai_base_url.rstrip("/") + "/audio/transcriptions",
            headers={"Authorization": f"Bearer {settings.openai_api_key.get_secret_value()}"},
            files={"file": ("voice.wav", _wav(pcm), "audio/wav")},
            data={"model": self._config.get("openai_stt_model")},
        )
        return response.json()["text"].strip()

    async def _say_openai(self, settings, text: str) -> tuple[bytes, int]:
        response = await self._post(
            settings.openai_base_url.rstrip("/") + "/audio/speech",
            headers={"Authorization": f"Bearer {settings.openai_api_key.get_secret_value()}"},
            json={
                "model": self._config.get("openai_tts_model"),
                "voice": self._config.get("openai_voice"),
                "input": text[:4000],
                "response_format": "pcm",
            },
        )
        return response.content, 24000

    # --- VoiceLab ---------------------------------------------------------------

    def _voicelab(self, settings, path: str):
        base = settings.voicelab_url.replace("http", "ws", 1).rstrip("/")
        key = settings.voicelab_api_key.get_secret_value()
        return connect(
            base + path, additional_headers={"xvl-api-key": key}, open_timeout=10, max_size=None
        )

    @staticmethod
    def _checked(raw) -> dict:
        message = json.loads(raw)
        if message.get("event") == "error":
            if message.get("code") == "no_speech_detected":
                return {"event": "final", "text": ""}
            raise SpeechError(f"VoiceLab: {message.get('code')} {message.get('message', '')}"[:200])
        return message

    async def _hear_voicelab(self, settings, pcm: bytes) -> str:
        start = {"type": "start", "language": settings.voice_language,
                 "audio_format": "pcm_s16le", "sample_rate": MIC_RATE, "channels": 1}  # fmt: skip
        async with self._voicelab(settings, "/v1/stt/stream") as ws, asyncio.timeout(40):
            self._checked(await ws.recv())  # ready
            await ws.send(json.dumps(start))
            for offset in range(0, len(pcm), 3200):
                await ws.send(pcm[offset : offset + 3200])
            await ws.send(json.dumps({"type": "commit"}))
            while True:
                message = self._checked(await ws.recv())
                if message.get("event") == "final":
                    return (message.get("text") or "").strip()

    async def _say_voicelab(self, settings, text: str) -> tuple[bytes, int]:
        request = {"text": text[:2000], "language": settings.voice_language,
                   "voice_id": settings.voicelab_voice, "speed": settings.voicelab_speed}  # fmt: skip
        audio = []
        async with self._voicelab(settings, "/v1/tts/stream") as ws, asyncio.timeout(60):
            ready = self._checked(await ws.recv())
            await ws.send(json.dumps(request))
            while True:
                frame = await ws.recv()
                if isinstance(frame, bytes):
                    audio.append(frame)
                elif self._checked(frame).get("event") == "done":
                    break
        if not audio:
            raise SpeechError("VoiceLab ovoz qaytarmadi.")
        return b"".join(audio), int(ready.get("sample_rate") or 24000)
