"""What the studio site shares with Aida's chat and phone: the connected database's
ticked tables, and requests (zayavkalar) for a human operator."""

from contextlib import contextmanager

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from studio.config import Config
from studio.database import DbError, shared_database
from studio.orders import Requests, operator_message

from ..deps import LimitsDep, TelegramDep, api_error, deliver

router = APIRouter(prefix="/api/knowledge", tags=["Knowledge"])
NAME = "main"


class QueryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    database: str = Field(max_length=100)
    sql: str = Field(min_length=1, max_length=4000)


class LineIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sku: str = Field(min_length=1, max_length=80)
    quantity: int = Field(ge=1, le=99)


class RequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    customer_name: str = Field(min_length=1, max_length=100)
    phone: str = Field(min_length=7, max_length=30)
    items: str = Field(min_length=1, max_length=1000)
    note: str = Field(default="", max_length=1000)
    lines: list[LineIn] = Field(default_factory=list, max_length=20)
    customer_telegram_id: str | None = Field(default=None, pattern=r"^\d{1,20}$")
    customer_telegram_username: str | None = Field(default=None, max_length=64)


def _config(request: Request) -> Config:
    # Read each time, so a change on the site applies at once.
    return Config(request.app.state.settings.studio_data)


@contextmanager
def _shared(config: Config):
    """The connected database and its ticked tables, or (None, []) if nothing is shared."""
    link, tables = config.get("db_url"), config.get("bot_tables")
    if not (link and tables):
        yield None, []
        return
    try:
        yield shared_database(link), tables
    except DbError as exc:
        raise api_error(400, "query_failed", str(exc)) from None


@router.get("/databases")
def describe_databases(request: Request) -> dict:
    """Tool: `describe_databases`."""
    with _shared(_config(request)) as (database, tables):
        if database is None:
            return {"databases": []}
        found = [t for t in database.schema() if t["table"] in tables]
    # Queries run on a SQLite copy of these tables, whatever the real database is.
    return {"databases": [{"name": NAME, "dialect": "sqlite", "tables": found}]}


@router.post("/query")
def query_database(body: QueryIn, request: Request) -> dict:
    """Tool: `query_database`."""
    with _shared(_config(request)) as (database, tables):
        if database is None or body.database != NAME:
            raise api_error(404, "database_not_found", "There is no such database.")
        return database.read_shared(body.sql, tables)


@router.post("/requests")
def create_request(
    body: RequestIn, request: Request, telegram: TelegramDep, limits: LimitsDep
) -> dict:
    """Tool: `create_request`. Saved for the site's list, and sent to the admin."""
    limits.check(body.customer_telegram_id)
    config = _config(request)
    store = Requests(config.folder / "studio.db")
    try:
        lines = [line.model_dump() for line in body.lines]
        number = store.add(body.customer_name, body.phone, body.items, body.note, lines)
    except ValueError as exc:
        raise api_error(422, "invalid_request", str(exc)) from None
    note = body.note
    if body.customer_telegram_username:
        note = f"{note}\nTelegram: @{body.customer_telegram_username.lstrip('@')}".strip()
    message = operator_message(number, body.customer_name, body.phone, body.items, note, lines)
    delivery = deliver(telegram, message)
    return {
        "request_id": number,
        "delivered": delivery.delivered,
        "telegram_message_id": delivery.telegram_message_id,
    }
