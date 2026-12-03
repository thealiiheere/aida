import asyncio
import hashlib
import hmac
import json
import sqlite3
import time
from contextlib import closing
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from agent.llm import LlmError, Reply
from app.telegram import Delivery
from studio.config import Config
from studio.miniapp import PER_MINUTE, SORRY, CustomerTools, Visit, create_app, telegram_user

TOKEN = "1:test"


def signed(token=TOKEN, age=0, user_id=7):
    fields = {
        "auth_date": str(int(time.time()) - age),
        "user": json.dumps({"id": user_id, "username": "ali"}),
    }
    checked = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, checked.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


class Telegram:
    def __init__(self):
        self.sent = []

    def send_admin(self, html, document=None):
        self.sent.append(html)
        return Delivery(True, "telegram", html)


def test_only_telegrams_recent_signature_is_accepted():
    assert telegram_user(signed(), TOKEN)["id"] == 7
    assert telegram_user(signed("2:other"), TOKEN) is None
    assert telegram_user(signed(age=2 * 86400), TOKEN) is None
    assert telegram_user(signed().replace("ali", "bob"), TOKEN) is None
    for junk in ("", "hash=x", "user=1&hash=%D1%84"):
        assert telegram_user(junk, TOKEN) is None


def test_customers_cannot_write_or_see_other_tables(tmp_path):
    path = tmp_path / "shop.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE books (title TEXT)")
        db.execute("CREATE TABLE clients (phone TEXT)")
    Config(tmp_path).update({"db_url": str(path), "db_write": True, "bot_tables": ["books"]})
    telegram = Telegram()
    visit = Visit(tmp_path, telegram)

    async def emit(message):
        pass

    async def scenario():
        tools = CustomerTools(visit, emit, {"id": 7, "username": "ali"})
        names = {t["name"] for t in tools.definitions}
        assert names == {"create_request", "database_schema", "database_query"}
        assert not (await tools.run("database_change", {"action": "delete", "table": "books"}))["ok"]
        schema = await tools.run("database_schema", {})
        assert [t["table"] for t in schema["data"]] == ["books"]
        assert (await tools.run("database_schema", {"table": "clients"}))["data"] == []
        assert not (await tools.run("database_query", {"sql": "SELECT * FROM clients"}))["ok"]
        wanted = {"customer_name": "Ali", "phone": "+998901112233", "items": "kitob"}
        assert (await tools.run("create_request", wanted))["ok"]

    asyncio.run(scenario())
    visit.close()
    assert "@ali" in telegram.sent[0]


def llm_saying(text):
    class Llm:
        async def reply(self, *args, **kwargs):
            if text is None:
                raise LlmError("HTTP 400: your credit balance is too low")
            return Reply([{"type": "text", "text": text}], "end_turn")

        async def close(self):
            pass

    return lambda settings, patient: Llm()


def test_a_stranger_is_turned_away(tmp_path):
    app = create_app(TOKEN, Telegram(), tmp_path, llm_saying("hi"))
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"initData": signed("2:other")})
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
        assert closed.value.code == 4001
        for path in ("/api/settings", "/api/database", "/api/requests", "/docs", "/openapi.json"):
            assert client.get(path).status_code == 404


def test_a_customer_chats_up_to_the_limit(tmp_path):
    app = create_app(TOKEN, Telegram(), tmp_path, llm_saying("Salom"))
    Config(tmp_path).update({"gemini_api_key": "k"})
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_json({"initData": signed()})
        assert ws.receive_json()["type"] == "ready"
        for _ in range(PER_MINUTE):
            ws.send_json({"type": "text", "text": "salom"})
            assert ws.receive_json()["text"] == "Salom"
            assert ws.receive_json()["type"] == "turn_end"
        ws.send_json({"type": "text", "text": "salom"})
        assert "Juda ko'p" in ws.receive_json()["text"]


def test_customers_are_not_told_about_our_accounts(tmp_path):
    app = create_app(TOKEN, Telegram(), tmp_path, llm_saying(None))
    Config(tmp_path).update({"gemini_api_key": "k"})
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_json({"initData": signed()})
        ws.receive_json()
        ws.send_json({"type": "text", "text": "salom"})
        assert ws.receive_json() == {"type": "error", "text": SORRY}
