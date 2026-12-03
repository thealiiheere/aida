"""The user's own database: PostgreSQL, MySQL or SQLite.

Reading takes one SELECT, run where the database itself refuses to change anything.
Writing is never SQL from the AI: it names a table, values and a filter, and nothing
happens until a person presses Confirm.
"""

import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from decimal import Decimal
from pathlib import Path

from sqlalchemy import MetaData, Table, create_engine, event, func, inspect, select, text
from sqlalchemy.engine import URL, Engine, make_url
from sqlalchemy.engine.reflection import ObjectKind
from sqlalchemy.exc import SQLAlchemyError

MAX_ROWS = 100
MAX_CELL = 500
MAX_TABLES = 60
MAX_CHANGED = 50
MAX_COPIED = 5000  # rows of each table a customer's question can see
SECONDS = 10
REMEMBER = 600  # seconds the list of tables is kept before it is read again
SUMMARY_CHARS = 9000
# Bookkeeping of the database's own tools, which no customer asks about.
HIDDEN = ("_prisma_migrations", "pg_stat_statements", "pg_stat_statements_info")


class DbError(Exception):
    """Safe to show: never carries the password."""


def normalise(text: str) -> URL:
    """A pasted link, or the path of a SQLite file, as a SQLAlchemy URL."""
    text = text.strip().strip('"')
    if "://" not in text:
        if not text.lower().endswith((".db", ".sqlite", ".sqlite3")):
            raise DbError("Havola postgresql://, mysql:// yoki sqlite:/// bilan boshlanishi kerak.")
        text = f"sqlite:///{Path(text).as_posix()}"
    try:
        url = make_url(text)
    except (SQLAlchemyError, ValueError):
        raise DbError("Baza havolasi noto'g'ri yozilgan.") from None
    drivers = {
        "postgres": "postgresql+psycopg",
        "postgresql": "postgresql+psycopg",
        "mysql": "mysql+pymysql",
        "mariadb": "mysql+pymysql",
        "sqlite": "sqlite",
    }
    kind = url.drivername.split("+")[0]
    if kind not in drivers:
        raise DbError("Faqat PostgreSQL, MySQL va SQLite ulanadi.")
    url = url.set(drivername=drivers[kind])
    if kind == "sqlite" and not (url.database and Path(url.database).is_file()):
        raise DbError("SQLite fayli topilmadi. To'liq yo'lini yozing.")
    return url


