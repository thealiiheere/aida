"""A small SIP phone: registers an account with a provider and answers its calls.

Only what an ordinary provider needs: UDP, digest login, an incoming call answered with
G.711 (PCMU or PCMA) audio over RTP. The call's sound is 8 kHz mu-law in 20 ms pieces,
which is what the rest of Aida already speaks.

Behind NAT (a home router, a cloud host) it learns its outside address from the provider's
answer to REGISTER and keeps the way in open with a small packet every 25 seconds.
"""

import asyncio
import hashlib
import ipaddress
import logging
import random
import re
import secrets
import socket
import struct
from array import array
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from voice.audio import mulaw_to_pcm, pcm_to_mulaw

log = logging.getLogger("aida.studio.sip")

FRAME = 160  # 20 ms of 8 kHz audio, a byte each
SILENCE = b"\xff" * FRAME
CODECS = {0: "PCMU", 8: "PCMA"}  # RTP payload types we speak, best first
SHORT = {"v": "via", "f": "from", "t": "to", "i": "call-id", "m": "contact", "l": "content-length", "c": "content-type"}
REASONS = {100: "Trying", 180: "Ringing", 200: "OK", 404: "Not Found", 481: "Call/Transaction Does Not Exist",
           486: "Busy Here", 488: "Not Acceptable Here", 503: "Service Unavailable", 603: "Decline"}  # fmt: skip
KEEPALIVE = 25  # seconds between the packets that keep a NAT router's way in open
HASHES = {"MD5": hashlib.md5, "SHA-256": hashlib.sha256}


class SipError(Exception):
    """Something the person setting up the account can act on."""


# --- G.711 A-law, which Python no longer ships ------------------------------------


def _alaw_decode(code: int) -> int:
    code ^= 0x55
    value = (code & 0x0F) << 4
    segment = (code & 0x70) >> 4
    if segment == 0:
        value += 8
    else:
        value = (value + 0x108) << (segment - 1)
    return value if code & 0x80 else -value


_SEGMENTS = (0x1F, 0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF)


def _alaw_encode(sample: int) -> int:
    sample >>= 3
    if sample >= 0:
        mask = 0xD5
    else:
        mask, sample = 0x55, -sample - 1
    segment = next((i for i, end in enumerate(_SEGMENTS) if sample <= end), 8)
    if segment >= 8:
        return 0x7F ^ mask
    code = segment << 4 | ((sample >> 1) if segment < 2 else (sample >> segment)) & 0x0F
    return code ^ mask


_ALAW_PCM = [_alaw_decode(c) for c in range(256)]
_ALAW_CODE = bytes(_alaw_encode(s) for s in range(-32768, 32768))


def alaw_to_mulaw(audio: bytes) -> bytes:
    return pcm_to_mulaw([_ALAW_PCM[c] for c in audio])


def mulaw_to_alaw(audio: bytes) -> bytes:
    return bytes(_ALAW_CODE[s + 32768] for s in mulaw_to_pcm(audio))


# --- Messages -----------------------------------------------------------------------


@dataclass
class Message:
    first: str
    headers: dict[str, list[str]] = field(default_factory=dict)
    body: str = ""

    @property
    def is_request(self) -> bool:
        return not self.first.startswith("SIP/2.0")

    @property
    def method(self) -> str:
        return self.first.split(" ", 1)[0] if self.is_request else self.h("cseq").split()[-1]

    @property
    def status(self) -> int:
        return int(self.first.split()[1]) if not self.is_request else 0

    def h(self, name: str) -> str:
        return (self.headers.get(name) or [""])[0]

    def all(self, name: str) -> list[str]:
        return self.headers.get(name, [])


def parse(data: bytes) -> Message | None:
    try:
        head, _, body = data.decode("utf-8", "replace").partition("\r\n\r\n")
        lines = head.replace("\r\n ", " ").split("\r\n")
        if not lines[0].strip():
            return None
        message = Message(lines[0].strip(), {}, body)
        if message.first.startswith("SIP/2.0"):
            int(message.first.split()[1])
        elif not message.first.endswith("SIP/2.0"):
            return None
        for line in lines[1:]:
            name, colon, value = line.partition(":")
            if colon:
                name = SHORT.get(name.strip().lower(), name.strip().lower())
                message.headers.setdefault(name, []).append(value.strip())
        return message
    except (ValueError, IndexError):
        return None


