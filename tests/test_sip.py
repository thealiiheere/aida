"""The SIP phone against a pretend provider on this computer, and the dashboard's SIP routes."""

import asyncio
import hashlib
import socket
import struct

from fastapi.testclient import TestClient

from studio.config import Config
from studio.phone import SipStore, resolves_publicly
from studio.server import create_app
from studio.sip import Account, SipClient, alaw_to_mulaw, mulaw_to_alaw, parse, parse_sdp
from tests.test_studio import HOST, Telegram, make_config

REALM, NONCE = "provider", "abc123"


class Provider(asyncio.DatagramProtocol):
    """Takes a registration with a digest login, and can ring the registered phone."""

    def __init__(self, password="secret", nat=None, challenge_bye=False):
        self.password = password
        self.nat = nat  # (ip, port) to report the phone was seen from, as a NAT router would make it
        self.challenge_bye = challenge_bye
        self.phone = None
        self.sent = []  # what the phone answered during a call
        self.registrations = 0
        self.refused = 0
        self.contacts = []  # each accepted registration's Contact

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        message = parse(data)
        if message is None:
            return
        if not message.is_request:
            self.sent.append(message)
            return
        if message.method == "REGISTER":
            self.phone = addr
            auth = message.h("authorization")
            if not auth:
                self.reply(message, addr, 401, [f'WWW-Authenticate: Digest realm="{REALM}", nonce="{NONCE}"'])
                return
            ha1 = hashlib.md5(f"100:{REALM}:{self.password}".encode()).hexdigest()
            ha2 = hashlib.md5(b"REGISTER:sip:127.0.0.1").hexdigest()
            expected = hashlib.md5(f"{ha1}:{NONCE}:{ha2}".encode()).hexdigest()
            if expected in auth:
                self.registrations += 1
                self.contacts.append(message.h("contact"))
                via = message.h("via") + (f";received={self.nat[0]};rport={self.nat[1]}" if self.nat else "")
                self.reply(message, addr, 200, ["Contact: <sip:100@x>;expires=300"], via=via)
            else:
                self.refused += 1
                self.reply(message, addr, 401, [f'WWW-Authenticate: Digest realm="{REALM}", nonce="{NONCE}"'])
        elif message.method == "BYE":
            self.sent.append(message)
            if self.challenge_bye and not message.h("authorization"):
                self.reply(message, addr, 401, [f'WWW-Authenticate: Digest realm="{REALM}", nonce="{NONCE}"'])
            else:
                self.reply(message, addr, 200, [])

    def reply(self, message, addr, code, extra, via=None):
        vias = [via] if via else message.all("via")
        lines = [f"SIP/2.0 {code} X", *[f"Via: {v}" for v in vias], f"From: {message.h('from')}",
                 f"To: {message.h('to')}", f"Call-ID: {message.h('call-id')}", f"CSeq: {message.h('cseq')}", *extra,
                 "Content-Length: 0", "", ""]  # fmt: skip
        self.transport.sendto("\r\n".join(lines).encode(), addr)

    def ring(self, rtp_port, payloads="0 8 101", cseq=1, to_tag=""):
        sdp = f"v=0\r\no=p 1 1 IN IP4 127.0.0.1\r\ns=-\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio {rtp_port} RTP/AVP {payloads}\r\n"
        text = "\r\n".join(
            ["INVITE sip:100@127.0.0.1 SIP/2.0", f"Via: SIP/2.0/UDP 127.0.0.1:5060;branch=z9hG4bKinv{cseq}",
             "From: <sip:998901234567@127.0.0.1>;tag=caller", f"To: <sip:100@127.0.0.1>{to_tag}", "Call-ID: call-1@p",
             f"CSeq: {cseq} INVITE", "Contact: <sip:998901234567@127.0.0.1:5060>", "Content-Type: application/sdp",
             f"Content-Length: {len(sdp)}", "", sdp]
        )  # fmt: skip
        self.transport.sendto(text.encode(), self.phone)

    def bye(self):
        text = "\r\n".join(
            ["BYE sip:100@127.0.0.1 SIP/2.0", "Via: SIP/2.0/UDP 127.0.0.1:5060;branch=z9hG4bKbye1",
             "From: <sip:998901234567@127.0.0.1>;tag=caller", "To: <sip:100@127.0.0.1>;tag=x", "Call-ID: call-1@p",
             "CSeq: 2 BYE", "Content-Length: 0", "", ""]
        )  # fmt: skip
        self.transport.sendto(text.encode(), self.phone)