class Database:
    def __init__(self, link: str):
        url = normalise(link)
        options = {}
        if url.drivername != "sqlite":
            options["connect_args"] = {"connect_timeout": SECONDS}
        self.kind = url.get_backend_name()
        self.shown = url.render_as_string(hide_password=True)
        self._engine: Engine = create_engine(url, pool_pre_ping=True, **options)
        if self.kind == "sqlite":

            @event.listens_for(self._engine, "connect")
            def foreign_keys(connection, _record):
                connection.execute("PRAGMA foreign_keys=ON")

        self._tables: list[dict] = []
        self._read_at: float | None = None
        self._reading = threading.Lock()
        with self._safely():
            with self._engine.connect():
                pass

    def close(self) -> None:
        self._engine.dispose()

    @contextmanager
    def _safely(self):
        try:
            yield
        except (SQLAlchemyError, sqlite3.Error) as exc:
            # The driver's own words, without the SQL and links SQLAlchemy adds.
            reason = str(getattr(exc, "orig", None) or type(exc).__name__)
            password = self._engine.url.password
            if password:
                reason = reason.replace(str(password), "***")
            raise DbError(reason[:300]) from None

    def _reflect(self, stale_ok: bool = False) -> list[dict]:
        """Every table and its columns, in a handful of queries however many there are.

        Asking table by table takes a minute on a database across the world.
        """
        with self._reading:
            known = self._read_at is not None
            if known and (stale_ok or time.monotonic() - self._read_at < REMEMBER):
                return self._tables
            with self._safely(), self._engine.connect() as connection:
                found = inspect(connection)
                columns = found.get_multi_columns(kind=ObjectKind.ANY)
                keys = found.get_multi_pk_constraint(kind=ObjectKind.ANY)
            tables = []
            for where, listed in sorted(columns.items(), key=lambda item: item[0][1]):
                name = where[1]
                if name in HIDDEN or name.startswith("sqlite_"):
                    continue
                key = (keys.get(where) or {}).get("constrained_columns") or []
                tables.append(
                    {
                        "table": name,
                        "columns": [
                            f"{c['name']} {c['type']}"
                            + (" PRIMARY KEY" if c["name"] in key else "")
                            for c in listed
                        ],
                        "names": [c["name"] for c in listed],
                    }
                )
            self._tables, self._read_at = tables, time.monotonic()
            return tables

    def tables(self) -> list[str]:
        return [t["table"] for t in self._reflect()]

    def schema(self, only: str | None = None) -> list[dict]:
        found = self._reflect()
        if only:
            found = [t for t in found if t["table"] == only]
            if not found:
                raise DbError(f"{only} degan jadval yo'q.")
        return [{"table": t["table"], "columns": t["columns"]} for t in found[:MAX_TABLES]]

    def summary(self, only: list[str] | None = None) -> str:
        """One line a table, names quoted as SQL needs them, for Aida's instructions."""
        quote = self._engine.dialect.identifier_preparer.quote
        lines = [
            f"{quote(t['table'])}({', '.join(quote(c) for c in t['names'])})"
            for t in self._reflect(stale_ok=True)
            if only is None or t["table"] in only
        ]
        return "\n".join(lines)[:SUMMARY_CHARS]

    def read(self, sql: str) -> dict:
        sql = sql.strip().rstrip(";").strip()
        if ";" in sql:
            raise DbError("Bitta so'rov yuboring, nuqta-vergulsiz.")
        if not re.match(r"(?i)(select|with)\b", sql):
            raise DbError("O'qish uchun faqat SELECT so'rovi mumkin.")
        if re.search(r"(?i)\binto\s+(out|dump)file\b|\bload_file\s*\(", sql):
            raise DbError("Fayllar bilan ishlash taqiqlangan.")
        with self._safely(), self._engine.connect() as connection:
            raw = connection.connection.driver_connection
            if self.kind == "sqlite":
                allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ,
                           sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}  # fmt: skip
                deadline = time.monotonic() + SECONDS
                raw.set_authorizer(
                    lambda action, *_: sqlite3.SQLITE_OK if action in allowed
                    else sqlite3.SQLITE_DENY
                )  # fmt: skip
                raw.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
            try:
                if self.kind == "postgresql":
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                    connection.exec_driver_sql(f"SET LOCAL statement_timeout = {SECONDS * 1000}")
                elif self.kind == "mysql":
                    connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                # no_parameters: a % in LIKE '%kitob%' is just a %.
                result = connection.execution_options(no_parameters=True).exec_driver_sql(sql)
                columns = list(result.keys())
                rows = result.fetchmany(MAX_ROWS + 1)
                result.close()
            finally:
                if self.kind == "sqlite":
                    # A fresh connection next time, free of the authorizer.
                    connection.invalidate()
                else:
                    connection.rollback()
        return {
            "columns": columns,
            "rows": [[_cell(v) for v in row] for row in rows[:MAX_ROWS]],
            "truncated": len(rows) > MAX_ROWS,
        }

    def read_shared(self, sql: str, shared: list[str]) -> dict:
        """A SELECT for a customer: it can reach only the tables the owner ticked.

        Those tables are copied into a throwaway SQLite database in memory and the
        query runs there, so nothing else exists for it to name, whatever the SQL.
        """
        sql = sql.strip().rstrip(";").strip()
        if ";" in sql or not re.match(r"(?i)(select|with)\b", sql):
            raise DbError("Send one SELECT statement, without a semicolon.")
        with closing(sqlite3.connect(":memory:")) as copy:
            with self._safely(), self._engine.connect() as connection:
                for name in (n for n in self.tables() if n in shared):
                    table = Table(name, MetaData(), autoload_with=connection)
                    columns = ", ".join(_quote(c.name) for c in table.columns)
                    copy.execute(f"CREATE TABLE {_quote(name)} ({columns})")
                    marks = ", ".join("?" * len(table.columns))
                    # Read as the driver gives them, so one odd date can't stop the copy.
                    quote = connection.dialect.identifier_preparer.quote
                    rows = connection.exec_driver_sql(
                        f"SELECT * FROM {quote(name)} LIMIT {MAX_COPIED}"
                    )
                    copy.executemany(
                        f"INSERT INTO {_quote(name)} VALUES ({marks})",
                        ([_copied(v) for v in row] for row in rows),
                    )
            allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ,
                       sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}  # fmt: skip
            deadline = time.monotonic() + SECONDS
            copy.set_authorizer(
                lambda action, *_: sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY
            )
            copy.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
            with self._safely():
                cursor = copy.execute(sql)
                columns = [d[0] for d in cursor.description]
                rows = cursor.fetchmany(51)
        return {
            "columns": columns,
            "rows": [[_cell(v) for v in row] for row in rows[:50]],
            "truncated": len(rows) > 50,
        }

    # --- Writing ----------------------------------------------------------------

    def _statement(self, connection, change: dict):
        """The change as a SQLAlchemy statement, and how many rows it would touch."""
        action, name = change.get("action"), change.get("table")
        values, where = change.get("values") or {}, change.get("where") or {}
        if action not in ("insert", "update", "delete"):
            raise DbError("action: insert, update yoki delete.")
        if name not in inspect(connection).get_table_names():
            raise DbError(f"{name} degan jadval yo'q.")
        if not isinstance(values, dict) or not isinstance(where, dict):
            raise DbError("values va where obyekt bo'lishi kerak.")
        table = Table(name, MetaData(), autoload_with=connection)
        if unknown := [c for c in (*values, *where) if c not in table.columns]:
            raise DbError(f"Bunday ustun yo'q: {', '.join(unknown)}")
        if any(isinstance(v, (dict, list)) for v in (*values.values(), *where.values())):
            raise DbError("Qiymatlar oddiy bo'lishi kerak.")
        if action != "delete" and not values:
            raise DbError("values bo'sh.")
        if action == "insert":
            return table.insert().values(values), 1
        if not where:
            raise DbError("where shart: butun jadvalni o'zgartirib bo'lmaydi.")
        filters = [table.columns[c] == v for c, v in where.items()]
        count = connection.execute(select(func.count()).select_from(table).where(*filters)).scalar()
        if not count:
            raise DbError("Shartga mos qator topilmadi.")
        if count > MAX_CHANGED:
            raise DbError(f"{count} ta qator o'zgaradi. Chegara: {MAX_CHANGED}.")
        statement = table.update().values(values) if action == "update" else table.delete()
        return statement.where(*filters), count

    def find_variants(self, query: str) -> list[dict]:
        """Variants whose product name, sku, colour or size has every word typed."""
        words = [w for w in re.split(r"\s+", query.lower().strip()) if w][:6]
        quote = self._engine.dialect.identifier_preparer.quote
        product, variants, inventory = quote("Product"), quote("ProductVariant"), quote("Inventory")
        fields = ["p.name", "v.sku", "v.color", "v.size"]
        if self.kind == "mysql":
            joined = "lower(CONCAT_WS(' ', " + ", ".join(fields) + "))"
        else:
            joined = "lower(" + " || ' ' || ".join(f"coalesce(CAST({f} AS TEXT), '')" for f in fields) + ")"
        where = " AND ".join(f"{joined} LIKE :w{i}" for i in range(len(words))) or "1 = 1"
        sql = text(
            f"SELECT v.sku, p.name, v.color, v.size, coalesce(i.quantity, 0) FROM {variants} v "
            f"JOIN {product} p ON p.id = v.{quote('productId')} "
            f"LEFT JOIN {inventory} i ON i.{quote('variantId')} = v.id WHERE {where} "
            "ORDER BY p.name, v.color, v.size LIMIT 40"
        )
        params = {f"w{i}": f"%{word}%" for i, word in enumerate(words)}
        with self._safely(), self._engine.connect() as connection:
            rows = connection.execute(sql, params).all()
        return [dict(zip(("sku", "name", "color", "size", "quantity"), row, strict=True)) for row in rows]

    def labels(self, skus: list[str]) -> dict[str, str]:
        """"Product · colour · size" for each sku that exists."""
        quote = self._engine.dialect.identifier_preparer.quote
        out = {}
        sql = text(
            f"SELECT p.name, v.color, v.size FROM {quote('ProductVariant')} v "
            f"JOIN {quote('Product')} p ON p.id = v.{quote('productId')} WHERE v.sku = :sku"
        )
        with self._safely(), self._engine.connect() as connection:
            for sku in skus:
                if row := connection.execute(sql, {"sku": sku}).first():
                    out[sku] = " · ".join(str(x) for x in row)
        return out

    def variants_matching(self, words: list[str]) -> list[dict]:
        """Variants that have at least one of the words in their name, sku, colour or size."""
        quote = self._engine.dialect.identifier_preparer.quote
        fields = ["p.name", "v.sku", "v.color", "v.size"]
        if self.kind == "mysql":
            joined = "lower(CONCAT_WS(' ', " + ", ".join(fields) + "))"
        else:
            joined = "lower(" + " || ' ' || ".join(f"coalesce(CAST({f} AS TEXT), '')" for f in fields) + ")"
        words = words[:12]
        if not words:
            return []
        where = " OR ".join(f"{joined} LIKE :w{i}" for i in range(len(words)))
        sql = text(
            f"SELECT v.sku, p.name, v.color, v.size, coalesce(i.quantity, 0) FROM {quote('ProductVariant')} v "
            f"JOIN {quote('Product')} p ON p.id = v.{quote('productId')} "
            f"LEFT JOIN {quote('Inventory')} i ON i.{quote('variantId')} = v.id WHERE {where} LIMIT 1500"
        )
        with self._safely(), self._engine.connect() as connection:
            rows = connection.execute(sql, {f"w{i}": f"%{w}%" for i, w in enumerate(words)}).all()
        return [dict(zip(("sku", "name", "color", "size", "quantity"), row, strict=True)) for row in rows]

    def has_sku(self, sku: str) -> bool:
        quote = self._engine.dialect.identifier_preparer.quote
        with self._safely(), self._engine.connect() as connection:
            found = connection.execute(
                text(f"SELECT 1 FROM {quote('ProductVariant')} WHERE sku = :sku"), {"sku": sku}
            ).first()
        return found is not None

    def adjust_stock(self, lines: list[dict], sign: int) -> None:
        """Take each variant's quantity off the shop's stock (sign -1), or put it back (+1).

        All of it or none: one unknown variant, or too little on the shelf, changes nothing.
        """
        quote = self._engine.dialect.identifier_preparer.quote
        inventory, variants = quote("Inventory"), quote("ProductVariant")
        by, key = quote("variantId"), quote("quantity")
        take = sign < 0
        sql = text(
            f"UPDATE {inventory} SET {key} = {key} {'-' if take else '+'} :n "
            f"WHERE {by} = (SELECT id FROM {variants} WHERE sku = :sku)"
            + (f" AND {key} >= :n" if take else "")
        )
        with self._safely(), self._engine.begin() as connection:
            for line in lines:
                if connection.execute(sql, {"n": line["quantity"], "sku": line["sku"]}).rowcount == 1:
                    continue
                have = connection.execute(
                    text(f"SELECT i.{key} FROM {inventory} i JOIN {variants} v ON v.id = i.{by} WHERE v.sku = :sku"),
                    {"sku": line["sku"]},
                ).scalar()
                if have is None:
                    raise DbError(f"{line['sku']} omborda topilmadi.")
                raise DbError(f"{line['sku']}: omborda {have} ta bor, {line['quantity']} ta kerak.")

    def preview(self, change: dict) -> int:
        with self._safely(), self._engine.connect() as connection:
            return self._statement(connection, change)[1]

    def write(self, change: dict) -> int:
        with self._safely(), self._engine.begin() as connection:
            statement, _ = self._statement(connection, change)
            changed = connection.execute(statement).rowcount
            if changed > MAX_CHANGED:
                raise DbError(f"Chegaradan oshdi ({changed} qator), bekor qilindi.")
        return changed


_open: dict[str, Database] = {}
_opening = threading.Lock()


def shared_database(link: str) -> Database:
    """One connection pool and table list per link, for requests that come one by one."""
    with _opening:
        if link not in _open:
            database = Database(link)
            if database.kind == "sqlite":
                return database  # opening a file costs nothing, so none is held open
            _open[link] = database
        return _open[link]


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _copied(value):
    if value is None or isinstance(value, (int, float, str, bytes)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    return str(value)


def _cell(value):
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, bytes):
        return f"<{len(value)} bayt>"
    return str(value)[:MAX_CELL]
