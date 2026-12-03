"""The admin panel's store pages.

Products, stock and orders come from the connected database. Chats and calls come from
the files Aida's own chat and phone write. The sample store that ships with the project
is never shown.
"""

import threading
import time

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import create_tables, make_engine
from app.routers import console

from . import shop
from .database import DbError

KEPT: dict = {}  # a shop's overview by database, for REMEMBER seconds
REMEMBER = 30  # seconds: the page asks every few seconds, the database may be far away


def router(space_of, settings: Settings, telegram) -> APIRouter:
    routes = APIRouter(prefix="/api/store")
    engines = []
    opening = threading.Lock()
    reading = threading.Lock()
    kept = KEPT

    def session() -> Session:
        with opening:
            if not engines:
                engine = make_engine(settings.database_url)
                create_tables(engine)
                engines.append(engine)
        return Session(engines[0])

    def from_database(studio) -> dict:
        database = studio.database
        if database is None:
            return {"problem": "Baza ulanmagan. \"Ma'lumotlar bazasi\" bo'limida ulang."}
        with reading:
            at, found = kept.get(database, (0.0, None))
            if found is None or time.monotonic() - at > REMEMBER:
                try:
                    found = shop.overview(database)
                except DbError as exc:
                    return {"problem": str(exc)}
                for old in [k for k, v in kept.items() if time.monotonic() - v[0] > REMEMBER]:
                    del kept[old]
                kept[database] = (time.monotonic(), found)
            return found

    @routes.get("")
    def overview(request: Request):
        studio, admin = space_of(request)
        empty = {"counts": {}, "orders": [], "shelf": [], "problem": None}
        if not admin:  # chats and calls are with the admin's customers
            nobody = {"available": False, "items": []}
            return empty | from_database(studio) | {"chats": nobody, "calls": []}
        with session() as db:
            local = console.overview(db, settings, telegram, 1)
        return empty | from_database(studio) | {"chats": local.chats, "calls": local.calls}

    @routes.get("/chats/{chat_id}")
    def chat(chat_id: int):
        with session() as db:
            return console.chat_detail(chat_id, db, settings)

    @routes.get("/calls/{call_id}")
    def call(call_id: str):
        with session() as db:
            found = console.call_detail(call_id, db)
        if found is None:
            raise HTTPException(404)
        return found

    return routes
