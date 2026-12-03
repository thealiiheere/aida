import asyncio
import json
import sqlite3
from contextlib import closing

import httpx2
import pytest
from fastapi.testclient import TestClient
from websockets.asyncio.server import serve

from agent.history import Conversation
from agent.llm import Reply
from agent.openai_llm import OpenAiLlm, to_openai
from agent.tools import StoreTools
from app.config import Settings
from app.telegram import Delivery
from studio.bot_link import SiteLlm
from studio.brain import Brain
from studio.config import Config
from studio.database import Database, DbError
from studio.live import LiveSession
from studio.orders import Requests
from studio import shop
from studio.server import create_app
from studio.tools import StudioTools
from voice.config import VoiceSettings

HOST = {"host": "localhost:8002", "origin": "http://localhost:8002"}


@pytest.fixture
def books(tmp_path):
    path = tmp_path / "books.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT, price INTEGER)")
        db.executemany("INSERT INTO books VALUES (?, ?, ?)", [(1, "Kecha", 10), (2, "Kunduz", 20)])
    return path


@pytest.fixture
def database(books):
    database = Database(str(books))
    yield database
    database.close()


class Telegram:
    def __init__(self):
        self.sent = []

    def send_admin(self, html, document=None):
        self.sent.append(html)
        return Delivery(True, "telegram", html)

    def close(self):
        pass


def make_config(tmp_path):
    return Config(tmp_path / "data", VoiceSettings(_env_file=None, gemini_api_key="secret-key"))


# --- The database -------------------------------------------------------------


def test_reads_rows_and_percent_signs(database):
    found = database.read("SELECT title FROM books WHERE title LIKE 'Kun%';")
    assert found["rows"] == [["Kunduz"]]
    assert database.schema()[0]["table"] == "books"


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM books",
        "SELECT 1; DELETE FROM books",
        "WITH x AS (SELECT 1) DELETE FROM books",
        "PRAGMA writable_schema=ON",
        "ATTACH DATABASE 'x.db' AS x",
    ],
)
def test_reading_cannot_change_anything(database, sql):
    with pytest.raises(DbError):
        database.read(sql)
    assert len(database.read("SELECT * FROM books")["rows"]) == 2


def test_writing_still_works_after_a_read(database):
    database.read("SELECT * FROM books")
    change = {"action": "update", "table": "books", "values": {"price": 15}, "where": {"id": 1}}
    assert database.preview(change) == 1
    assert database.read("SELECT price FROM books WHERE id = 1")["rows"] == [[10]]
    assert database.write(change) == 1
    assert database.read("SELECT price FROM books WHERE id = 1")["rows"] == [[15]]


@pytest.mark.parametrize(
    "change",
    [
        {"action": "delete", "table": "books"},
        {"action": "update", "table": "books", "values": {"price": 1}, "where": {}},
        {"action": "update", "table": "books", "values": {"nope": 1}, "where": {"id": 1}},
        {"action": "insert", "table": "nope", "values": {"id": 3}},
        {"action": "drop", "table": "books"},
    ],
)
def test_unsafe_changes_are_refused(database, change):
    with pytest.raises(DbError):
        database.write(change)


def test_a_missing_sqlite_file_is_not_created(tmp_path):
    with pytest.raises(DbError):
        Database(str(tmp_path / "none.db"))
    assert not (tmp_path / "none.db").exists()


# --- Requests and tools -------------------------------------------------------


def test_requests_need_a_phone_and_are_not_doubled(tmp_path):
    requests = Requests(tmp_path / "r.db")
    with pytest.raises(ValueError):
        requests.add("Ali", "yo'q", "kitob")
    first = requests.add("Ali", "+998 90 111 22 33", "kitob")
    assert requests.add("Ali", "+998 90 111 22 33", "kitob") == first
    assert requests.set_status(first, "done")
    assert requests.all()[0]["status"] == "done"


