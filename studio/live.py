"""A real-time voice conversation: the page's audio to Gemini Live and its voice back.

The key stays here, on the server. The page only ever sees audio and text.
"""

import asyncio
import base64
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, WebSocketException

from voice.gemini_live import declarations

log = logging.getLogger("aida.studio.live")

# Reconnections in a row that may fail before the conversation is given up.
RECONNECTS = 2
# Below Gemini's default of 1, so the voice drifts less, into other languages too.
TEMPERATURE = 0.6
# How long a pause ends the caller's turn. People who mix Uzbek and Russian often stop
# mid-sentence to find a word; 0.6 s cut them off.
SILENCE_MS = 800

NAMES = {"uz": "Uzbek", "ru": "Russian", "en": "English"}
GREETINGS = {
    "uz": "Greet the caller in Uzbek with the store's name, add a short Russian hello "
    "(Здравствуйте!), then ask in Uzbek how you can help.",
    "ru": "Greet the caller in Russian with the store's name, add a short Uzbek hello "
    "(Assalomu alaykum!), then ask in Russian how you can help.",
    "en": "Greet the caller in English with the store's name and ask how you can help.",
}
REMINDER = (
    "# Remember\n\nSpeak ONLY Uzbek, Russian or English: the caller's base language, as the "
    "Language section says. Never any other language."
)


def call_language(language: str) -> str:
    """How Aida picks her language on a call, where callers mix Uzbek and Russian."""
    first = NAMES.get(language, "Uzbek")
    return f"""# Language: ONLY Uzbek, Russian or English

You speak ONLY Uzbek, Russian or English. Never say a single sentence in any other language. Your Uzbek is standard Uzbek as spoken in Tashkent.

Callers in Uzbekistan often mix Uzbek and Russian in one sentence. That is normal: understand all of it, and don't change language because of it.

- Answer in the caller's base language: the language of the grammar (verbs, endings, question words), not of single words. "Skidka bormi?", "Dostavka qancha turadi?" and "Menga qora krossovka kerak, razmer sorok vtoroy" are Uzbek: answer in Uzbek. "Девушка, кроссовки сорок второй есть, qora?" is Russian: answer in Russian.
- The caller's first sentence in Uzbek, Russian or English sets the language of the call, whatever you greeted in. After that, keep it: change only when the caller says two full sentences in a row in another of the three, or asks for it ("по-русски можно?", "o'zbekcha gapiring", "English, please").
- In Uzbek you may use the Russian words people here use (razmer, dostavka, skidka, karta, nalichka), but never whole Russian sentences inside an Uzbek answer.
- Numbers said in Russian inside Uzbek speech ("sorok vtoroy" is 42, "dvesti tysyach" is 200 000) are normal. Say prices and numbers in the language you are answering in.
- If what you heard sounds like Kazakh, Kyrgyz, Karakalpak, Turkmen, Turkish, Azerbaijani or Tajik, the caller is almost certainly speaking Uzbek on a poor phone line: answer in Uzbek. Never answer in those languages.
- If the caller clearly speaks some other language, don't answer in it: say in Uzbek, briefly, that you can talk in Uzbek, Russian or English.
- If you can't make out what was said, ask again briefly in the language you are speaking.

Start the call in {first}."""


def greeting(language: str) -> str:
    """What Aida is told when the call connects: she speaks first."""
    return f"[The call has just connected. {GREETINGS.get(language, GREETINGS['uz'])} Keep it to one or two short sentences.]"


