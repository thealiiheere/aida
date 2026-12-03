"""Each account's SIP number: its saved settings, its registration, and its calls.

A call is answered by the same Aida that talks on the dashboard's Suhbat page: the
account's own database, instructions, voice and Gemini key. Nothing is shared between
accounts.
"""

import asyncio
import base64
import ipaddress
import json
import logging
import os
import re
import socket
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from voice.audio import PhoneDownsampler, phone_to_pcm16k

from .brain import Brain
from .live import LiveSession
from .sip import FRAME, SILENCE, Account, Call, SipClient, networks
from .tools import StudioTools, _write_tool

log = logging.getLogger("aida.studio.phone")

MAX_SECONDS = 20 * 60
KEPT_CALLS = 30
HOST = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
NAME = re.compile(r"[A-Za-z0-9_.+@*#-]{1,64}")


class SipStore:
    """One account's SIP settings, in its own folder. The password is never read back out."""

    def __init__(self, folder: Path):
        self._file = folder / "sip.json"
        self._calls = folder / "sip_calls.json"

    def get(self) -> dict:
        try:
            saved = json.loads(self._file.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            saved = {}
        return {
            "enabled": saved.get("enabled") is True,
            "server": saved.get("server", ""),
            "port": saved.get("port", 5060),
            "user": saved.get("user", ""),
            "auth_user": saved.get("auth_user", ""),
            "password": saved.get("password", ""),
            "public_ip": saved.get("public_ip", ""),
            "extra_ips": saved.get("extra_ips", ""),
        }

    def public(self) -> dict:
        saved = self.get()
        return {k: v for k, v in saved.items() if k != "password"} | {"has_password": bool(saved["password"])}

    def update(self, changes: dict) -> None:
        saved = self.get()
        for name, value in changes.items():
            match name:
                case "enabled":
                    saved["enabled"] = value is True
                case "server":
                    value = str(value).strip().lower().removeprefix("sip:")
                    if value and not HOST.fullmatch(value):
                        raise ValueError("Server manzili noto'g'ri yozilgan (masalan sip.provayder.uz).")
                    saved["server"] = value
                case "port":
                    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 65535:
                        raise ValueError("Port 1 dan 65535 gacha son bo'lsin (odatda 5060).")
                    saved["port"] = value
                case "user" | "auth_user":
                    value = str(value).strip()
                    if value and not NAME.fullmatch(value):
                        raise ValueError("SIP login faqat harf, raqam va . _ + @ - belgilaridan iborat bo'lsin.")
                    saved[name] = value
                case "password":
                    if not isinstance(value, str) or len(value) > 128:
                        raise ValueError("Parol 128 belgidan oshmasin.")
                    if value:  # an empty box leaves it as it is
                        saved["password"] = value
                case "public_ip":
                    value = str(value).strip()
                    if value:
                        try:
                            ipaddress.IPv4Address(value)
                        except ValueError:
                            raise ValueError("Tashqi IP manzil noto'g'ri (masalan 203.0.113.5).") from None
                    saved["public_ip"] = value
                case "extra_ips":
                    value = ", ".join(str(value).replace(",", " ").split())
                    try:
                        found = networks(value)
                    except ValueError:
                        raise ValueError("Provayder IP manzillari noto'g'ri (masalan 203.0.113.7, 198.51.100.0/24).") from None
                    if len(found) > 20 or any(n.prefixlen < 16 for n in found):
                        raise ValueError("Ko'pi bilan 20 ta IP yoki /16 dan kichik bo'lmagan oraliq yozing.")
                    saved["extra_ips"] = value
                case _:
                    raise ValueError(f"Noma'lum sozlama: {name}")
        if saved["enabled"] and not (saved["server"] and saved["user"] and saved["password"]):
            raise ValueError("Yoqish uchun server, SIP login va parolni kiriting.")
        self._file.write_text(json.dumps(saved), encoding="utf-8")

    def calls(self) -> list[dict]:
        try:
            return json.loads(self._calls.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return []

    def add_call(self, entry: dict) -> None:
        self._calls.write_text(json.dumps([entry, *self.calls()][:KEPT_CALLS]), encoding="utf-8")


class PhoneTools(StudioTools):
    """On the phone nobody is at the screen to press Confirm, so Aida can't change data."""

    @property
    def definitions(self) -> list[dict]:
        return [t for t in super().definitions if t["name"] != _write_tool()["name"]]


class Phone:
    """Runs every enabled account's SIP line. Keys are "admin" or a user's login."""

    def __init__(self, active: Callable[[str], bool] = lambda key: True, rtp_ports: range | None = None):
        self._lines: dict[str, tuple[SipClient, asyncio.Task]] = {}
        self._active = active
        self._rtp_ports = rtp_ports or port_range(os.environ.get("SIP_RTP_PORTS", ""))

    async def apply(self, key: str, space, admin: bool) -> None:
        """(Re)start an account's line from its saved settings, or stop it."""
        await self.stop(key)
        saved = space.sip.get()
        if not saved["enabled"]:
            return

        def accept() -> str | None:
            if not self._active(key):
                return "Hisob o'chirilgan."
            if not space.config.settings().gemini_api_key:
                return "Gemini kaliti kiritilmagan."
            return None

        async def on_call(call: Call) -> None:
            await answer(space, call)

        account = Account(
            saved["server"], saved["port"], saved["user"], saved["password"], saved["auth_user"], saved["public_ip"],
            saved["extra_ips"],
        )  # fmt: skip
        extra = {"rtp_ports": self._rtp_ports} if self._rtp_ports else {}
        client = SipClient(account, accept, on_call, public_only=not admin, **extra)
        self._lines[key] = (client, asyncio.create_task(client.run()))

    async def stop(self, key: str) -> None:
        if line := self._lines.pop(key, None):
            client, task = line
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await client.stop()

    def status(self, key: str) -> dict:
        if not (line := self._lines.get(key)):
            return {"state": "off", "error": "", "note": "", "calls_taken": 0}
        client, task = line
        error = client.error or ("" if not task.done() else "To'xtadi.")
        return {"state": client.state if not task.done() else "failed", "error": error, "note": client.note,
                "calls_taken": client.calls_taken}  # fmt: skip

    async def close(self) -> None:
        for key in list(self._lines):
            await self.stop(key)


async def answer(space, call: Call) -> None:
    """Talk to one caller until either side hangs up, or twenty minutes have passed."""
    started = time.monotonic()
    loop = asyncio.get_running_loop()
    outgoing: asyncio.Queue[bytes] = asyncio.Queue()
    incoming: asyncio.Queue[bytes] = asyncio.Queue(maxsize=200)
    down = PhoneDownsampler(24000)
    spoken = bytearray()
    said: list[tuple[str, str]] = []

    async def emit(message: dict) -> None:
        match message.get("type"):
            case "audio":
                spoken.extend(down.feed(base64.b64decode(message["data"])))
                while len(spoken) >= FRAME:
                    outgoing.put_nowait(bytes(spoken[:FRAME]))
                    del spoken[:FRAME]
            case "stop_audio":  # the caller talked over Aida
                spoken.clear()
                while not outgoing.empty():
                    outgoing.get_nowait()
            case "partial":
                role, text = message["role"], message["text"]
                if said and said[-1][0] == role:
                    said[-1] = (role, said[-1][1] + text)
                else:
                    said.append((role, text))
            case "live" if message.get("on") is False:
                call.ended.set()

    def heard(mulaw: bytes) -> None:
        if not incoming.full():
            incoming.put_nowait(mulaw)

    call.on_audio = heard
    tools = PhoneTools(space, emit)
    brain = Brain(space.config, tools, space.llm_factory)
    live = LiveSession(space.config, tools, brain, emit)

    async def listen() -> None:
        while True:
            await live.hear(base64.b64encode(phone_to_pcm16k(await incoming.get())).decode())

    async def speak() -> None:
        # In real time: 20 ms every 20 ms, and quiet when Aida has nothing to say.
        due = loop.time()
        while True:
            try:
                frame = outgoing.get_nowait()
            except asyncio.QueueEmpty:
                frame = SILENCE
            call.rtp.send(frame)
            due += 0.02
            if (late := loop.time() - due) > 0.2:
                due += late
            await asyncio.sleep(max(0.0, due - loop.time()))

    jobs = [asyncio.create_task(live.run()), asyncio.create_task(listen()), asyncio.create_task(speak())]
    over = asyncio.create_task(call.ended.wait())
    try:
        await asyncio.wait([over, jobs[0]], timeout=MAX_SECONDS, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for job in (*jobs, over):
            job.cancel()
        await asyncio.gather(*jobs, over, return_exceptions=True)
        text = "\n".join(f"{'Mijoz' if r == 'user' else 'Aida'}: {t.strip()}" for r, t in said)
        space.sip.add_call(
            {
                "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "number": call.number,
                "seconds": round(time.monotonic() - started),
                "text": text[:3000],
            }
        )


def port_range(text: str) -> range | None:
    """SIP_RTP_PORTS, such as 40000-40099: the UDP ports calls' sound may use, to match a
    firewall. Empty or unreadable means the default."""
    first, _, last = text.strip().partition("-")
    if not (first.isdigit() and last.isdigit() and 1024 <= int(first) < int(last) <= 65535):
        if text.strip():
            log.warning("SIP_RTP_PORTS should look like 40000-40099; the default is used.")
        return None
    return range(int(first), int(last) + 1)


def resolves_publicly(host: str, port: int, resolve: Callable = socket.getaddrinfo) -> bool:
    """For accounts that aren't the admin's: the provider must be out on the internet."""
    try:
        found = {info[4][0] for info in resolve(host, port, family=socket.AF_INET)}
    except OSError:
        return False
    return bool(found) and all(ipaddress.ip_address(a).is_global for a in found)