async def until(check, seconds=5):
    async with asyncio.timeout(seconds):
        while not check():
            await asyncio.sleep(0.02)


async def start(password="secret", accept=lambda: None, on_call=None, provider=None, **account):
    loop = asyncio.get_running_loop()
    provider = provider or Provider(password)
    transport, _ = await loop.create_datagram_endpoint(lambda: provider, local_addr=("127.0.0.1", 0))
    port = transport.get_extra_info("sockname")[1]
    calls = []

    async def default(call):
        calls.append(call)
        await call.ended.wait()

    client = SipClient(
        Account("127.0.0.1", port, "100", account.pop("secret", "secret")), accept, on_call or default,
        rtp_ports=range(41000, 41060),
    )  # fmt: skip
    return provider, transport, client, asyncio.create_task(client.run()), calls


def test_an_account_registers_with_the_providers_digest_login():
    async def run():
        provider, transport, client, task, _ = await start()
        await until(lambda: client.state == "registered")
        assert provider.registrations == 1 and client.error == ""
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert client.state == "off"
        transport.close()

    asyncio.run(run())


def test_a_wrong_password_is_reported_in_words():
    async def run():
        provider, transport, client, task, _ = await start(secret="wrong")
        await until(lambda: client.state == "failed")
        assert "parol" in client.error and provider.registrations == 0 and provider.refused >= 1
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        transport.close()

    asyncio.run(run())


def test_a_server_that_never_answers_is_reported():
    async def run():
        quiet = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        quiet.bind(("127.0.0.1", 0))
        client = SipClient(Account("127.0.0.1", quiet.getsockname()[1], "100", "x"), lambda: None, None)
        task = asyncio.create_task(client.run())
        await until(lambda: client.state == "failed", 15)
        assert "javob bermadi" in client.error
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        quiet.close()

    asyncio.run(run())


