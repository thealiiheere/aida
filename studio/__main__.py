"""Run the studio: uv run python -m studio, then open http://localhost:8002"""

import logging

import uvicorn

from .server import create_app

logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(message)s")
# httpx logs whole URLs, and Telegram's carry the bot token.
logging.getLogger("httpx2").setLevel(logging.WARNING)
# Local only: whoever can open the page can read the connected database.
uvicorn.run(create_app(), host="127.0.0.1", port=8002)
