"""Everything on one web server, such as a Render web service: uv run python -m studio.hosted

Only $PORT is public. On it, "/" is the customers' Mini App and "/admin/" is the dashboard, where the
chief admin (ADMIN_LOGIN, STUDIO_PASSWORD) signs in and makes other accounts. The store backend listens on this machine only, and the
Telegram chat runs beside it. If any of the three stops, all do, so the host restarts
them together.
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

from app.config import Settings
from app.telegram import TelegramNotifier

from . import miniapp, miniapp_button, server
from .auth import SHORTEST_PASSWORD, Users
from .config import DATA, Config

log = logging.getLogger("aida.hosted")

SIGNED_IN = 7 * 86400
SHORTEST_PASSWORD = 10
TRIES = 20  # wrong passwords in ten minutes, from everyone together
COOKIE = "aida_admin"
class Gate:
    """Sends /admin/ to the dashboard, which asks for a login itself, and the rest to the
    Mini App."""

    def __init__(self, public, admin):
        self._public = public
        self._admin = admin

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":  # the studio connects its database here
            return await self._admin(scope, receive, send)
        path = scope["path"]
        if path == "/healthz":
            return await _reply(send, 200, "ok", "text/plain")
        if path != "/admin" and not path.startswith("/admin/"):
            return await self._public(scope, receive, send)
        if path == "/admin":
            return await _redirect(send, "/admin/")
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        inner = {**scope, "path": path.removeprefix("/admin"), "headers": _as_local(headers)}
        inner["raw_path"] = inner["path"].encode()
        return await self._admin(inner, receive, send)


def _as_local(headers: dict[str, str]) -> list[tuple[bytes, bytes]]:
    """The studio only answers its own computer. A visitor from the studio's own page is
    presented that way; a request another website made keeps its origin, and is refused."""
    host = headers.get("host", "")
    origin = headers.get("origin")
    out = dict(headers, host="localhost")
    if origin is not None and urlsplit(origin).netloc == host:
        out["origin"] = "http://localhost"
    return [(k.encode("latin-1"), v.encode("latin-1")) for k, v in out.items()]


async def _reply(send, status: int, text: str, kind: str = "text/html", extra=()):
    body = text.encode()
    headers = [(b"content-type", f"{kind}; charset=utf-8".encode()), *extra]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


async def _redirect(send, to: str):
    await _reply(send, 303, "", extra=[(b"location", to.encode())])


def first_admin(users: Users, login: str, password: str) -> None:
    """On a server the chief admin comes from the environment, never from a web form."""
    if not users.empty():
        return
    if len(password) < SHORTEST_PASSWORD:
        log.warning("STUDIO_PASSWORD is shorter than %d: nobody can sign in to /admin.",
                    SHORTEST_PASSWORD)  # fmt: skip
        return
    users.add(login or "admin", password, "admin")


def seed_settings(text: str, config: Config) -> None:
    """STUDIO_SETTINGS (JSON) restores the site's choices on a host that forgets its disk.

    Only on a fresh start: what is saved on the site afterwards wins until the next one.
    """
    if not text.strip() or (config.folder / "settings.json").exists():
        return
    try:
        config.update(json.loads(text))
    except (ValueError, AttributeError) as exc:
        log.error("STUDIO_SETTINGS was not applied: %s", exc)


def main() -> int:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(message)s")
    logging.getLogger("httpx2").setLevel(logging.WARNING)  # its URLs carry the bot token
    settings = Settings()
    if settings.telegram_bot_token is None:
        log.error("Set TELEGRAM_BOT_TOKEN.")
        return 1
    seed_settings(os.environ.get("STUDIO_SETTINGS", ""), Config(DATA))

    # RUN_STORE=0 and RUN_BOT=0 where the store and the chat already run on their own,
    # as on a server set up by deploy/setup-server.sh.
    others = []
    if os.environ.get("RUN_STORE", "1") != "0":
        others.append(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "8000"]
        )
    if os.environ.get("RUN_BOT", "1") != "0":
        others.append([sys.executable, "-m", "chat"])
    children = [subprocess.Popen(command) for command in others]

    public = miniapp.create_app(
        settings.telegram_bot_token.get_secret_value(), TelegramNotifier(settings)
    )
    studio = server.create_app(allow_setup=False)
    first_admin(
        studio.state.users, os.environ.get("ADMIN_LOGIN", ""),
        os.environ.get("STUDIO_PASSWORD", ""),
    )  # fmt: skip
    app = Gate(public, studio)
    web = uvicorn.Server(
        uvicorn.Config(
            app, host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "10000")),
            ws_max_size=3_000_000, lifespan="on",
        )  # fmt: skip
    )

    def watch() -> None:
        while not web.should_exit:
            if any(child.poll() is not None for child in children):
                log.error("a part of Aida stopped, so all of it is stopping")
                web.should_exit = True
            time.sleep(2)

    threading.Thread(target=watch, daemon=True).start()
    if address := os.environ.get("RENDER_EXTERNAL_URL"):
        miniapp_button.main(address)
    try:
        web.run()
        # Stopping by itself, rather than because the host asked, is a failure.
        return int(any(child.poll() is not None for child in children))
    finally:
        for child in children:
            child.terminate()
        for child in children:
            try:
                child.wait(10)
            except subprocess.TimeoutExpired:
                child.kill()


if __name__ == "__main__":
    sys.exit(main())