def test_a_change_waits_for_the_person(tmp_path, books):
    app = create_app(make_config(tmp_path), Telegram(), auth=False)
    studio = app.state.studio
    studio.connect(str(books))
    studio.config.update({"db_write": True})
    events = []

    async def emit(message):
        events.append(message)

    async def scenario():
        tools = StudioTools(studio, emit)
        args = {"action": "delete", "table": "books", "where": '{"id": 2}'}
        result = await tools.run("database_change", args)
        assert result["data"]["status"] == "waiting_for_confirmation"
        assert len(studio.database.read("SELECT * FROM books")["rows"]) == 2
        number = events[-1]["id"]
        await tools.decide(number, True)
        assert len(studio.database.read("SELECT * FROM books")["rows"]) == 1
        assert "mavjud emas" in await tools.decide(number, True)

    asyncio.run(scenario())
    studio.connect("")


def test_no_write_tool_unless_allowed(tmp_path, books):
    studio = create_app(make_config(tmp_path), Telegram(), auth=False).state.studio
    studio.connect(str(books))
    tools = StudioTools(studio, None)
    assert "database_change" not in {t["name"] for t in tools.definitions}
    result = asyncio.run(tools.run("database_change", {"action": "delete", "table": "books"}))
    assert not result["ok"]
    studio.connect("")


# --- The site -----------------------------------------------------------------


def test_keys_are_never_sent_to_the_page(tmp_path):
    with TestClient(create_app(make_config(tmp_path), Telegram(), auth=False), base_url="http://localhost") as c:
        saved = c.post(
            "/api/settings", json={"brain": "openai", "openai_api_key": "sk-hidden"}, headers=HOST
        )
        assert saved.json()["brain"] == "openai"
        assert saved.json()["keys"]["openai_api_key"] is True
        assert "sk-hidden" not in saved.text and "secret-key" not in saved.text
        assert c.post("/api/settings", json={"brain": "x"}, headers=HOST).status_code == 400


def test_other_websites_are_refused(tmp_path):
    with TestClient(create_app(make_config(tmp_path), Telegram(), auth=False), base_url="http://localhost") as c:
        evil = {"host": "localhost:8002", "origin": "https://evil.example"}
        assert c.post("/api/database", json={"url": ""}, headers=evil).status_code == 403
        assert c.get("/api/requests", headers={"host": "evil.example"}).status_code == 403
        with pytest.raises(Exception), c.websocket_connect("/ws", headers=evil):
            pass


def test_a_typed_request_reaches_the_operator(tmp_path):
    arguments = {"customer_name": "Ali", "phone": "+998901112233", "items": "1 kitob"}
    replies = [
        Reply(
            [{"type": "tool_use", "id": "1", "name": "create_request", "input": arguments}],
            "tool_use",
        ),
        Reply([{"type": "text", "text": "Operator bog'lanadi."}], "end_turn"),
    ]

    class Llm:
        async def reply(self, *args, **kwargs):
            return replies.pop(0)

        async def close(self):
            pass

    telegram = Telegram()
    app = create_app(make_config(tmp_path), telegram, lambda settings, patient: Llm(), auth=False)
    with TestClient(app, base_url="http://localhost") as client:
        with client.websocket_connect("/ws", headers=HOST) as ws:
            ws.send_json({"type": "text", "text": "Kitob olaman"})
            got = [ws.receive_json() for _ in range(3)]
        assert [m["type"] for m in got] == ["request", "message", "turn_end"]
        assert "+998901112233" in telegram.sent[0]
        assert client.get("/api/requests").json()[0]["name"] == "Ali"


def test_gemini_signature_is_sent_back_with_its_tool_call():
    conversation = Conversation()
    conversation.add_customer("hi")
    call = {"type": "tool_use", "id": "1", "name": "t", "input": {}}
    conversation.add_assistant([{**call, "extra_content": {"google": {"thought_signature": "s"}}}])
    sent = to_openai([], [], conversation)["messages"][-1]["tool_calls"][0]
    assert sent["extra_content"]["google"]["thought_signature"] == "s"


# --- The Telegram bot ---------------------------------------------------------


