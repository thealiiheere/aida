from fastapi.testclient import TestClient

from app.telegram import Delivery
from studio.config import Config
from studio.hosted import Gate, first_admin, seed_settings
from studio.miniapp import create_app as create_miniapp
from studio.server import create_app as create_studio
from voice.config import VoiceSettings

PASSWORD = "correct-horse-battery"
ORIGIN = {"origin": "https://aida.example"}


class Telegram:
    def send_admin(self, html, document=None):
        return Delivery(True, "telegram", html)

    def close(self):
        pass


def make(tmp_path, password=PASSWORD):
    config = Config(tmp_path, VoiceSettings(_env_file=None))
    public = create_miniapp("1:test", Telegram(), tmp_path)
    studio = create_studio(config, Telegram(), allow_setup=False)
    first_admin(studio.state.users, "boss", password)
    return Gate(public, studio)


def client(app):
    return TestClient(app, base_url="https://aida.example", follow_redirects=False)


def test_the_server_dashboard_needs_a_login(tmp_path):
    with client(make(tmp_path)) as c:
        assert c.get("/healthz").text == "ok"
        assert "telegram-web-app" in c.get("/").text
        assert c.get("/admin/").headers["location"] == "login"
        assert c.get("/admin/api/settings").status_code == 401
        assert c.get("/admin/setup").headers["location"] == "login"
        stolen = {"login": "me", "password": PASSWORD, "again": PASSWORD}
        assert c.post("/admin/setup", data=stolen, headers=ORIGIN).status_code == 403

        entered = c.post("/admin/login", data={"login": "boss", "password": PASSWORD}, headers=ORIGIN)
        assert entered.status_code == 303 and "Secure" in entered.headers["set-cookie"]
        cookie = entered.headers["set-cookie"].split(";")[0]
        assert c.get("/admin/api/settings", headers={"cookie": cookie}).status_code == 200
        evil = {"origin": "https://evil.example", "cookie": cookie}
        assert c.post("/admin/api/settings", json={}, headers=evil).status_code == 403


def test_a_short_password_makes_no_admin(tmp_path):
    with client(make(tmp_path, "short")) as c:
        given = {"login": "boss", "password": "short"}
        assert c.post("/admin/login", data=given, headers=ORIGIN).status_code == 401


def test_settings_are_seeded_only_on_a_fresh_start(tmp_path):
    config = Config(tmp_path, VoiceSettings(_env_file=None))
    seed_settings('{"language": "ru", "bot_tables": ["books"]}', config)
    assert config.get("bot_tables") == ["books"]
    seed_settings('{"language": "en"}', config)
    assert config.get("language") == "ru"
