"""The studio's web server: settings, database, requests, and one socket per open page."""

import asyncio
import base64
import threading
import binascii
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from agent.llm import LlmError, make_llm
from app.config import Settings
from app.telegram import TelegramNotifier

from .brain import Brain, Chats
from .config import Config
from . import shop, store
from .orders import STATUSES, clean_lines
from .auth import SIGNED_IN, Users, sign_in_page
from .database import Database, DbError
from .live import LiveSession
from .phone import Phone, SipStore, resolves_publicly
from .orders import Requests
from .speech import Speech, SpeechError
from .spaces import Spaces, check_link
from .tools import StudioTools

log = logging.getLogger("aida.studio")

PAGE = Path(__file__).parent / "web" / "index.html"
LOGO = PAGE.with_name("logo.png")
ADVERT = Path(__file__).parent.parent / "reklama"
COOKIE = "aida_session"
# Open to anyone: signing in, the picture on that page, and the advertising page.
OPEN = ("/login", "/logout", "/setup", "/logo.png", "/sayt")
# The bot's chats and calls hold the admin's customers.
ADMIN_ONLY = ("/api/users", "/api/store/chats", "/api/store/calls")
LOCAL = ("localhost", "127.0.0.1")
MAX_AUDIO = 16000 * 2 * 60  # a minute


class Studio:
    def __init__(self, config: Config, telegram: TelegramNotifier, llm_factory=make_llm):
        self.config = config
        self.telegram = telegram
        self.llm_factory = llm_factory
        self.requests = Requests(config.folder / "studio.db")
        self.database: Database | None = None
        self.database_problem = ""
        self.stock_lock = threading.Lock()
        self.sip = SipStore(config.folder)

    def connect(self, link: str) -> None:
        """Switch databases. The old one stays if the new one can't be opened."""
        new = Database(link) if link else None
        if new:
            new.tables()
        if self.database:
            self.database.close()
        self.database, self.database_problem = new, ""

    def database_info(self) -> dict:
        info = {"connected": bool(self.database), "problem": self.database_problem,
                "write": self.config.get("db_write"),
                "bot_tables": self.config.get("bot_tables"),
                "take_stock": self.config.get("take_stock")}  # fmt: skip
        if self.database:
            info |= {"url": self.database.shown, "kind": self.database.kind}
            try:
                info["schema"] = self.database.schema()
            except DbError as exc:
                info |= {"schema": [], "problem": str(exc)}
        return info


