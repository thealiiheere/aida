import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.config import Settings
from studio.auth import TRIES, Users
from studio.database import DbError
from studio.server import create_app
from studio.spaces import UserConfig, check_link
from tests.test_studio import Telegram, make_config

HERE = {"host": "localhost", "origin": "http://localhost"}
PASSWORD = "long-enough-1"


def browser(app):
    return TestClient(app, base_url="http://localhost", follow_redirects=False)


def sign_in(c, login, password=PASSWORD):
    return c.post("/login", data={"login": login, "password": password}, headers=HERE)


def test_the_first_visitor_makes_the_chief_admin_once(tmp_path):
    app = create_app(make_config(tmp_path), Telegram())
    with browser(app) as c:
        assert c.get("/").headers["location"] == "setup"
        given = {"login": "Boss", "password": PASSWORD, "again": "different-1"}
        assert c.post("/setup", data=given, headers=HERE).status_code == 400
        made = c.post("/setup", data=given | {"again": PASSWORD}, headers=HERE)
        assert made.status_code == 303 and "HttpOnly" in made.headers["set-cookie"]
        assert c.get("/api/me").json()["login"] == "boss"
        c.cookies.clear()
        assert c.post("/setup", data=given | {"again": PASSWORD}, headers=HERE).status_code == 403
        assert c.get("/").headers["location"] == "login"
        assert c.get("/api/requests").status_code == 401
        assert c.get("/logo.png").status_code == 200


def test_a_user_cannot_reach_the_admins_parts(tmp_path):
    store = Settings(
        _env_file=None, database_url=f"sqlite:///{(tmp_path / 'store.db').as_posix()}",
        chat_database=tmp_path / "chat.db",
    )
    telegram = Telegram()
    telegram.configured = telegram.can_message_customers = True
    app = create_app(make_config(tmp_path), telegram, store_settings=store)
    app.state.users.add("boss", PASSWORD, "admin")
    with browser(app) as boss, browser(app) as ali:
        sign_in(boss, "boss")
        made = boss.post("/api/users", json={"login": "ali", "password": PASSWORD}, headers=HERE)
        assert "hash" not in made.text and PASSWORD not in made.text
        assert sign_in(ali, "ali").status_code == 303
        assert ali.get("/api/requests").status_code == 200
        assert ali.get("/api/store").status_code == 200
        for path in ("/api/users", "/api/store/chats/1", "/api/store/calls/x"):
            assert ali.get(path).status_code == 403
        assert ali.post("/api/users", json={}, headers=HERE).status_code == 403
        # Switched off, and the session already open stops working.
        boss.post("/api/users/ali", json={"active": False}, headers=HERE)
        assert ali.get("/api/requests").status_code == 401
        assert sign_in(ali, "ali").status_code == 401
        mine = boss.post("/api/users/boss", json={"remove": True}, headers=HERE)
        assert mine.status_code == 400


def test_the_socket_needs_a_session(tmp_path):
    app = create_app(make_config(tmp_path), Telegram())
    app.state.users.add("boss", PASSWORD, "admin")
    with browser(app) as c:
        with pytest.raises(WebSocketDisconnect), c.websocket_connect("/ws", headers=HERE):
            pass


def test_guessing_is_slowed_for_that_login_and_address_only(tmp_path):
    users = Users(tmp_path / "u.db")
    users.add("boss", PASSWORD, "admin")
    for _ in range(TRIES):
        with pytest.raises(ValueError, match="noto'g'ri"):
            users.sign_in("boss", "wrong-password", "1.1.1.1")
    with pytest.raises(ValueError, match="urinish"):
        users.sign_in("boss", PASSWORD, "1.1.1.1")
    assert users.who(users.sign_in("boss", PASSWORD, "2.2.2.2"))["role"] == "admin"