def test_customers_reach_only_the_ticked_tables(database, books):
    with closing(sqlite3.connect(books)) as db, db:
        db.execute("CREATE TABLE clients (phone TEXT)")
        db.execute("INSERT INTO clients VALUES ('secret')")
    found = database.read_shared("SELECT title FROM books WHERE title LIKE 'Kun%'", ["books"])
    assert found["rows"] == [["Kunduz"]]
    for sql in ("SELECT * FROM clients", "SELECT * FROM pragma_database_list",
                "DELETE FROM books", "SELECT 1; SELECT 2"):  # fmt: skip
        with pytest.raises(DbError):
            database.read_shared(sql, ["books"])


def test_the_bot_uses_the_sites_database_and_requests(make_client, telegram, tmp_path, books):
    client = make_client(studio_data=tmp_path / "data")
    tools = StoreTools(client=client, customer_telegram_id="77", live=True)
    assert tools.call("describe_databases", {})["data"] == {"databases": []}

    Config(tmp_path / "data").update({"db_url": str(books), "bot_tables": ["books"]})
    [found] = tools.call("describe_databases", {})["data"]["databases"]
    assert found["tables"][0]["table"] == "books"
    asked = {"database": "main", "sql": "SELECT count(*) FROM books"}
    assert tools.call("query_database", asked)["data"]["rows"] == [[2]]

    wanted = {"customer_name": "Ali", "phone": "+998901112233", "items": "Kecha"}
    made = tools.call("create_request", wanted)
    assert made["ok"] and made["data"]["delivered"]
    assert "+998901112233" in telegram.last_text
    assert Requests(tmp_path / "data" / "studio.db").all()[0]["items"] == "Kecha"


def test_the_bot_follows_a_change_on_the_site(tmp_path):
    asked = []

    class Llm:
        has_credentials = True

        def __init__(self, settings):
            self.provider = settings.llm_provider

        async def reply(self, system, tools, conversation, on_text):
            asked.append((self.provider, system, conversation.messages))

        async def close(self):
            pass

    base = VoiceSettings(_env_file=None, llm_provider="openai")
    site = Config(tmp_path, base)
    site.update({"brain": "gemini", "instructions": "Kitob do'koni."})
    llm = SiteLlm(base, tmp_path, lambda settings, patient: Llm(settings))
    conversation = Conversation()
    conversation.add_customer("hi")
    conversation.add_assistant([{"type": "tool_use", "id": "1", "name": "t", "input": {}}])

    asyncio.run(llm.reply([], [], conversation))
    provider, system, messages = asked[-1]
    assert provider == "gemini" and "Kitob do'koni." in system[-1]["text"]
    assert "extra_content" in messages[-1]["content"][0]
    assert "extra_content" not in conversation.messages[-1]["content"][0]

    Config(tmp_path, base).update({"telegram_link": False})
    asyncio.run(llm.reply([], [], conversation))
    assert asked[-1][0] == "openai" and asked[-1][1] == []


def test_calls_gemini_makes_together_stay_apart():
    chunks = [
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "a", "function": {"name": "q", "arguments": '{"sql": "1"}'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [
            {"index": 0, "id": "b", "function": {"name": "q", "arguments": '{"sql": "2"}'}}]},
            "finish_reason": "tool_calls"}]},
    ]
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    transport = httpx2.MockTransport(lambda request: httpx2.Response(200, text=body))
    settings = VoiceSettings(_env_file=None, llm_provider="gemini", gemini_api_key="k")
    llm = OpenAiLlm(settings, httpx2.AsyncClient(transport=transport))
    conversation = Conversation()
    conversation.add_customer("hi")
    reply = asyncio.run(llm.reply([], [], conversation))
    assert [(b["id"], b["input"]) for b in reply.content] == [("a", {"sql": "1"}), ("b", {"sql": "2"})]


def test_the_panel_shows_the_store_without_the_backend(tmp_path):
    settings = Settings(
        _env_file=None,
        database_url=f"sqlite:///{(tmp_path / 'store.db').as_posix()}",
        chat_database=tmp_path / "chat.db",
    )
    app = create_app(make_config(tmp_path), store_settings=settings, auth=False)
    with TestClient(app, base_url="http://localhost") as client:
        found = client.get("/api/store").json()
        assert found["shelf"] == [] and "ulanmagan" in found["problem"]
        assert found["chats"]["available"] is False
        assert client.get("/api/store/calls/none").status_code == 404
        assert client.get("/api/store", headers={"host": "evil.example"}).status_code == 403