def create_app(
    config: Config | None = None,
    telegram: TelegramNotifier | None = None,
    llm_factory=make_llm,
    store_settings: Settings | None = None,
    auth: bool = True,
    allow_setup: bool = True,
) -> FastAPI:
    store_settings = store_settings or Settings()
    studio = Studio(
        config or Config(), telegram or TelegramNotifier(store_settings), llm_factory
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if link := studio.config.get("db_url"):
            try:
                await asyncio.to_thread(studio.connect, link)
            except DbError as exc:
                studio.database_problem = str(exc)
        # Every account that has a SIP number switched on answers it from the start.
        await phone.apply("admin", studio, True)
        for account in users.all() if auth else []:
            if account["role"] != "admin" and account["active"]:
                if (spaces_folder / account["login"] / "sip.json").exists():
                    space = await asyncio.to_thread(spaces.get, account["login"])
                    await phone.apply(account["login"], space, False)
        yield
        await phone.close()
        studio.connect("")
        spaces.close()
        studio.telegram.close()

    app = FastAPI(title="Aida Studio", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.studio = studio
    users = Users(studio.config.folder / "studio.db")
    app.state.users = users
    spaces = Spaces(studio.config, lambda c, t: Studio(c, t, studio.llm_factory))
    spaces_folder = studio.config.folder / "users"
    chats = Chats()

    def active(key: str) -> bool:
        return not auth or key == "admin" or any(u["login"] == key and u["active"] for u in users.all())

    phone = Phone(active)

    def sip_view(key: str, space: Studio) -> dict:
        return space.sip.public() | {"status": phone.status(key), "calls": space.sip.calls()}

    def space_of(request: Request) -> tuple[Studio, bool]:
        """The signed-in person's database and requests, and whether they are an admin."""
        user = getattr(request.state, "user", None)
        if not auth or (user and user["role"] == "admin"):
            return studio, True
        return spaces.get(user["login"]), False
    app.include_router(store.router(space_of, store_settings, studio.telegram))

    @app.middleware("http")
    async def only_this_computer(request: Request, call_next):
        # Another website open in the browser must not reach the database or the keys.
        if not _local(request.headers, required=request.method != "GET"):
            return JSONResponse({"detail": "Faqat shu kompyuterdan."}, status_code=403)
        path = request.url.path
        root = request.scope.get("root_path", "")
        path = path.removeprefix(root) or "/"
        if not auth or any(path == p or path.startswith(p + "/") for p in OPEN):
            return await call_next(request)
        user = users.who(request.cookies.get(COOKIE, ""))
        if user is None:
            if path.startswith("/api/"):
                return JSONResponse({"detail": "Avval tizimga kiring."}, status_code=401)
            return RedirectResponse("setup" if users.empty() and allow_setup else "login", 303)
        admins_only = path.startswith(ADMIN_ONLY)
        if admins_only and user["role"] != "admin":
            return JSONResponse({"detail": "Bu bo'lim faqat admin uchun."}, status_code=403)
        request.state.user = user
        return await call_next(request)

    @app.get("/")
    def page():
        return FileResponse(PAGE, headers={"Cache-Control": "no-store"})

    # --- Accounts ---------------------------------------------------------------

    def signed_in(request: Request, token: str) -> RedirectResponse:
        answer = RedirectResponse("./", 303)
        secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
        answer.set_cookie(
            COOKIE, token, max_age=SIGNED_IN, httponly=True, samesite="strict", secure=secure
        )
        return answer

    async def form(request: Request) -> dict[str, str]:
        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > 4000:
                raise HTTPException(413)
        return {k: v[0] for k, v in parse_qs(body.decode(errors="replace")).items()}

    def address(request: Request) -> str:
        # The last entry is the one the host's own proxy added.
        forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
        return forwarded or (request.client.host if request.client else "")

    @app.get("/login", response_class=HTMLResponse)
    def login_page():
        if users.empty() and allow_setup:
            return RedirectResponse("setup", 303)
        return HTMLResponse(sign_in_page(), headers={"Cache-Control": "no-store"})

    @app.post("/login")
    async def login(request: Request):
        sent = await form(request)
        try:
            token = await asyncio.to_thread(
                users.sign_in, sent.get("login", ""), sent.get("password", ""), address(request)
            )
        except ValueError as exc:
            return HTMLResponse(sign_in_page(str(exc)), status_code=401)
        return signed_in(request, token)

    @app.get("/setup", response_class=HTMLResponse)
    def setup_page():
        if not (allow_setup and users.empty()):
            return RedirectResponse("login", 303)
        return HTMLResponse(sign_in_page(setup=True), headers={"Cache-Control": "no-store"})

    @app.post("/setup")
    async def setup(request: Request):
        # Only while there is nobody at all, and never on a public server.
        if not (allow_setup and users.empty()):
            raise HTTPException(403, "Bosh admin allaqachon bor.")
        sent = await form(request)
        try:
            if sent.get("password") != sent.get("again"):
                raise ValueError("Parollar bir xil emas.")
            users.add(sent.get("login", ""), sent.get("password", ""), "admin")
            token = users.sign_in(sent["login"], sent["password"], address(request))
        except ValueError as exc:
            return HTMLResponse(sign_in_page(str(exc), setup=True), status_code=400)
        return signed_in(request, token)

    @app.post("/logout")
    def logout(request: Request):
        users.sign_out(request.cookies.get(COOKIE, ""))
        answer = RedirectResponse("login", 303)
        answer.delete_cookie(COOKIE)
        return answer

    @app.get("/api/me")
    def me(request: Request):
        if not auth:
            return {"login": "", "role": "admin", "accounts": False}
        return request.state.user | {"accounts": True}

    @app.get("/api/users")
    def list_users():
        return users.all()

    @app.post("/api/users")
    def add_user(body: dict):
        try:
            login = str(body.get("login", "")).strip().lower()
            users.add(login, str(body.get("password", "")), str(body.get("role", "user")))
            spaces.remove(login)  # nothing left over from an earlier account of that name
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return users.all()

    @app.post("/api/users/{login}")
    async def change_user(login: str, body: dict, request: Request):
        mine = auth and request.state.user["login"] == login
        try:
            if mine and (body.get("remove") or body.get("active") is False):
                raise ValueError("O'zingizni o'chira olmaysiz.")
            if body.get("remove") is True:
                users.remove(login)
                await phone.stop(login)  # it stops answering its phone at once
                spaces.remove(login)
            else:
                password = body.get("password")
                active = body.get("active")
                users.change(
                    login,
                    password=str(password) if password is not None else None,
                    active=active if isinstance(active, bool) else None,
                )
                if active is False:
                    await phone.stop(login)  # it stops answering its phone at once
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return users.all()

    if ADVERT.is_dir():
        app.mount("/sayt", StaticFiles(directory=ADVERT, html=True), name="sayt")

    @app.get("/logo.png")
    def logo():
        return FileResponse(LOGO)

    @app.get("/robot.webp")
    def robot():
        return FileResponse(PAGE.with_name("robot.webp"), media_type="image/webp")

    @app.get("/api/settings")
    def settings(request: Request):
        return space_of(request)[0].config.public()

    @app.post("/api/settings")
    def save_settings(changes: dict, request: Request):
        config = space_of(request)[0].config
        if {"db_url", "db_write", "bot_tables", "take_stock"} & changes.keys():
            raise HTTPException(400, "Baza sozlamalari alohida bo'limda.")
        try:
            config.update(changes)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return config.public()

    @app.get("/api/database")
    def database(request: Request):
        return space_of(request)[0].database_info()

    @app.post("/api/database")
    def set_database(body: dict, request: Request):
        space, admin = space_of(request)
        changes = {}
        try:
            if "write" in body:
                changes["db_write"] = body["write"] is True
            if "bot_tables" in body:
                changes["bot_tables"] = body["bot_tables"]
            if "take_stock" in body:
                changes["take_stock"] = body["take_stock"] is True
            if "url" in body:
                link = str(body["url"]).strip()
                if link and not admin:
                    check_link(link)
                space.connect(link)
                # Another database: nothing of it is shared until ticked again.
                changes["db_url"] = link
                if admin:  # only the admin has a bot to share tables with
                    changes["bot_tables"] = []
            space.config.update(changes)
        except (DbError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from None
        return space.database_info()

    def sip_key(request: Request, admin: bool) -> str:
        return "admin" if admin else request.state.user["login"]

    @app.get("/api/sip")
    def get_sip(request: Request):
        space, admin = space_of(request)
        return sip_view(sip_key(request, admin), space)

    @app.post("/api/sip")
    async def set_sip(body: dict, request: Request):
        space, admin = space_of(request)
        key = sip_key(request, admin)
        try:
            if not admin and body.get("enabled") is True:
                merged = space.sip.get() | {k: v for k, v in body.items() if k in ("server", "port")}
                if not await asyncio.to_thread(resolves_publicly, merged["server"], merged["port"]):
                    raise ValueError("Provayder serveri topilmadi yoki ichki manzilga qaratilgan.")
            space.sip.update(body)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        await phone.apply(key, space, admin)
        return sip_view(key, space)

    @app.get("/api/requests")
    def requests(request: Request):
        return space_of(request)[0].requests.all()

    @app.post("/api/requests/{number}")
    def change_request(number: int, body: dict, request: Request):
        space = space_of(request)[0]
        status = str(body.get("status"))
        if status not in STATUSES:
            raise HTTPException(400, "Holat noto'g'ri.")
        stock = "skipped"
        with space.stock_lock:
            row = space.requests.get(number)
            if row is None:
                raise HTTPException(404, "Bunday zayavka yo'q.")
            try:
                if row["lines"] and status == "done" and not row["stock_taken"]:
                    # Done: what was asked for leaves the shelf, if this is switched on.
                    if space.database and space.config.get("take_stock"):
                        space.database.adjust_stock(row["lines"], -1)
                        space.requests.set_stock_taken(number, True)
                        stock = "taken"
                elif not row["lines"] and status == "done" and not body.get("skip_stock"):
                    if space.database and space.config.get("take_stock"):
                        # Nobody named the variant: find it from what the request says.
                        found = shop.guess(space.database, row["items"])
                        if found is None:
                            return {"ok": False, "stock": "need_code"}
                        space.requests.set_lines(number, found)
                        row = space.requests.get(number)
                        space.database.adjust_stock(row["lines"], -1)
                        space.requests.set_stock_taken(number, True)
                        stock = "taken"
                elif row["stock_taken"] and status != "done":
                    # No longer done: what was taken goes back.
                    if not space.database:
                        raise DbError("Baza ulanmagan, shuning uchun ombor qaytarilmadi.")
                    space.database.adjust_stock(row["lines"], +1)
                    space.requests.set_stock_taken(number, False)
                    stock = "returned"
            except DbError as exc:
                raise HTTPException(409, f"Holat o'zgarmadi. {exc}") from None
            space.requests.set_status(number, status)
        if stock in ("taken", "returned"):
            store.KEPT.pop(space.database, None)
        return {"ok": True, "stock": stock}

    @app.get("/api/variants")
    def variants(q: str, request: Request):
        space = space_of(request)[0]
        if not space.database:
            raise HTTPException(400, "Avval bazani ulang.")
        try:
            return space.database.find_variants(q[:100])
        except DbError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/requests/{number}/lines")
    def add_line(number: int, body: dict, request: Request):
        """Names the exact variant a request is for, when Aida didn't."""
        space = space_of(request)[0]
        with space.stock_lock:
            row = space.requests.get(number)
            if row is None:
                raise HTTPException(404, "Bunday zayavka yo'q.")
            if row["stock_taken"]:
                raise HTTPException(409, "Ombordan ayirilgan: avval holatini qaytaring.")
            try:
                new = {"sku": str(body.get("sku", "")).strip(), "quantity": body.get("quantity", 1)}
                merged = clean_lines([*row["lines"], new])
                if not space.database:
                    raise DbError("Avval bazani ulang.")
                if not space.database.has_sku(new["sku"]):
                    raise DbError(f"{new['sku']} kodli variant bazada topilmadi.")
            except (ValueError, DbError) as exc:
                raise HTTPException(400, str(exc)) from None
            merged = [
                {**line, "label": space.database.labels([line["sku"]]).get(line["sku"], "")}
                for line in merged
            ]
            space.requests.set_lines(number, merged)
        return space.requests.get(number)

    @app.websocket("/ws")
    async def socket(ws: WebSocket):
        if not _local(ws.headers, required=True):
            await ws.close(code=1008)
            return
        user = users.who(ws.cookies.get(COOKIE, "")) if auth else {"role": "admin"}
        if user is None:
            await ws.close(code=4001)
            return
        await ws.accept()
        token = ws.cookies.get(COOKIE, "")
        admin = user["role"] == "admin"
        space = studio if admin else await asyncio.to_thread(spaces.get, user["login"])
        # Checked again on every message, so a switched-off account stops at once.
        still = (lambda: users.who(token) is not None) if auth else (lambda: True)
        page = Page(space, ws, still=still)
        # The page's own id for its chat, so a dropped connection carries on where it stopped.
        key = (user.get("login", ""), ws.query_params.get("chat", "")[:64])
        if key[1]:
            chats.attach(key, page.brain)
        try:
            await page.run()
        finally:
            if key[1]:
                chats.detach(key, page.brain)

    return app


def _local(headers, *, required: bool) -> bool:
    host = urlsplit("//" + headers.get("host", "")).hostname
    origin = headers.get("origin")
    if host not in LOCAL:
        return False
    if origin is None:
        return not required
    return urlsplit(origin).netloc == headers.get("host")


class Page:
    """One open browser tab and its conversation."""

    def __init__(self, studio: Studio, ws: WebSocket, tools=StudioTools, still=lambda: True):
        self._studio = studio
        self._ws = ws
        self._still = still
        self._tools = tools(studio, self.emit)
        self._brain = Brain(studio.config, self._tools, studio.llm_factory)
        self._speech = Speech(studio.config)
        self._sending = asyncio.Lock()
        self._turns = asyncio.Lock()
        self._jobs: set[asyncio.Task] = set()
        self._live: LiveSession | None = None
        self._live_task: asyncio.Task | None = None

    @property
    def brain(self) -> Brain:
        return self._brain

    async def emit(self, message: dict) -> None:
        async with self._sending:
            with suppress(RuntimeError, WebSocketDisconnect):
                await self._ws.send_json(message)

    async def run(self) -> None:
        try:
            while True:
                try:
                    message = await self._ws.receive_json()
                    if not self._still():
                        await self._ws.close(code=4001)
                        break
                    await self._on(message)
                except (ValueError, KeyError, TypeError, binascii.Error):
                    await self.emit({"type": "error", "text": "Noto'g'ri xabar."})
        except WebSocketDisconnect:
            pass
        finally:
            await self._stop_live()
            for job in self._jobs:
                job.cancel()

    def _start(self, work) -> None:
        job = asyncio.create_task(work)
        self._jobs.add(job)
        job.add_done_callback(self._jobs.discard)

    @property
    def _live_now(self) -> LiveSession | None:
        running = self._live_task and not self._live_task.done()
        return self._live if running else None

    async def _on(self, message: dict) -> None:
        match message["type"]:
            case "text":
                if text := str(message["text"]).strip()[:4000]:
                    if live := self._live_now:
                        self._brain.remember("user", text)
                        await live.read(text)
                    else:
                        self._start(self._turn(text, speak=bool(message.get("speak"))))
            case "voice":
                audio = base64.b64decode(message["data"], validate=True)
                if len(audio) > MAX_AUDIO:
                    await self.emit({"type": "error", "text": "Ovozli xabar 1 daqiqadan oshmasin."})
                    await self.emit({"type": "turn_end"})
                else:
                    self._start(self._voice(audio))
            case "live_start":
                await self._stop_live()
                self._live = LiveSession(
                    self._studio.config, self._tools, self._brain, self.emit
                )
                self._live_task = asyncio.create_task(self._live.run())
            case "live_audio":
                if live := self._live_now:
                    await live.hear(message["data"])
            case "live_stop":
                await self._stop_live()
            case "confirm":
                self._start(self._confirm(str(message["id"]), message.get("approved") is True))

    async def _stop_live(self) -> None:
        if task := self._live_task:
            self._live_task = None
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def _confirm(self, number: str, approved: bool) -> None:
        outcome = await self._tools.decide(number, approved)
        await self.emit({"type": "decided", "id": number, "text": outcome})
        if live := self._live_now:
            await live.read(f"[{outcome}]")
        else:
            async with self._turns:  # never between a tool call and its result
                self._brain.conversation.add_note(outcome)

    async def _voice(self, audio: bytes) -> None:
        try:
            text = await self._speech.transcribe(audio)
        except SpeechError as exc:
            await self.emit({"type": "error", "text": f"Ovozni tushunib bo'lmadi. {exc}"})
            await self.emit({"type": "turn_end"})
            return
        if not text:
            await self.emit({"type": "notice", "text": "Ovozda so'z eshitilmadi."})
            await self.emit({"type": "turn_end"})
            return
        await self.emit({"type": "message", "role": "user", "text": text})
        await self._turn(text, speak=True)

    async def _turn(self, text: str, speak: bool) -> None:
        async with self._turns:

            async def show(words: str) -> None:
                await self.emit({"type": "message", "role": "aida", "text": words})

            try:
                reply = await self._brain.answer(text, False, show)
                if speak and reply:
                    pcm, rate = await self._speech.speak(reply)
                    data = base64.b64encode(pcm).decode()
                    await self.emit({"type": "audio", "data": data, "rate": rate})
            except (LlmError, SpeechError) as exc:
                await self.emit({"type": "error", "text": str(exc)})
            except Exception:
                log.exception("turn failed")
                await self.emit({"type": "error", "text": "Ichki xatolik yuz berdi."})
            finally:
                await self.emit({"type": "turn_end"})