def test_each_user_has_a_database_and_requests_of_their_own(tmp_path, monkeypatch):
    shop = tmp_path / "admins.db"
    with closing(sqlite3.connect(shop)) as db, db:
        db.execute("CREATE TABLE secret (x TEXT)")
    # Stands for a database server on the internet.
    monkeypatch.setattr("studio.server.check_link", lambda link: None)
    monkeypatch.setattr("studio.spaces.check_link", lambda link: None)
    mine = tmp_path / "alis.db"
    with closing(sqlite3.connect(mine)) as db, db:
        db.execute("CREATE TABLE goods (x TEXT)")
    app = create_app(make_config(tmp_path), Telegram())
    for login, role in (("boss", "admin"), ("ali", "user"), ("vali", "user")):
        app.state.users.add(login, PASSWORD, role)
    with browser(app) as boss, browser(app) as ali, browser(app) as vali:
        for c, login in ((boss, "boss"), (ali, "ali"), (vali, "vali")):
            sign_in(c, login)
        boss.post("/api/database", json={"url": str(shop)}, headers=HERE)
        assert ali.get("/api/database").json()["connected"] is False
        connected = ali.post("/api/database", json={"url": str(mine)}, headers=HERE).json()
        assert [t["table"] for t in connected["schema"]] == ["goods"]
        assert vali.get("/api/database").json()["connected"] is False
        assert boss.get("/api/database").json()["schema"][0]["table"] == "secret"
        assert app.state.studio.config.get("db_url") == str(shop)
        # Removed and made again, the account starts empty.
        boss.post("/api/users/ali", json={"remove": True}, headers=HERE)
        assert not (tmp_path / "data" / "users" / "ali").exists()


@pytest.mark.parametrize(
    "link",
    [
        "C:/aida/studio/data/studio.db",
        "sqlite:///C:/aida/aida.db",
        "postgresql://u:p@localhost/db",
        "postgresql://u:p@10.0.0.5/db",
        "postgresql://u:p@internal.example/db",
        "postgresql://u:p@db.example/db?host=127.0.0.1",
        "postgresql://u:p@db.example/db?passfile=/etc/passwd",
        "postgresql:///db",
    ],
)
def test_a_user_cannot_point_at_this_computer(link):
    def resolve(host, port):
        address = {"localhost": "127.0.0.1", "10.0.0.5": "10.0.0.5",
                   "internal.example": "192.168.1.2"}.get(host, "8.8.8.8")  # fmt: skip
        return [(0, 0, 0, "", (address, port))]

    with pytest.raises(DbError):
        check_link(link, resolve)
    check_link("postgresql://u:p@db.example:5432/db?sslmode=require", resolve)


def test_each_user_has_ai_settings_of_their_own(tmp_path):
    config = make_config(tmp_path)
    app = create_app(config, Telegram())
    app.state.users.add("boss", PASSWORD, "admin")
    app.state.users.add("ali", PASSWORD, "user")
    config.update({"instructions": "admin only text"})
    with browser(app) as boss, browser(app) as ali:
        sign_in(boss, "boss")
        sign_in(ali, "ali")
        seen = ali.get("/api/settings").json()
        assert seen["instructions"] == "" and not any(seen["keys"].values())
        chosen = {"language": "ru", "brain": "openai", "openai_api_key": "sk-ali-own"}
        saved = ali.post("/api/settings", json=chosen, headers=HERE)
        assert saved.json()["language"] == "ru" and saved.json()["keys"]["openai_api_key"]
        assert "sk-ali-own" not in saved.text
        theirs = boss.get("/api/settings").json()
        assert theirs["language"] == "uz" and theirs["instructions"] == "admin only text"
        assert config.key("openai_api_key") != "sk-ali-own"
        for refused in ({"gemini_model": "x"}, {"telegram_link": False}, {"bot_tables": ["a"]}):
            assert ali.post("/api/settings", json=refused, headers=HERE).status_code == 400
        space = UserConfig(config, tmp_path / "data" / "users" / "ali")
        assert space.settings().llm_provider == "openai"
        assert space.settings().openai_api_key.get_secret_value() == "sk-ali-own"
        # The admin's Gemini key is not lent to a user who hasn't entered one.
        assert space.settings().gemini_api_key is None and space.key("gemini_api_key") == ""


def test_a_user_without_a_key_gets_no_answer(tmp_path):
    asked = []
    config = make_config(tmp_path)
    app = create_app(config, Telegram(), lambda settings, patient: asked.append(1))
    app.state.users.add("ali", PASSWORD, "user")
    with browser(app) as ali:
        sign_in(ali, "ali")
        with ali.websocket_connect("ws://localhost/ws", headers=HERE) as ws:
            ws.send_json({"type": "text", "text": "salom"})
            error = ws.receive_json()
            assert error["type"] == "error" and "API kalit" in error["text"]
            assert ws.receive_json()["type"] == "turn_end"
            ws.send_json({"type": "live_start"})
            assert "API kalit" in ws.receive_json()["text"]
    assert not asked
