"""Each ordinary user's own corner: their database, requests, AI choices and keys.

The AI works for a user only with a key of their own. What a user connects and
collects is theirs alone, in studio/data/users/<login>/. The admin's own database stays
the one the Telegram bot and the Mini App use.
"""

import ipaddress
import re
import shutil
import socket
import threading
from collections.abc import Callable
from pathlib import Path

from sqlalchemy.engine import make_url

from app.telegram import Delivery

from .config import KEYS, Config
from .database import DbError

OWN = ("db_url", "db_write", "take_stock")
# What a user may choose for themselves. Model names stay with the admin: they decide
# what each answer costs on the shared keys.
CHOICES = ("mode", "brain", "stt", "tts", "language", "instructions", "gemini_voice",
           "openai_voice", "voicelab_voice")  # fmt: skip


class UserConfig:
    """A user's own choices over the shared settings; their database is only their own."""

    def __init__(self, shared: Config, folder: Path):
        self._shared = shared
        self._own = Config(folder, shared.env)
        self._env = shared.env
        self.folder = folder

    def get(self, name: str):
        if name in OWN:
            return self._own.get(name)
        if name == "bot_tables":
            return []
        if name in CHOICES and self._own.saved(name):
            return self._own.get(name)
        if name == "instructions":  # the admin's, written about the admin's shop
            return ""
        return self._shared.get(name)

    def key(self, name: str) -> str:
        """Only their own: nobody's answers are paid for with the admin's keys."""
        return self._own.key(name) if self._own.saved(name) else ""

    def settings(self):
        return Config.settings(self)

    def public(self) -> dict:
        out = Config.public(self)
        # Only says which keys are their own; nothing about the admin's.
        out["keys"] = {name: self._own.saved(name) for name in KEYS}
        return out

    def update(self, changes: dict) -> None:
        if others := [k for k in changes if k not in (*OWN, *CHOICES, *KEYS)]:
            raise ValueError(f"Bu sozlama faqat admin uchun: {', '.join(others)}")
        self._own.update(changes)


class NoTelegram:
    """A user's requests stay in their own list, not in the admin's Telegram group."""

    def send_admin(self, html: str, document: str | None = None) -> Delivery:
        return Delivery(delivered=False, mode="off", message=html)

    def close(self) -> None:
        pass


def check_link(link: str, resolve: Callable = socket.getaddrinfo) -> None:
    """A user's database must be a server out on the internet.

    A SQLite path would open any file on this computer, the passwords' among them, and an
    address on the local network would let a user reach what only this computer should.
    """
    try:
        url = make_url(link.strip().strip('"'))
    except Exception:
        raise DbError("Baza havolasi noto'g'ri yozilgan.") from None
    if url.drivername.split("+")[0] not in ("postgresql", "postgres", "mysql", "mariadb"):
        raise DbError("Faqat PostgreSQL yoki MySQL havolasi qabul qilinadi.")
    if set(url.query) - {"sslmode"}:  # others can name another host or a local file
        raise DbError("Havolada sslmode dan boshqa qo'shimcha parametr bo'lmasin.")
    host = url.host or ""
    if not re.fullmatch(r"[A-Za-z0-9._-]+|[0-9A-Fa-f:]+", host):
        raise DbError("Havolada server manzili bo'lishi kerak.")
    try:
        found = {info[4][0] for info in resolve(host, url.port or 5432)}
    except OSError:
        raise DbError("Bunday server topilmadi.") from None
    if not found or not all(ipaddress.ip_address(a.split("%")[0]).is_global for a in found):
        raise DbError("Ichki yoki shu kompyuterdagi manzilga ulab bo'lmaydi.")


class Spaces:
    def __init__(self, shared: Config, make: Callable):
        self._shared = shared
        self._make = make  # (config, telegram) -> a Studio
        self._open: dict = {}
        self._lock = threading.Lock()

    def _folder(self, login: str) -> Path:
        if not re.fullmatch(r"[a-z0-9_.-]{3,32}", login) or set(login) == {"."}:
            raise ValueError("bad login")
        return self._shared.folder / "users" / login

    def get(self, login: str):
        """Opens their database the first time, so call it off the event loop."""
        with self._lock:
            if login not in self._open:
                space = self._make(UserConfig(self._shared, self._folder(login)), NoTelegram())
                if link := space.config.get("db_url"):
                    try:
                        check_link(link)
                        space.connect(link)
                    except DbError as exc:
                        space.database_problem = str(exc)
                self._open[login] = space
            return self._open[login]

    def remove(self, login: str) -> None:
        """With the account go its saved link and requests, so a new one starts empty."""
        with self._lock:
            if space := self._open.pop(login, None):
                space.connect("")
            shutil.rmtree(self._folder(login), ignore_errors=True)

    def close(self) -> None:
        with self._lock:
            for space in self._open.values():
                space.connect("")
            self._open.clear()