class LiveSession:
    def __init__(self, config, tools, brain, emit: Callable[[dict], Awaitable[None]]):
        self._config = config
        self._tools = tools
        self._brain = brain
        self._emit = emit
        self._ws = None
        self._heard: list[str] = []
        self._said: list[str] = []
        self._working: set[asyncio.Task] = set()
        self._resume: str | None = None  # Gemini's handle for carrying on
        self.ready = asyncio.Event()

    def _setup(self) -> dict:
        settings = self._config.settings()
        # The language rule first and its reminder last: a voice model keeps to what it
        # read at either end of a long instruction best.
        system = call_language(self._config.get("language")) + "\n\n" + self._tools.prompt(call=True)
        if earlier := self._brain.recent():
            system += f"\n\n# The conversation so far\n\n{earlier}"
        system += "\n\n" + REMINDER
        voice = {"prebuiltVoiceConfig": {"voiceName": settings.gemini_voice}}
        return {
            "setup": {
                "model": f"models/{settings.gemini_live_model}",
                "generationConfig": {
                    "responseModalities": ["AUDIO"],
                    "speechConfig": {"voiceConfig": voice},
                    "temperature": TEMPERATURE,
                },
                "systemInstruction": {"parts": [{"text": system}]},
                "tools": [{"functionDeclarations": declarations(self._tools.definitions)}],
                "inputAudioTranscription": {},
                "outputAudioTranscription": {},
                "contextWindowCompression": {"slidingWindow": {}},
                # Google closes a connection after about ten minutes; this lets the
                # next one carry on where it stopped.
                "sessionResumption": {"handle": self._resume} if self._resume else {},
                # A short pause ends the caller's turn, as it would on the phone.
                "realtimeInputConfig": {
                    "automaticActivityDetection": {"silenceDurationMs": SILENCE_MS}
                },
            }
        }

    async def run(self) -> None:
        """Until cancelled or Google ends it. Problems are reported to the page."""
        settings = self._config.settings()
        if not settings.gemini_api_key:
            await self._emit({"type": "error", "text": "Gemini kaliti kiritilmagan. \"AI va ovoz\" bo'limida API kalitni kiriting."})
            await self._emit({"type": "live", "on": False})
            return
        key = settings.gemini_api_key.get_secret_value()
        url = (
            f"{settings.gemini_live_url.rstrip('/')}/ws/google.ai.generativelanguage.v1beta."
            f"GenerativeService.BidiGenerateContent?key={key}"
        )
        try:
            await self._keep_connected(url, key)
        finally:
            self.ready.clear()
            for job in self._working:
                job.cancel()
            self._flush()
            with suppress(Exception):  # the page may be gone
                await self._emit({"type": "live", "on": False})

    async def _keep_connected(self, url: str, key: str) -> None:
        loop = asyncio.get_running_loop()
        failures = 0
        first = True
        while True:
            opened = loop.time()
            try:
                async with connect(url, compression=None, open_timeout=15, max_size=None) as ws:
                    self._ws = ws
                    await ws.send(json.dumps(self._setup()))
                    answer = json.loads(await asyncio.wait_for(ws.recv(), 15))
                    if "setupComplete" not in answer:
                        raise ValueError(str(answer)[:200])
                    self.ready.set()
                    if first:
                        first = False
                        await self._emit({"type": "live", "on": True})
                        # As on the phone, Aida speaks first.
                        await self.read(greeting(self._config.get("language")))
                    async for raw in ws:
                        await self._on_message(json.loads(raw))
                problem = "Gemini suhbatni yakunladi."
            except (OSError, WebSocketException, ValueError, TimeoutError) as exc:
                reason = getattr(getattr(exc, "rcvd", None), "reason", "") or str(exc)
                problem = f"Gemini Live: {type(exc).__name__} {reason}".replace(key, "...")[:250]
            finally:
                self.ready.clear()
            if loop.time() - opened > 30:
                failures = 0
            failures += 1
            if self._resume is None or failures > RECONNECTS:
                log.warning("%s", problem)
                await self._emit({"type": "error", "text": problem})
                return
            log.info("connection lost (%s); carrying on", problem)

    async def _send(self, message: dict) -> None:
        if self.ready.is_set():
            with suppress(ConnectionClosed):
                await self._ws.send(json.dumps(message))

    async def hear(self, pcm_base64: str) -> None:
        audio = {"data": pcm_base64, "mimeType": "audio/pcm;rate=16000"}
        await self._send({"realtimeInput": {"audio": audio}})

    async def read(self, text: str) -> None:
        """Something typed, or a note from the page, during the voice conversation."""
        await self._send({"realtimeInput": {"text": text}})

    async def _use_tools(self, calls: list[dict]) -> None:
        await self._emit({"type": "working"})
        responses = []
        for one in calls:
            result = await self._tools.run(one.get("name", ""), one.get("args") or {})
            result = json.loads(json.dumps(result, default=str))
            responses.append({"id": one.get("id"), "name": one.get("name"), "response": result})
        await self._send({"toolResponse": {"functionResponses": responses}})

    async def _on_message(self, message: dict) -> None:
        if update := message.get("sessionResumptionUpdate"):
            if update.get("resumable") and update.get("newHandle"):
                self._resume = update["newHandle"]
        if call := message.get("toolCall"):
            # Beside the listening, so a slow database never freezes the conversation.
            job = asyncio.create_task(self._use_tools(call.get("functionCalls") or []))
            self._working.add(job)
            job.add_done_callback(self._working.discard)
        content = message.get("serverContent")
        if not content:
            return
        for field, speaker, store in (
            ("inputTranscription", "user", self._heard),
            ("outputTranscription", "aida", self._said),
        ):
            if text := (content.get(field) or {}).get("text"):
                store.append(text)
                await self._emit({"type": "partial", "role": speaker, "text": text})
        for part in (content.get("modelTurn") or {}).get("parts") or []:
            if data := (part.get("inlineData") or {}).get("data"):
                base64.b64decode(data, validate=True)
                await self._emit({"type": "audio", "data": data, "rate": 24000})
        if content.get("interrupted"):
            await self._emit({"type": "stop_audio"})
        if content.get("turnComplete") or content.get("interrupted"):
            self._flush()
            await self._emit({"type": "turn_end"})

    def _flush(self) -> None:
        for speaker, parts in (("user", self._heard), ("aida", self._said)):
            if text := " ".join("".join(parts).split()):
                self._brain.remember(speaker, text)
            parts.clear()