def test_a_call_is_answered_carries_sound_both_ways_and_ends_on_bye():
    async def run():
        provider, transport, client, task, calls = await start()
        await until(lambda: client.state == "registered")
        # The provider's side of the call's sound.
        heard = []

        class Media(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                heard.append(data)

        loop = asyncio.get_running_loop()
        media, _ = await loop.create_datagram_endpoint(Media, local_addr=("127.0.0.1", 0))
        media_port = media.get_extra_info("sockname")[1]
        provider.ring(media_port)
        await until(lambda: calls)
        codes = [m.status for m in provider.sent]
        assert codes[:3] == [100, 180, 200]
        answer = next(m for m in provider.sent if m.status == 200)
        _, port, payloads = parse_sdp(answer.body)
        assert payloads == [0]  # the first codec on offer that Aida speaks: PCMU
        call = calls[0]
        assert call.number == "998901234567"
        # Provider -> Aida
        got = []
        call.on_audio = got.append
        audio = bytes(range(160))
        media.sendto(struct.pack("!BBHII", 0x80, 0, 1, 160, 7) + audio, ("127.0.0.1", port))
        await until(lambda: got)
        assert got == [audio]
        # Aida -> provider
        call.rtp.send(b"\x7f" * 160)
        await until(lambda: heard)
        assert heard[0][0] >> 6 == 2 and heard[0][1] & 0x7F == 0 and heard[0][12:] == b"\x7f" * 160
        provider.bye()
        await until(lambda: call.ended.is_set())
        await until(lambda: client._call is None)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        media.close()
        transport.close()

    asyncio.run(run())


def test_a_call_is_refused_when_busy_or_when_the_account_cannot_take_it():
    async def run():
        provider, transport, client, task, calls = await start(accept=lambda: "Gemini kaliti kiritilmagan.")
        await until(lambda: client.state == "registered")
        provider.ring(40000)
        await until(lambda: any(m.status == 503 for m in provider.sent))
        assert not calls and client.note == "Gemini kaliti kiritilmagan."
        provider.sent.clear()
        client._accept = lambda: None
        provider.ring(40000, payloads="18 101")  # only G.729 on offer
        await until(lambda: any(m.status == 488 for m in provider.sent))
        assert not calls
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        transport.close()

    asyncio.run(run())


def test_alaw_audio_is_converted_without_much_change():
    from voice.audio import mulaw_to_pcm

    original = bytes(range(0, 256, 3))
    for a, b in zip(mulaw_to_pcm(original), mulaw_to_pcm(alaw_to_mulaw(mulaw_to_alaw(original))), strict=True):
        assert abs(a - b) <= max(64, abs(a) // 12)


def test_the_settings_are_checked_and_the_password_is_never_given_back(tmp_path):
    store = SipStore(tmp_path)
    store.update({"server": "SIP.Example.uz", "user": "998712345678", "password": "pw", "port": 5061, "enabled": True})
    public = store.public()
    assert public["server"] == "sip.example.uz" and public["has_password"] and "password" not in public
    store.update({"password": ""})  # an empty box changes nothing
    assert store.get()["password"] == "pw"
    for bad in ({"server": "a b/c"}, {"port": 0}, {"port": "5060"}, {"user": "x y"}, {"public_ip": "999.1.1.1"}, {"nope": 1}):
        try:
            store.update(bad)
        except ValueError:
            continue
        raise AssertionError(bad)
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    try:
        SipStore(fresh).update({"enabled": True})
    except ValueError as exc:
        assert "server" in str(exc)
    else:
        raise AssertionError("switched on with nothing filled in")


def test_a_provider_must_be_out_on_the_internet_for_ordinary_users():
    inside = lambda host, port, **kw: [(2, 2, 17, "", ("10.0.0.5", port))]
    outside = lambda host, port, **kw: [(2, 2, 17, "", ("8.8.8.8", port))]
    assert not resolves_publicly("sip.example.uz", 5060, inside)
    assert resolves_publicly("sip.example.uz", 5060, outside)
    assert not resolves_publicly("x", 5060, lambda *a, **k: (_ for _ in ()).throw(OSError()))


def test_the_sip_tab_is_for_everyone_and_each_keeps_their_own(tmp_path):
    app = create_app(make_config(tmp_path), Telegram(), auth=False)
    with TestClient(app, base_url="http://localhost") as c:
        empty = c.get("/api/sip").json()
        assert empty["enabled"] is False and empty["status"]["state"] == "off" and empty["calls"] == []
        bad = c.post("/api/sip", json={"enabled": True}, headers=HOST)
        assert bad.status_code == 400 and "server" in bad.json()["detail"]
        saved = c.post(
            "/api/sip", json={"server": "127.0.0.1", "port": 5099, "user": "100", "password": "pw"}, headers=HOST
        ).json()
        assert saved["server"] == "127.0.0.1" and saved["has_password"] and "password" not in saved
        assert c.get("/api/sip").json()["port"] == 5099
    assert "pw" in (app.state.studio.config.folder / "sip.json").read_text()  # kept on this computer only


def test_each_account_has_its_own_number_and_a_user_cannot_aim_at_this_computer(tmp_path):
    from tests.test_auth import HERE, PASSWORD, browser, sign_in

    app = create_app(make_config(tmp_path), Telegram())
    app.state.users.add("boss", PASSWORD, "admin")
    app.state.users.add("ali", PASSWORD, "user")
    mine = {"server": "sip.boss.uz", "port": 5060, "user": "100", "password": "bosspw"}
    with browser(app) as boss, browser(app) as ali:
        sign_in(boss, "boss")
        sign_in(ali, "ali")
        assert boss.post("/api/sip", json=mine, headers=HERE).status_code == 200
        # Ali sees an empty page, not the admin's number.
        assert ali.get("/api/sip").json()["server"] == ""
        # Ali's number must be a server out on the internet, not one on this network.
        local = {"enabled": True, "server": "127.0.0.1", "user": "7", "password": "x"}
        refused = ali.post("/api/sip", json=local, headers=HERE)
        assert refused.status_code == 400 and "ichki" in refused.json()["detail"]
        assert ali.get("/api/sip").json()["enabled"] is False
        ali.post("/api/sip", json={"server": "sip.ali.uz", "user": "7", "password": "alipw"}, headers=HERE)
        assert boss.get("/api/sip").json()["server"] == "sip.boss.uz"
        assert "bosspw" not in ali.get("/api/sip").text + boss.get("/api/sip").text
    assert (tmp_path / "data" / "users" / "ali" / "sip.json").exists()


def test_a_call_is_talked_through_the_accounts_ai_and_logged(tmp_path, monkeypatch):
    import base64

    from studio import phone
    from studio.server import Studio

    heard = []

    class Live:
        """Hears the caller, and answers with half a second of sound."""

        def __init__(self, config, tools, brain, emit):
            self.emit = emit

        async def run(self):
            await self.emit({"type": "partial", "role": "user", "text": "Salom"})
            await self.emit({"type": "partial", "role": "aida", "text": "Assalomu alaykum"})
            await self.emit({"type": "audio", "data": base64.b64encode(b"\x10\x00" * 12000).decode(), "rate": 24000})
            await asyncio.sleep(30)

        async def hear(self, data):
            heard.append(data)

    monkeypatch.setattr(phone, "LiveSession", Live)

    class Rtp:
        def __init__(self):
            self.frames = []

        def send(self, frame):
            self.frames.append(frame)

    class Call:
        number = "998901234567"

        def __init__(self):
            self.rtp, self.ended, self.on_audio = Rtp(), asyncio.Event(), None

    async def run():
        space = Studio(make_config(tmp_path), Telegram())
        call = Call()
        job = asyncio.create_task(phone.answer(space, call))
        await asyncio.sleep(0.1)
        call.on_audio(b"\xff" * 160)  # the caller's 20 ms
        await asyncio.sleep(0.5)
        call.ended.set()
        await asyncio.wait_for(job, 5)
        return space, call

    space, call = asyncio.run(run())
    assert len(heard) == 1 and len(base64.b64decode(heard[0])) == 640  # 20 ms at 16 kHz
    assert len(call.rtp.frames) >= 20 and all(len(f) == 160 for f in call.rtp.frames)
    assert any(f != b"\xff" * 160 for f in call.rtp.frames)  # Aida's voice, not only quiet
    (entry,) = space.sip.calls()
    assert entry["number"] == "998901234567" and "Mijoz: Salom" in entry["text"] and "Aida: Assalomu" in entry["text"]


def test_on_the_phone_aida_cannot_propose_database_changes(tmp_path):
    from studio.phone import PhoneTools
    from studio.server import Studio

    space = Studio(make_config(tmp_path), Telegram())
    names = [t["name"] for t in PhoneTools(space, None).definitions]
    assert "create_request" in names and "database_change" not in names


def test_behind_nat_the_phone_registers_again_with_the_address_the_provider_saw():
    async def run():
        provider, transport, client, task, _ = await start(provider=Provider(nat=("127.0.0.1", 6000)))
        await until(lambda: client.state == "registered")
        # The first registration named this computer's own port; the second, the one seen outside.
        assert provider.registrations == 2 and "127.0.0.1:6000" in provider.contacts[-1]
        assert ":6000" not in provider.contacts[0]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        transport.close()

    asyncio.run(run())


def test_when_aida_ends_the_call_the_provider_is_told_even_if_it_asks_for_the_password():
    async def run():
        async def aida_finishes(call):
            call.ended.set()  # as the live session does when it stops by itself

        provider, transport, client, task, _ = await start(
            provider=Provider(challenge_bye=True), on_call=aida_finishes
        )
        await until(lambda: client.state == "registered")
        provider.ring(40000)
        await until(lambda: sum(1 for m in provider.sent if m.is_request and m.method == "BYE") == 2)
        byes = [m for m in provider.sent if m.is_request and m.method == "BYE"]
        assert not byes[0].h("authorization") and 'uri="sip:998901234567@127.0.0.1:5060"' in byes[1].h("authorization")
        await until(lambda: client._call is None)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        transport.close()

    asyncio.run(run())


def test_a_re_invite_during_the_call_is_answered_and_moves_the_sound():
    async def run():
        provider, transport, client, task, calls = await start()
        await until(lambda: client.state == "registered")
        provider.ring(41500)
        await until(lambda: calls)
        provider.sent.clear()
        provider.ring(41502, payloads="0", cseq=2, to_tag=";tag=x")  # a session refresh, sound elsewhere
        await until(lambda: any(m.status == 200 for m in provider.sent))
        answer = next(m for m in provider.sent if m.status == 200)
        assert answer.h("cseq") == "2 INVITE" and parse_sdp(answer.body)[2] == [0]
        assert calls[0].rtp._remote == ("127.0.0.1", 41502)
        provider.sent.clear()
        provider.ring(41502, payloads="18", cseq=3, to_tag=";tag=x")  # a codec the call isn't using
        await until(lambda: any(m.status == 488 for m in provider.sent))
        assert client._call is calls[0]  # the call goes on as it was
        provider.bye()
        await until(lambda: client._call is None)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        transport.close()

    asyncio.run(run())


def test_calls_are_taken_only_from_the_provider_and_the_addresses_given_for_it():
    ordinary = SipClient(Account("x", 5060, "1", "p", extra_ips="185.8.212.7, 10.0.0.0/24"), lambda: None, None,
                         public_only=True)  # fmt: skip
    ordinary._servers = {"185.8.212.1"}
    assert ordinary._from_provider("185.8.212.1") and ordinary._from_provider("185.8.212.7")
    assert not ordinary._from_provider("185.8.212.8")
    assert not ordinary._from_provider("10.0.0.5")  # an inside address only counts for the admin
    admin = SipClient(Account("x", 5060, "1", "p", extra_ips="10.0.0.0/24"), lambda: None, None)
    assert admin._from_provider("10.0.0.5")


def test_the_providers_other_addresses_are_checked(tmp_path):
    store = SipStore(tmp_path)
    store.update({"extra_ips": "203.0.113.7,  198.51.100.0/24"})
    assert store.public()["extra_ips"] == "203.0.113.7, 198.51.100.0/24"
    for bad in ("1.2.3", "0.0.0.0/0", "10.0.0.0/8", " ".join(f"203.0.113.{i}" for i in range(21))):
        try:
            store.update({"extra_ips": bad})
        except ValueError:
            continue
        raise AssertionError(bad)


def test_a_sha256_login_is_answered():
    from studio.sip import digest

    challenge = 'Digest realm="r", nonce="n", algorithm=SHA-256'
    ha1 = hashlib.sha256(b"100:r:pw").hexdigest()
    ha2 = hashlib.sha256(b"REGISTER:sip:x").hexdigest()
    answer = digest(challenge, "REGISTER", "sip:x", "100", "pw")
    assert hashlib.sha256(f"{ha1}:n:{ha2}".encode()).hexdigest() in answer and "algorithm=SHA-256" in answer


def test_the_sound_ports_can_be_set_to_match_a_firewall():
    from studio.phone import port_range

    assert port_range("40000-40099") == range(40000, 40100)
    assert port_range("") is None and port_range("80-90") is None and port_range("nonsense") is None