def param(header: str, name: str) -> str:
    found = re.search(rf'[;,\s]{name}=("([^"]*)"|[^;,\s]*)', header, re.IGNORECASE)
    return (found.group(2) if found and found.group(2) is not None else found.group(1)) if found else ""


def user_of(header: str) -> str:
    found = re.search(r"sips?:([^@;>\s]+)@", header)
    return found.group(1) if found else ""


def uri_of(header: str) -> str:
    found = re.search(r"<([^>]+)>", header)
    return found.group(1) if found else header.split(";")[0].strip()


def digest(challenge: str, method: str, uri: str, user: str, password: str, counter: int = 1) -> str:
    """The Authorization header's value for a digest challenge (MD5 or SHA-256)."""
    algorithm = (param(challenge, "algorithm") or "MD5").upper()
    if algorithm not in HASHES:
        raise SipError("Provayder qo'llab bo'lmaydigan parol usulini talab qildi.")

    def h(text: str) -> str:
        return HASHES[algorithm](text.encode()).hexdigest()

    realm, nonce, opaque = (param(challenge, n) for n in ("realm", "nonce", "opaque"))
    ha1 = h(f"{user}:{realm}:{password}")
    ha2 = h(f"{method}:{uri}")
    out = f'Digest username="{user}", realm="{realm}", nonce="{nonce}", uri="{uri}"'
    if "auth" in param(challenge, "qop").replace(" ", "").split(","):
        cnonce, nc = secrets.token_hex(8), f"{counter:08x}"
        response = h(f"{ha1}:{nonce}:{nc}:{cnonce}:auth:{ha2}")
        out += f', response="{response}", algorithm={algorithm}, qop=auth, nc={nc}, cnonce="{cnonce}"'
    else:
        out += f', response="{h(f"{ha1}:{nonce}:{ha2}")}", algorithm={algorithm}'
    if opaque:
        out += f', opaque="{opaque}"'
    return out


def parse_sdp(text: str) -> tuple[str, int, list[int]]:
    """(address, port, payload types) of the offered audio."""
    address, port, payloads = "", 0, []
    for line in text.replace("\r", "").split("\n"):
        if line.startswith("c=IN IP4 ") and not (address and port):
            address = line.split()[2].split("/")[0]
        elif line.startswith("m=audio "):
            parts = line.split()
            port = int(parts[1])
            payloads = [int(p) for p in parts[3:] if p.isdigit()]
    if not address or not 0 < port < 65536:
        raise SipError("no audio offered")
    return address, port, payloads


def networks(text: str) -> list[ipaddress.IPv4Network]:
    """IPv4 addresses or ranges, separated by commas or spaces (203.0.113.7, 198.51.100.0/24)."""
    return [ipaddress.IPv4Network(part, strict=False) for part in re.split(r"[,\s]+", text) if part]


def is_global(address: str) -> bool:
    try:
        return ipaddress.ip_address(address).is_global
    except ValueError:
        return False


