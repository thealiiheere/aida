"""What can be changed on the site. Saved in studio/data/, on top of .env."""

import json
from pathlib import Path

from pydantic import SecretStr

from voice.config import VoiceSettings

DATA = Path(__file__).parent / "data"

# name: (default, allowed values or None for free text)
FIELDS: dict[str, tuple[object, tuple | None]] = {
    "mode": ("live", ("live", "pipeline")),
    "brain": ("gemini", ("gemini", "openai", "anthropic")),
    "stt": ("gemini", ("gemini", "openai", "voicelab")),
    "tts": ("gemini", ("gemini", "openai", "voicelab")),
    "language": ("uz", ("uz", "ru", "en")),
    "gemini_model": ("gemini-3.5-flash-lite", None),
    "openai_model": ("gpt-5-mini", None),
    "aida_model": ("claude-opus-5-5", None),
    "gemini_live_model": ("gemini-3.8-live", None),
    "gemini_voice": ("Kore", None),
    "gemini_tts_model": ("gemini-3.8-flash-lite-tts", None),
    "openai_voice": ("alloy", None),
    "openai_stt_model": ("gpt-4o-mini-transcribe", None),
    "openai_tts_model": ("gpt-4o-mini-tts", None),
    "voicelab_voice": ("voice_01J9NEUTRAL0000000000000001", None),
    "instructions": ("", None),
    "db_url": ("", None),
    "db_write": (False, (True, False)),
    # A request marked done takes what it asked for off the shop database's stock.
    "take_stock": (True, (True, False)),
    # Whether the Telegram bot follows the AI and instructions chosen here, and the
    # tables its customers may ask about: none until they are ticked.
    "telegram_link": (True, (True, False)),
    "bot_tables": ([], None),
}
KEYS = ("gemini_api_key", "openai_api_key", "anthropic_api_key", "voicelab_api_key")


class Config:
    def __init__(self, folder: Path = DATA, env: VoiceSettings | None = None):
        self.folder = folder
        self.folder.mkdir(parents=True, exist_ok=True)
        self._file = folder / "settings.json"
        self._env = self.env = env or VoiceSettings()
        try:
            self._saved = json.loads(self._file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._saved = {}

    def get(self, name: str):
        if name in self._saved:
            return self._saved[name]
        # The model names and voices already chosen in .env are kept, apart from the
        # Gemini text model, where the studio has its own default.
        if name != "gemini_model" and name in self._env.model_fields_set:
            return getattr(self._env, name)
        return FIELDS[name][0]

    def saved(self, name: str) -> bool:
        """Whether it was chosen here, rather than coming from .env or the default."""
        return name in self._saved

    def key(self, name: str) -> str:
        if value := self._saved.get(name):
            return value
        secret = getattr(self._env, name)
        return secret.get_secret_value() if secret else ""

    def settings(self) -> VoiceSettings:
        """.env's settings with the site's choices on top, for the code Aida already has."""
        update = {
            name: self.get(name)
            for name in (
                "gemini_model", "openai_model", "aida_model", "gemini_live_model",
                "gemini_voice", "voicelab_voice",
            )  # fmt: skip
        }
        update |= {name: SecretStr(self.key(name)) if self.key(name) else None for name in KEYS}
        update |= {"llm_provider": self.get("brain"), "voice_language": self.get("language")}
        return self._env.model_copy(update=update)

    def public(self) -> dict:
        """For the page: everything except the secrets themselves."""
        out = {name: self.get(name) for name in FIELDS if name != "db_url"}
        out["keys"] = {name: bool(self.key(name)) for name in KEYS}
        return out

    def update(self, changes: dict) -> None:
        saved = dict(self._saved)
        for name, value in changes.items():
            if name in KEYS:
                if not isinstance(value, str):
                    raise ValueError(f"{name} must be text")
                if value.strip():  # an empty box leaves the key as it is
                    saved[name] = value.strip()
                continue
            if name not in FIELDS:
                raise ValueError(f"unknown setting: {name}")
            default, allowed = FIELDS[name]
            if type(value) is not type(default) or (allowed and value not in allowed):
                raise ValueError(f"bad value for {name}")
            if isinstance(value, list) and not all(isinstance(v, str) for v in value):
                raise ValueError(f"bad value for {name}")
            if isinstance(value, str):
                value = value.strip()[:8000]
                if not value and default:
                    saved.pop(name, None)
                    continue
            saved[name] = value
        temporary = self._file.with_suffix(".tmp")
        temporary.write_text(json.dumps(saved, indent=2, ensure_ascii=False), encoding="utf-8")
        temporary.replace(self._file)
        self._saved = saved
