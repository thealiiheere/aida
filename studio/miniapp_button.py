"""Puts the Mini App on the bot's menu button, which every customer sees.

    uv run python -m studio.miniapp_button https://your-address
    uv run python -m studio.miniapp_button off
"""

import sys

import httpx2

from app.config import Settings


def main(argument: str) -> int:
    if argument != "off" and not argument.startswith("https://"):
        print("Give an https:// address, or off.")
        return 1
    settings = Settings()
    button = (
        {"type": "default"}
        if argument == "off"
        else {"type": "web_app", "text": "Aida", "web_app": {"url": argument}}
    )
    token = settings.telegram_bot_token.get_secret_value()
    try:
        response = httpx2.post(
            f"{settings.telegram_api_url}/bot{token}/setChatMenuButton",
            json={"menu_button": button},
            timeout=20,
        )
        body = response.json()
    except (httpx2.HTTPError, ValueError) as exc:
        print(f"Telegram wasn't reached ({type(exc).__name__}).")
        return 1
    print("Done." if body.get("ok") else f"Telegram refused: {body.get('description')}")
    return 0 if body.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) == 2 else ""))
