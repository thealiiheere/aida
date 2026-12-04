"""Aida's full system prompts: the channel's own part, the shared guardrails, then the
three languages she speaks."""

from pathlib import Path

from .language import language_rule

FOLDER = Path(__file__).parent


def chat_prompt(store_name: str, admin_name: str, language: str = "en") -> str:
    return _build("system_prompt.md", store_name, admin_name) + "\n\n" + language_rule(language)


def voice_prompt(store_name: str, admin_name: str, language: str = "en") -> str:
    extra = {"uz": ("voice_uzbek.md",), "ru": ("voice_russian.md",)}.get(language, ())
    return _build("voice_system_prompt.md", store_name, admin_name, extra) + "\n\n" + language_rule(language)


def _build(file: str, store_name: str, admin_name: str, extra: tuple[str, ...] = ()) -> str:
    names = (file, "guardrails.md", *extra)
    parts = [(FOLDER / name).read_text(encoding="utf-8") for name in names]
    text = "\n".join(parts)
    return text.replace("[Store Name]", store_name).replace("[Admin Name]", admin_name)
