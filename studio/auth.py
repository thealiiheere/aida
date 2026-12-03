"""Who may open the dashboard.

The chief admin makes everyone's login and password. Passwords are kept only as scrypt
hashes, and sessions on the server, so switching an account off signs it out at once.
"""

import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from collections import defaultdict, deque
from collections.abc import Callable
from contextlib import closing
from html import escape
from pathlib import Path

ROLES = ("admin", "user")
SIGNED_IN = 7 * 86400
SHORTEST_PASSWORD = 8
TRIES = 5  # wrong passwords for one login from one address
LOCKED_SECONDS = 300


class Users:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time):
        self._path = path
        self._clock = clock
        self._wrong: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._run(
            "CREATE TABLE IF NOT EXISTS users (login TEXT PRIMARY KEY, salt BLOB, hash BLOB, "
            "role TEXT, active INTEGER DEFAULT 1, created TEXT DEFAULT (datetime('now','localtime')))"
        )
        self._run("CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, login TEXT, until REAL)")

    def _run(self, sql: str, values: tuple = ()) -> list[dict]:
        with closing(sqlite3.connect(self._path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            with db:
                return [dict(row) for row in db.execute(sql, values).fetchall()]

    def empty(self) -> bool:
        return not self._run("SELECT 1 FROM users LIMIT 1")

    def all(self) -> list[dict]:
        return self._run("SELECT login, role, active, created FROM users ORDER BY role, login")

    def add(self, login: str, password: str, role: str = "user") -> None:
        login = login.strip().lower()
        if not re.fullmatch(r"[a-z0-9_.-]{3,32}", login):
            raise ValueError("Login 3-32 ta lotin harfi, raqam, nuqta yoki chiziqdan iborat bo'lsin.")
        if role not in ROLES:
            raise ValueError("Rol noto'g'ri.")
        salt, hashed = _protect(password)
        try:
            self._run(
                "INSERT INTO users (login, salt, hash, role) VALUES (?, ?, ?, ?)",
                (login, salt, hashed, role),
            )
        except sqlite3.IntegrityError:
            raise ValueError("Bunday login bor.") from None

    def change(self, login: str, *, password: str | None = None, active: bool | None = None) -> None:
        user = self._find(login)
        if active is False and user["role"] == "admin" and self._admins() <= 1:
            raise ValueError("Oxirgi adminni o'chirib bo'lmaydi.")
        if password is not None:
            salt, hashed = _protect(password)
            self._run("UPDATE users SET salt = ?, hash = ? WHERE login = ?", (salt, hashed, login))
        if active is not None:
            self._run("UPDATE users SET active = ? WHERE login = ?", (int(active), login))
        # A new password or a switched-off account ends the sessions it had.
        self._run("DELETE FROM sessions WHERE login = ?", (login,))

    def remove(self, login: str) -> None:
        user = self._find(login)
        if user["role"] == "admin" and user["active"] and self._admins() <= 1:
            raise ValueError("Oxirgi adminni o'chirib bo'lmaydi.")
        self._run("DELETE FROM sessions WHERE login = ?", (login,))
        self._run("DELETE FROM users WHERE login = ?", (login,))

    def _find(self, login: str) -> dict:
        found = self._run("SELECT * FROM users WHERE login = ?", (login,))
        if not found:
            raise ValueError("Bunday foydalanuvchi yo'q.")
        return found[0]

    def _admins(self) -> int:
        return self._run("SELECT count(*) AS n FROM users WHERE role = 'admin' AND active")[0]["n"]

    def sign_in(self, login: str, password: str, address: str) -> str:
        """A new session's token, or ValueError with what to tell the visitor."""
        login = login.strip().lower()[:64]
        now = self._clock()
        wrong = self._wrong[(login, address)]
        while wrong and now - wrong[0] > LOCKED_SECONDS:
            wrong.popleft()
        if len(wrong) >= TRIES:
            raise ValueError("Ko'p urinish bo'ldi. 5 daqiqadan keyin urinib ko'ring.")
        found = self._run("SELECT * FROM users WHERE login = ? AND active", (login,))
        # Hashed even for an unknown login, so the time taken doesn't tell which exist.
        salt = found[0]["salt"] if found else b"\0" * 16
        right = hmac.compare_digest(_hash(password, salt), found[0]["hash"] if found else b"")
        if not right:
            wrong.append(now)
            raise ValueError("Login yoki parol noto'g'ri.")
        wrong.clear()
        token = secrets.token_urlsafe(32)
        self._run("DELETE FROM sessions WHERE until < ?", (now,))
        self._run("INSERT INTO sessions VALUES (?, ?, ?)", (_digest(token), login, now + SIGNED_IN))
        return token

    def who(self, token: str) -> dict | None:
        if not token:
            return None
        found = self._run(
            "SELECT u.login, u.role FROM sessions s JOIN users u ON u.login = s.login "
            "WHERE s.token = ? AND s.until > ? AND u.active",
            (_digest(token), self._clock()),
        )
        return found[0] if found else None

    def sign_out(self, token: str) -> None:
        self._run("DELETE FROM sessions WHERE token = ?", (_digest(token),))


def _hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password[:200].encode(), salt=salt, n=2**14, r=8, p=1)


def _protect(password: str) -> tuple[bytes, bytes]:
    if len(password) < SHORTEST_PASSWORD:
        raise ValueError(f"Parol kamida {SHORTEST_PASSWORD} ta belgi bo'lsin.")
    salt = secrets.token_bytes(16)
    return salt, _hash(password, salt)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def sign_in_page(problem: str = "", setup: bool = False) -> str:
    title = "Bosh adminni yarating" if setup else "Dashboardga kirish"
    note = (
        "Bu birinchi kirish. O'zingizga login va kamida 8 belgili parol o'ylab toping."
        if setup
        else "Login va parolni bosh administrator beradi."
    )
    again = (
        '<input type="password" name="again" placeholder="Parolni takrorlang" required '
        'autocomplete="new-password">'
        if setup
        else ""
    )
    return f"""<!doctype html><html lang="uz"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Aida: {title}</title>
<style>*{{box-sizing:border-box}}body{{font:15px/1.5 Inter,"Segoe UI",system-ui,sans-serif;margin:0;
min-height:100vh;display:grid;place-items:center;color:#131a2e;background:#f7f8fc}}
form{{width:min(380px,92vw);padding:36px 32px;border-radius:22px;text-align:center;background:#fff;
border:1px solid #e8ebf3;box-shadow:0 10px 40px rgba(20,32,70,.07)}}
img{{width:72px;height:72px;border-radius:20px;border:1px solid #e8ebf3}}
h1{{font-size:22px;margin:16px 0 4px}}p{{color:#77809a;margin:0 0 18px;font-size:13.5px}}
input,button{{width:100%;font:inherit;border-radius:12px;padding:13px 15px;margin-top:10px}}
input{{border:1px solid #e8ebf3;color:inherit;outline:0}}
input:focus{{border-color:#1f7bff;box-shadow:0 0 0 3px #eaf2ff}}
button{{border:0;background:#1f7bff;color:#fff;font-weight:600;cursor:pointer;margin-top:18px}}
.bad{{color:#e5484d;margin:14px 0 0}}a{{color:#77809a;display:block;margin-top:18px;font-size:13px}}</style>
<form method="post"><img src="logo.png" alt=""><h1>{title}</h1><p>{note}</p>
<input name="login" placeholder="Login" required autofocus autocomplete="username">
<input type="password" name="password" placeholder="Parol" required
autocomplete="{"new-password" if setup else "current-password"}">{again}
<button>{"Yaratish" if setup else "Kirish"}</button>
{f'<p class="bad">{escape(problem)}</p>' if problem else ""}
<a href="sayt/">← Bosh sahifa</a></form></html>"""