def local_ip(toward: str) -> str:
    """Which of this computer's addresses is used to reach an address."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect((toward, 9))
            return probe.getsockname()[0]
        except OSError:
            return "127.0.0.1"


# --- The call's sound ---------------------------------------------------------------


class Rtp(asyncio.DatagramProtocol):
    """One call's audio over UDP. Sends from the same port it listens on."""

    def __init__(self, payload: int, remote_ip: str, remote_port: int, on_audio: Callable[[bytes], None]):
        self.payload = payload
        self._remote = (remote_ip, remote_port)
        self._on_audio = on_audio
        self._transport: asyncio.DatagramTransport | None = None
        self._sequence = random.randrange(65536)
        self._stamp = random.randrange(2**32)
        self._ssrc = random.randrange(2**32)
        self.received = 0

    @classmethod
    async def open(cls, payload, remote_ip, remote_port, on_audio, ports: range) -> "Rtp":
        loop = asyncio.get_running_loop()
        rtp = cls(payload, remote_ip, remote_port, on_audio)
        choices = list(ports)
        random.shuffle(choices)
        for port in choices[:40]:
            if port % 2:
                continue
            try:
                await loop.create_datagram_endpoint(lambda: rtp, local_addr=("0.0.0.0", port))
                return rtp
            except OSError:
                continue
        raise SipError("no free audio port")

    @property
    def port(self) -> int:
        return self._transport.get_extra_info("sockname")[1]

    def connection_made(self, transport) -> None:
        self._transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        # Only the other side of this call; its port is learned from its first packet.
        if addr[0] != self._remote[0] or len(data) < 12 or data[0] >> 6 != 2:
            return
        self._remote = addr
        length = 12 + 4 * (data[0] & 0x0F)
        if data[0] & 0x10:
            if len(data) < length + 4:
                return
            length += 4 + 4 * struct.unpack("!H", data[length + 2 : length + 4])[0]
        end = len(data) - (data[-1] if data[0] & 0x20 else 0)
        if data[1] & 0x7F != self.payload or end <= length:
            return  # not the audio (a keypad tone, comfort noise)
        audio = data[length:end]
        self.received += 1
        self._on_audio(audio if self.payload == 0 else alaw_to_mulaw(audio))

    def send(self, mulaw: bytes) -> None:
        if not self._transport or self._transport.is_closing():
            return
        audio = mulaw if self.payload == 0 else mulaw_to_alaw(mulaw)
        header = struct.pack(
            "!BBHII", 0x80, self.payload | (0x80 if self._sequence == 0 else 0), self._sequence, self._stamp, self._ssrc
        )
        self._sequence = (self._sequence + 1) % 65536
        self._stamp = (self._stamp + len(mulaw)) % 2**32
        self._transport.sendto(header + audio, self._remote)

    def move(self, remote_ip: str, remote_port: int) -> None:
        """The other side said its audio now comes from somewhere else."""
        self._remote = (remote_ip, remote_port)

    def close(self) -> None:
        if self._transport:
            self._transport.close()


# --- The account and its calls ---------------------------------------------------------


@dataclass
class Account:
    server: str
    port: int
    user: str
    password: str
    auth_user: str = ""
    public_ip: str = ""
    # The provider's other addresses that may ring this number (its calls don't always
    # come from the server it registers with): IPs or ranges, as networks() reads them.
    extra_ips: str = ""


class Call:
    """An answered call: its audio, and a way to end it."""

    def __init__(self, client: "SipClient", message: Message, addr, rtp: Rtp, to_tag: str):
        self.client = client
        self.number = user_of(message.h("from")) or "unknown"
        self.id = message.h("call-id")
        self.rtp = rtp
        self.ended = asyncio.Event()
        self.addr = addr
        self._from = message.h("to") + f";tag={to_tag}"  # ours, now
        self._to = message.h("from")
        self._target = uri_of(message.h("contact")) or f"sip:{self.number}@{addr[0]}:{addr[1]}"
        self._routes = list(message.all("record-route"))
        self._invite_cseq = message.h("cseq")
        self._reply = ""
        self._cseq = 1
        self.closed = False
        self.on_audio: Callable[[bytes], None] = lambda audio: None  # set by whoever handles the call

    def _close(self) -> None:
        """This side's part of ending the call: no more sound, and the line is free."""
        self.closed = True
        self.ended.set()
        self.rtp.close()
        self.client._finish(self)

    async def hang_up(self) -> None:
        """End the call from this side. `ended` may already be set (Aida finished, or
        the time ran out): the provider is still told, or the caller would hear silence."""
        if self.closed:
            return
        self._close()
        await self.client._bye(self)