def test_the_store_pages_read_the_connected_shop(tmp_path):
    path = tmp_path / "shop.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE Brand (id TEXT, name TEXT);
            CREATE TABLE Category (id TEXT, name TEXT);
            CREATE TABLE Product (id TEXT, name TEXT, price INT, "oldPrice" INT, demo INT,
                archived INT, "brandId" TEXT, "categoryId" TEXT);
            CREATE TABLE ProductVariant (id TEXT, "productId" TEXT);
            CREATE TABLE Inventory ("variantId" TEXT, quantity INT);
            CREATE TABLE "Order" (id TEXT, number TEXT, "createdAt" TEXT, "firstName" TEXT,
                "lastName" TEXT, phone TEXT, region TEXT, city TEXT, address TEXT, total INT,
                currency TEXT, status TEXT);
            CREATE TABLE OrderItem ("orderId" TEXT, "variantId" TEXT, name TEXT, size INT,
                quantity INT);
            INSERT INTO Product VALUES ('p', 'Samba', 100, NULL, 0, 0, NULL, NULL);
            INSERT INTO ProductVariant VALUES ('v1', 'p'), ('v2', 'p');
            INSERT INTO Inventory VALUES ('v1', 3), ('v2', 4);
            INSERT INTO "Order" VALUES ('o', 'A-1', '2026-01-01', 'Ali', NULL, '1', NULL, NULL,
                NULL, 200, 'UZS', 'NEW');
            INSERT INTO OrderItem VALUES ('o', 'v1', 'Samba', 40, 2);
        """)
    database = Database(str(path))
    found = shop.overview(database)
    database.close()
    assert found["shelf"][0]["on_shelf"] == 7 and found["shelf"][0]["ordered"] == 2
    assert found["orders"][0]["items"] == ["Samba (40) x 2"]
    assert found["counts"] == {"NEW": {"count": 1, "total": 200}}


def test_the_bot_drops_the_sample_store_when_a_database_is_shared(tmp_path):
    seen = []

    class Llm:
        async def reply(self, system, tools, conversation, on_text):
            seen.append([t["name"] for t in tools])

        async def close(self):
            pass

    base = VoiceSettings(_env_file=None)
    llm = SiteLlm(base, tmp_path, lambda settings, patient: Llm())
    tools = [{"name": "create_order"}, {"name": "query_database"}]
    asyncio.run(llm.reply([], tools, Conversation()))
    Config(tmp_path, base).update({"db_url": "sqlite:///x.db", "bot_tables": ["Product"]})
    asyncio.run(llm.reply([], tools, Conversation()))
    assert seen == [["create_order", "query_database"], ["query_database"]]


def test_a_long_conversation_carries_on_after_a_dropped_connection(tmp_path):
    setups, events = [], []

    async def gemini(ws):
        setups.append(json.loads(await ws.recv())["setup"])
        await ws.send(json.dumps({"setupComplete": {}}))
        if len(setups) == 1:
            update = {"resumable": True, "newHandle": "h1"}
            await ws.send(json.dumps({"sessionResumptionUpdate": update}))
            await ws.close()  # as Google does after ten minutes
        else:
            await ws.wait_closed()

    async def emit(message):
        events.append(message)

    async def scenario():
        async with serve(gemini, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            env = VoiceSettings(
                _env_file=None, gemini_api_key="k", gemini_live_url=f"ws://127.0.0.1:{port}"
            )
            studio = create_app(Config(tmp_path, env), Telegram(), auth=False).state.studio
            tools = StudioTools(studio, emit)
            live = LiveSession(studio.config, tools, Brain(studio.config, tools), emit)
            job = asyncio.create_task(live.run())
            async with asyncio.timeout(10):
                while len(setups) < 2:
                    await asyncio.sleep(0.05)
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    asyncio.run(scenario())
    assert setups[1]["sessionResumption"] == {"handle": "h1"}
    assert [e["on"] for e in events if e["type"] == "live"] == [True, False]
    assert not [e for e in events if e["type"] == "error"]


def stocked(tmp_path, left=5):
    path = tmp_path / "stock.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(f"""
            CREATE TABLE Product (id TEXT, name TEXT);
            CREATE TABLE ProductVariant (id TEXT, "productId" TEXT, sku TEXT, color TEXT, size TEXT);
            CREATE TABLE Inventory ("variantId" TEXT, quantity INT);
            INSERT INTO Product VALUES ('p', 'Klassik futbolka');
            INSERT INTO ProductVariant VALUES ('v1', 'p', 'FT-1-QOR-M', 'Qora', 'M'), ('v2', 'p', 'FT-1-OQ-M', 'Oq', 'M');
            INSERT INTO Inventory VALUES ('v1', {left}), ('v2', 1);
        """)
    return path


def quantity(path, sku="FT-1-QOR-M"):
    with closing(sqlite3.connect(path)) as db:
        return db.execute(
            "SELECT i.quantity FROM Inventory i JOIN ProductVariant v ON v.id = i.variantId WHERE v.sku = ?",
            (sku,),
        ).fetchone()[0]


def test_stock_goes_off_all_or_not_at_all(tmp_path):
    path = stocked(tmp_path)
    database = Database(str(path))
    database.adjust_stock([{"sku": "FT-1-QOR-M", "quantity": 2}], -1)
    assert quantity(path) == 3
    # The second line can't be met, so the first isn't taken either.
    with pytest.raises(DbError, match="omborda 1 ta bor"):
        database.adjust_stock([{"sku": "FT-1-QOR-M", "quantity": 1}, {"sku": "FT-1-OQ-M", "quantity": 4}], -1)
    with pytest.raises(DbError, match="topilmadi"):
        database.adjust_stock([{"sku": "NOPE", "quantity": 1}], -1)
    assert quantity(path) == 3
    database.adjust_stock([{"sku": "FT-1-QOR-M", "quantity": 2}], +1)
    assert quantity(path) == 5
    database.close()


def test_done_takes_the_goods_off_the_stock_and_back_again(tmp_path):
    path = stocked(tmp_path)
    app = create_app(make_config(tmp_path), Telegram(), auth=False)
    studio = app.state.studio
    studio.connect(str(path))
    number = studio.requests.add("Ali", "+998901112233", "2 ta futbolka", lines=[{"sku": "FT-1-QOR-M", "quantity": 2}])
    other = studio.requests.add("Vali", "+998901112244", "9 ta futbolka", lines=[{"sku": "FT-1-QOR-M", "quantity": 9}])
    with TestClient(app, base_url="http://localhost") as c:
        def mark(n, status):
            return c.post(f"/api/requests/{n}", json={"status": status}, headers=HOST)

        assert mark(number, "contacted").json()["stock"] == "skipped" and quantity(path) == 5
        assert mark(number, "done").json()["stock"] == "taken" and quantity(path) == 3
        assert mark(number, "done").json()["stock"] == "skipped" and quantity(path) == 3  # not twice
        assert c.get("/api/requests").json()[1]["stock_taken"] is True
        # Too much asked for: the status stays, and the stock is as it was.
        refused = mark(other, "done")
        assert refused.status_code == 409 and "omborda 3 ta bor" in refused.json()["detail"]
        assert next(r for r in c.get("/api/requests").json() if r["id"] == other)["status"] == "new"
        assert mark(number, "cancelled").json()["stock"] == "returned" and quantity(path) == 5
        # Switched off, the status changes and the shop is left alone.
        c.post("/api/database", json={"take_stock": False}, headers=HOST)
        assert mark(number, "done").json()["stock"] == "skipped" and quantity(path) == 5
    studio.connect("")


def test_requests_keep_their_lines_and_old_files_still_open(tmp_path):
    old = tmp_path / "old.db"
    with closing(sqlite3.connect(old)) as db, db:
        db.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, created TEXT, name TEXT, phone TEXT, items TEXT, note TEXT, status TEXT DEFAULT 'new')")
        db.execute("INSERT INTO requests (name, phone, items) VALUES ('A', '+998901112233', 'x')")
    kept = Requests(old)
    assert kept.all()[0]["lines"] == [] and kept.all()[0]["stock_taken"] is False
    number = kept.add("B", "+998901112233", "y", lines=[{"sku": "A", "quantity": 1}, {"sku": "A", "quantity": 2}])
    assert kept.get(number)["lines"] == [{"sku": "A", "quantity": 3}]
    for bad in ([{"sku": "A", "quantity": 0}], [{"quantity": 1}], "A"):
        with pytest.raises(ValueError):
            kept.add("C", "+998901112233", "z", lines=bad)


def test_a_request_without_a_code_is_given_one_by_hand(tmp_path):
    path = stocked(tmp_path)
    app = create_app(make_config(tmp_path), Telegram(), auth=False)
    studio = app.state.studio
    studio.connect(str(path))
    number = studio.requests.add("Ali", "+998901112233", "futbolka")
    with TestClient(app, base_url="http://localhost") as c:
        # Nothing says what to take off: it asks, and the status stays.
        asked = c.post(f"/api/requests/{number}", json={"status": "done"}, headers=HOST).json()
        assert asked == {"ok": False, "stock": "need_code"}
        assert c.get("/api/requests").json()[0]["status"] == "new"
        found = c.get("/api/variants", params={"q": "qor m"}, headers=HOST).json()
        assert [v["sku"] for v in found] == ["FT-1-QOR-M"] and found[0]["quantity"] == 5
        assert c.get("/api/variants", params={"q": "yo'q narsa"}, headers=HOST).json() == []
        for bad in ({"sku": "NOPE", "quantity": 1}, {"sku": "FT-1-QOR-M", "quantity": 0}):
            assert c.post(f"/api/requests/{number}/lines", json=bad, headers=HOST).status_code == 400
        added = c.post(f"/api/requests/{number}/lines", json={"sku": "FT-1-QOR-M", "quantity": 2}, headers=HOST)
        assert added.json()["lines"] == [{"sku": "FT-1-QOR-M", "quantity": 2, "label": "Klassik futbolka · Qora · M"}]
        assert c.post(f"/api/requests/{number}", json={"status": "done"}, headers=HOST).json()["stock"] == "taken"
        assert quantity(path) == 3
        assert c.post(f"/api/requests/{number}/lines", json={"sku": "FT-1-OQ-M", "quantity": 1}, headers=HOST).status_code == 409
        # Done without taking anything off, when the person chooses so.
        other = studio.requests.add("Vali", "+998901112244", "boshqa")
        skipped = c.post(f"/api/requests/{other}", json={"status": "done", "skip_stock": True}, headers=HOST).json()
        assert skipped["stock"] == "skipped" and quantity(path) == 3
    studio.connect("")


def test_done_finds_the_goods_from_what_the_request_says(tmp_path):
    path = stocked(tmp_path)
    app = create_app(make_config(tmp_path), Telegram(), auth=False)
    studio = app.state.studio
    studio.connect(str(path))
    clear = studio.requests.add("Ali", "+998901112233", "Klassik futbolka, qora, M razmer, 2 ta")
    vague = studio.requests.add("Vali", "+998901112244", "futbolka kerak")
    with TestClient(app, base_url="http://localhost") as c:
        done = c.post(f"/api/requests/{clear}", json={"status": "done"}, headers=HOST).json()
        assert done["stock"] == "taken" and quantity(path) == 3
        row = next(r for r in c.get("/api/requests").json() if r["id"] == clear)
        assert row["lines"] == [{"sku": "FT-1-QOR-M", "quantity": 2, "label": "Klassik futbolka · Qora · M"}]
        # Two colours fit, so it asks rather than guess.
        asked = c.post(f"/api/requests/{vague}", json={"status": "done"}, headers=HOST).json()
        assert asked == {"ok": False, "stock": "need_code"} and quantity(path) == 3
    studio.connect("")


def test_goods_are_named_in_words_in_the_message_to_the_operator():
    from studio.orders import operator_message

    text = operator_message(1, "Ali", "+998901112233", "futbolka", lines=[{"sku": "FT-1", "quantity": 2, "label": "Futbolka · Qora · M"}])
    assert "Futbolka · Qora · M × 2" in text and "FT-1" not in text
