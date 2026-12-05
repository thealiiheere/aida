"""On a voice call Aida keeps to Uzbek, Russian and English, and follows mixed speech."""

from studio.brain import Brain
from studio.live import REMINDER, LiveSession, greeting
from studio.phone import PhoneTools
from studio.server import Studio
from tests.test_studio import Telegram, make_config


async def nobody(message):
    pass


def setup_for(tmp_path, language: str) -> dict:
    config = make_config(tmp_path)
    config.update({"language": language})
    space = Studio(config, Telegram())
    tools = PhoneTools(space, nobody)
    return LiveSession(config, tools, Brain(config, tools), nobody)._setup()["setup"]


def test_the_call_opens_and_ends_with_the_three_languages(tmp_path):
    setup = setup_for(tmp_path, "uz")
    text = setup["systemInstruction"]["parts"][0]["text"]
    assert text.startswith("# Language: ONLY Uzbek, Russian or English")
    assert text.endswith(REMINDER)
    assert "Start the call in Uzbek." in text
    assert '"Skidka bormi?"' in text and "Kazakh, Kyrgyz, Karakalpak" in text
    # The typed chat's looser line is not on the call.
    assert "unless the customer uses another language" not in text
    assert setup["generationConfig"]["temperature"] == 0.6
    assert setup["realtimeInputConfig"]["automaticActivityDetection"]["silenceDurationMs"] == 800


def test_the_starting_language_and_greeting_follow_the_setting(tmp_path):
    text = setup_for(tmp_path, "ru")["systemInstruction"]["parts"][0]["text"]
    assert "Start the call in Russian." in text
    assert "in Russian with the store's name" in greeting("ru") and "Assalomu alaykum" in greeting("ru")
    assert "in Uzbek with the store's name" in greeting("uz") and "Здравствуйте" in greeting("uz")
    assert "Russian" not in greeting("en")


def test_typed_chat_keeps_its_own_language_line(tmp_path):
    space = Studio(make_config(tmp_path), Telegram())
    typed = PhoneTools(space, nobody).prompt()
    assert "unless the customer uses another language" in typed and "# Language:" not in typed