class SipClient(asyncio.DatagramProtocol):
    """Keeps an account registered, and hands each incoming call to `on_call`."""

    def __init__(
        self,
        account: Account,
        accept: Callable[[], str | None],
        on_call: Callable[[Call], Awaitable[None]],
        *,
        public_only: bool = False,
        rtp_ports: range = range(40000, 40100),
    ):
        self.account = account
        self._accept = accept  # None to answer, or the reason not to
        self._on_call = on_call
        self._public_only = public_only
        self._rtp_ports = rtp_ports
        self.state = "starting"
        self.error = ""
        self.note = ""
        self.calls_taken = 0
        self._transport: asyncio.DatagramTransport | None = None
        self._servers: set[str] = set()
        self._trusted = networks(account.extra_ips)
        if public_only:  # an ordinary user's line may only be rung from out on the internet
            self._trusted = [n for n in self._trusted if n.is_global]
        self._outside: tuple[str, int] | None = None  # our address as the provider sees it, behind NAT
        self._moved = False
        self._server_addr: tuple[str, int] = ("", 0)
        self._waiting: dict[tuple[str, int], asyncio.Future] = {}
        self._call: Call | None = None
        self._tasks: set[asyncio.Task] = set()
        self._call_id = f"{secrets.token_hex(8)}@aida"
        self._cseq = 0
        self._tag = secrets.token_hex(4)

    # -- plumbing

    def connection_made(self, transport) -> None:
        self._transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        if len(data) < 4:  # a keep-alive
            return
        if (message := parse(data)) is None:
            return
        if not message.is_request:
            key = (message.h("call-id"), int(message.h("cseq").split()[0] or 0))
            if (future := self._waiting.get(key)) and not future.done():
                future.set_result(message)
            return
        # Calls and hang-ups come from the provider, not from anyone on the internet.
        if not self._from_provider(addr[0]):
            log.info("ignored a %s from %s", message.method, addr[0])
            if message.method == "INVITE":
                self.note = (f"{addr[0]} manzilidan qo'ng'iroq keldi, lekin u provayder serveri emas. "
                             "Agar bu provayderingiz bo'lsa, uni \"Provayderning boshqa IP manzillari\"ga yozing.")  # fmt: skip
            return
        task = asyncio.create_task(self._handle(message, addr))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _from_provider(self, address: str) -> bool:
        if address in self._servers:
            return True
        try:
            ip = ipaddress.IPv4Address(address)
        except ValueError:
            return False
        return any(ip in network for network in self._trusted)

    def _send(self, text: str | bytes, addr) -> None:
        if self._transport and not self._transport.is_closing():
            self._transport.sendto(text if isinstance(text, bytes) else text.encode(), addr)

    @property
    def _me(self) -> tuple[str, int]:
        """Where the provider can reach us: the address typed in, else the one it saw."""
        port = self._transport.get_extra_info("sockname")[1]
        if self.account.public_ip:
            return self.account.public_ip, port
        return self._outside or (local_ip(self._server_addr[0]), port)

    def _learn_outside(self, reply: Message) -> None:
        """A NAT router changes our address on the way out; the provider says what it saw
        (RFC 3581). Then the registration is sent again, so calls come to that address."""
        if self.account.public_ip:
            return
        via = reply.h("via")
        ip, port = self._me
        seen_ip = param(via, "received") or ip
        seen_port = param(via, "rport")
        seen = (seen_ip, int(seen_port) if seen_port.isdigit() else port)
        if seen != (ip, port):
            log.info("behind NAT: the provider reaches this phone at %s:%s", *seen)
            self._outside = seen
            self._moved = True

    def _request(self, method, uri, from_, to, call_id, cseq, routes=(), extra=(), body="") -> str:
        ip, port = self._me
        lines = [
            f"{method} {uri} SIP/2.0",
            f"Via: SIP/2.0/UDP {ip}:{port};branch=z9hG4bK{secrets.token_hex(6)};rport",
            "Max-Forwards: 70",
            *[f"Route: {r}" for r in routes],
            f"From: {from_}",
            f"To: {to}",
            f"Call-ID: {call_id}",
            f"CSeq: {cseq} {method}",
            f"Contact: <sip:{self.account.user}@{ip}:{port}>",
            "User-Agent: Aida",
            *extra,
            f"Content-Length: {len(body.encode())}",
        ]
        return "\r\n".join(lines) + "\r\n\r\n" + body

    def _respond(self, request: Message, code: int, to_tag="", body="", extra=()) -> str:
        ip, port = self._me
        to = request.h("to")
        if to_tag and "tag=" not in to:
            to += f";tag={to_tag}"
        lines = [
            f"SIP/2.0 {code} {REASONS.get(code, 'OK')}",
            *[f"Via: {v}" for v in request.all("via")],
            *[f"Record-Route: {r}" for r in request.all("record-route")],
            f"From: {request.h('from')}",
            f"To: {to}",
            f"Call-ID: {request.h('call-id')}",
            f"CSeq: {request.h('cseq')}",
            f"Contact: <sip:{self.account.user}@{ip}:{port}>",
            "User-Agent: Aida",
            *extra,
            f"Content-Length: {len(body.encode())}",
        ]
        return "\r\n".join(lines) + "\r\n\r\n" + body

    # -- registering

    async def run(self) -> None:
        """Until cancelled: register, keep registered, and say why when it can't."""
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(
                self.account.server, self.account.port, family=socket.AF_INET, type=socket.SOCK_DGRAM
            )
        except OSError:
            self.state, self.error = "failed", "Server manzili topilmadi."
            return
        self._servers = {i[4][0] for i in infos}
        self._server_addr = infos[0][4]
        if self._public_only and not all(is_global(a) for a in self._servers):
            self.state, self.error = "failed", "Ichki yoki shu kompyuterdagi manzilga ulab bo'lmaydi."
            return
        await loop.create_datagram_endpoint(lambda: self, local_addr=("0.0.0.0", 0))
        wait = 5
        try:
            while True:
                try:
                    expires = await self._register()
                    if self._moved:  # registered from behind NAT: again, with the outside address
                        self._moved = False
                        expires = await self._register()
                    self.state, self.error, wait = "registered", "", 5
                    due = loop.time() + max(20, min(expires * 0.5, 120))
                    while (left := due - loop.time()) > 0:
                        await asyncio.sleep(min(KEEPALIVE, left))
                        self._send(b"\r\n\r\n", self._server_addr)  # keeps a NAT router's way in open
                except SipError as exc:
                    self.state, self.error = "failed", str(exc)
                    await asyncio.sleep(wait)
                    wait = min(wait * 2, 120)
        finally:
            await self.stop()

    async def stop(self) -> None:
        if self._call:
            await self._call.hang_up()
        if self.state == "registered":
            try:
                await asyncio.wait_for(self._register(0), 2)
            except (SipError, TimeoutError):
                pass
        for task in list(self._tasks):
            task.cancel()
        if self._transport:
            self._transport.close()
        self.state = "off"

    async def _transaction(self, text: str, call_id: str, cseq: int, addr=None) -> Message:
        future = asyncio.get_running_loop().create_future()
        self._waiting[(call_id, cseq)] = future
        try:
            for wait in (0.5, 1, 2, 4):
                self._send(text, addr or self._server_addr)
                try:
                    reply = await asyncio.wait_for(asyncio.shield(future), wait)
                except TimeoutError:
                    continue
                if reply.status == 100:
                    future = asyncio.get_running_loop().create_future()
                    self._waiting[(call_id, cseq)] = future
                    continue
                return reply
            raise SipError("Server javob bermadi. Manzil, port yoki internetni tekshiring.")
        finally:
            self._waiting.pop((call_id, cseq), None)

    async def _register(self, expires: int = 300) -> int:
        account = self.account
        uri = f"sip:{account.server}"
        identity = f"<sip:{account.user}@{account.server}>"
        auth: list[str] = []
        for attempt in range(3):
            self._cseq += 1
            text = self._request(
                "REGISTER", uri, f"{identity};tag={self._tag}", identity, self._call_id, self._cseq,
                extra=[f"Expires: {expires}", *auth],
            )  # fmt: skip
            reply = await self._transaction(text, self._call_id, self._cseq)
            if reply.status in (401, 407) and attempt < 2:
                header = reply.h("www-authenticate" if reply.status == 401 else "proxy-authenticate")
                if not header:
                    raise SipError("Provayder parol so'radi, lekin usulini aytmadi.")
                name = "Authorization" if reply.status == 401 else "Proxy-Authorization"
                login = account.auth_user or account.user
                auth = [f"{name}: {digest(header, 'REGISTER', uri, login, account.password)}"]
                continue
            if reply.status == 200:
                if expires:
                    self._learn_outside(reply)
                granted = param(reply.h("contact"), "expires") or reply.h("expires")
                return int(granted) if granted.isdigit() and int(granted) else expires
            if reply.status in (401, 403, 407):
                raise SipError("Login yoki parol noto'g'ri (provayder rad etdi).")
            if reply.status == 404:
                raise SipError("Bunday SIP raqam provayderda topilmadi.")
            raise SipError(f"Provayder javobi: {reply.first[8:60]}")
        raise SipError("Login yoki parol noto'g'ri.")

    # -- calls

    async def _handle(self, message: Message, addr) -> None:
        match message.method:
            case "INVITE":
                await self._invite(message, addr)
            case "BYE":
                call = self._call
                self._send(self._respond(message, 200 if call and call.id == message.h("call-id") else 481), addr)
                if call and call.id == message.h("call-id"):
                    call._close()
            case "UPDATE" if (call := self._call) and call.id == message.h("call-id"):
                self._refresh(call, message, addr)
            case "CANCEL" | "OPTIONS" | "NOTIFY" | "INFO" | "UPDATE" | "MESSAGE":
                self._send(self._respond(message, 200), addr)
            case "ACK":
                pass
            case _:
                self._send(self._respond(message, 200), addr)

    def _finish(self, call: Call) -> None:
        if self._call is call:
            self._call = None

    async def _bye(self, call: Call) -> None:
        """Tell the provider the call is over, with the password if it asks for one."""
        auth: list[str] = []
        for _ in range(2):
            call._cseq += 1
            text = self._request(
                "BYE", call._target, call._from, call._to, call.id, call._cseq, call._routes, extra=auth
            )
            try:
                reply = await asyncio.wait_for(self._transaction(text, call.id, call._cseq, call.addr), 4)
            except (SipError, TimeoutError):
                return
            header = reply.h("www-authenticate" if reply.status == 401 else "proxy-authenticate")
            if reply.status not in (401, 407) or auth or not header:
                return
            name = "Authorization" if reply.status == 401 else "Proxy-Authorization"
            login = self.account.auth_user or self.account.user
            try:
                auth = [f"{name}: {digest(header, 'BYE', call._target, login, self.account.password)}"]
            except SipError:
                return

    def _sdp(self, call: Call, addr) -> str:
        mine = self.account.public_ip or (self._outside or (local_ip(addr[0]), 0))[0]
        payload = call.rtp.payload
        return "\r\n".join(
            ["v=0", f"o=aida 0 0 IN IP4 {mine}", "s=Aida", f"c=IN IP4 {mine}", "t=0 0",
             f"m=audio {call.rtp.port} RTP/AVP {payload}", f"a=rtpmap:{payload} {CODECS[payload]}/8000",
             "a=ptime:20", "a=sendrecv", ""]
        )  # fmt: skip

    def _refresh(self, call: Call, message: Message, addr) -> None:
        """A re-INVITE or UPDATE during the call: a session-timer refresh, or the
        provider moving its audio. Answered with the same audio as before."""
        if message.body.strip():
            try:
                ip, port, offered = parse_sdp(message.body)
            except (SipError, ValueError):
                self._send(self._respond(message, 488), addr)
                return
            if offered and call.rtp.payload not in offered:
                self._send(self._respond(message, 488), addr)
                return
            if ip != "0.0.0.0" and not (self._public_only and not is_global(ip)):  # 0.0.0.0: on hold
                call.rtp.move(ip, port)
        body = self._sdp(call, addr)
        self._send(self._respond(message, 200, body=body, extra=["Content-Type: application/sdp"]), addr)

    async def _invite(self, message: Message, addr) -> None:
        if (call := self._call) and call.id == message.h("call-id"):
            if message.h("cseq") == call._invite_cseq:
                self._send(call._reply, addr)  # the provider asking again
            else:
                self._refresh(call, message, addr)
            return
        self._send(self._respond(message, 100), addr)
        if self._call:
            self._send(self._respond(message, 486, secrets.token_hex(4)), addr)
            return
        try:
            ip, port, offered = parse_sdp(message.body)
        except (SipError, ValueError):
            self._send(self._respond(message, 488, secrets.token_hex(4)), addr)
            return
        payload = next((p for p in CODECS if p in offered), None)
        if payload is None or (self._public_only and not is_global(ip)):
            self.note = "Provayder PCMU/PCMA ovoz turini taklif qilmadi." if payload is None else "Ovoz manzili ruxsat etilmagan."
            self._send(self._respond(message, 488, secrets.token_hex(4)), addr)
            return
        if reason := self._accept():
            self.note = reason
            self._send(self._respond(message, 503, secrets.token_hex(4)), addr)
            return
        try:
            tag = secrets.token_hex(4)
            holder: list[Call] = []
            rtp = await Rtp.open(payload, ip, port, lambda audio: holder and holder[0].on_audio(audio), self._rtp_ports)
        except SipError as exc:
            self.note = str(exc)
            self._send(self._respond(message, 503, secrets.token_hex(4)), addr)
            return
        call = Call(self, message, addr, rtp, tag)
        holder.append(call)
        call._reply = self._respond(message, 200, tag, self._sdp(call, addr), ["Content-Type: application/sdp"])
        self._call = call
        self.calls_taken += 1
        self._send(self._respond(message, 180, tag), addr)
        self._send(call._reply, addr)
        task = asyncio.create_task(self._run_call(call))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run_call(self, call: Call) -> None:
        try:
            await self._on_call(call)
        except Exception:
            log.exception("the call could not be handled")
        finally:
            await call.hang_up()
