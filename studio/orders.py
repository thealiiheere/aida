"""Zayavkalar: what customers asked for, waiting for a human operator."""

import json
import re
import sqlite3
from contextlib import closing
from html import escape
from pathlib import Path

STATUSES = ("new", "contacted", "done", "cancelled")
MAX_LINES = 20


def clean_lines(lines) -> list[dict]:
    """The variants asked for, as [{"sku": ..., "quantity": ...}], one entry a sku."""
    if not lines:
        return []
    if not isinstance(lines, list) or len(lines) > MAX_LINES:
        raise ValueError("lines: ro'yxat bo'lsin, ko'pi bilan 20 ta.")
    merged: dict[str, int] = {}
    names: dict[str, str] = {}
    for line in lines:
        try:
            sku, quantity = str(line["sku"]).strip(), int(line["quantity"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("Har bir qatorda sku va quantity bo'lsin.") from None
        if not sku or len(sku) > 80 or not 1 <= quantity <= 99:
            raise ValueError("sku bo'sh bo'lmasin, quantity 1 dan 99 gacha.")
        merged[sku] = merged.get(sku, 0) + quantity
        if label := str(line.get("label") or "").strip()[:200]:
            names[sku] = label
    return [
        {"sku": sku, "quantity": quantity, **({"label": names[sku]} if sku in names else {})}
        for sku, quantity in merged.items()
    ]


class Requests:
    def __init__(self, path: Path):
        self._path = path
        self._run(
            "CREATE TABLE IF NOT EXISTS requests (id INTEGER PRIMARY KEY, "
            "created TEXT DEFAULT (datetime('now', 'localtime')), name TEXT, phone TEXT, "
            "items TEXT, note TEXT, status TEXT DEFAULT 'new')"
        )
        have = {row["name"] for row in self._run("PRAGMA table_info(requests)")[0]}
        if "lines" not in have:
            self._run("ALTER TABLE requests ADD COLUMN lines TEXT DEFAULT '[]'")
        if "stock_taken" not in have:
            self._run("ALTER TABLE requests ADD COLUMN stock_taken INTEGER DEFAULT 0")

    def _run(self, sql: str, values: tuple = ()):
        with closing(sqlite3.connect(self._path, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            with db:
                cursor = db.execute(sql, values)
                return [dict(row) for row in cursor.fetchall()], cursor.lastrowid, cursor.rowcount

    def add(self, name: str, phone: str, items: str, note: str = "", lines=None) -> int:
        name, phone, items = name.strip()[:100], phone.strip()[:30], items.strip()[:1000]
        if not name or not items:
            raise ValueError("Mijoz ismi va nima kerakligi shart.")
        if not re.fullmatch(r"\+?[\d\s()-]+", phone) or len(re.sub(r"\D", "", phone)) < 7:
            raise ValueError("Telefon raqami noto'g'ri. Mijozdan qayta so'rang.")
        wanted = clean_lines(lines)
        same, _, _ = self._run(
            "SELECT id FROM requests WHERE phone = ? AND items = ? AND status = 'new'",
            (phone, items),
        )
        if same:
            return same[0]["id"]
        _, number, _ = self._run(
            "INSERT INTO requests (name, phone, items, note, lines) VALUES (?, ?, ?, ?, ?)",
            (name, phone, items, note.strip()[:1000], json.dumps(wanted)),
        )
        return number

    @staticmethod
    def _shaped(row: dict) -> dict:
        row["lines"] = json.loads(row.get("lines") or "[]")
        row["stock_taken"] = bool(row.get("stock_taken"))
        return row

    def all(self) -> list[dict]:
        return [self._shaped(r) for r in self._run("SELECT * FROM requests ORDER BY id DESC LIMIT 200")[0]]

    def get(self, number: int) -> dict | None:
        found = self._run("SELECT * FROM requests WHERE id = ?", (number,))[0]
        return self._shaped(found[0]) if found else None

    def set_lines(self, number: int, lines: list[dict]) -> None:
        self._run("UPDATE requests SET lines = ? WHERE id = ?", (json.dumps(clean_lines(lines)), number))

    def set_stock_taken(self, number: int, taken: bool) -> None:
        self._run("UPDATE requests SET stock_taken = ? WHERE id = ?", (int(taken), number))

    def set_status(self, number: int, status: str) -> bool:
        if status not in STATUSES:
            raise ValueError("bad status")
        return bool(self._run("UPDATE requests SET status = ? WHERE id = ?", (status, number))[2])


def operator_message(number: int, name: str, phone: str, items: str, note: str = "", lines=None) -> str:
    """The Telegram message that asks an operator to get in touch."""
    out = [
        f"🆕 <b>Yangi zayavka #{number}</b>",
        f"👤 {escape(name)}",
        f"📞 {escape(phone)}",
        f"📦 {escape(items)}",
    ]
    if wanted := [f"{escape(x.get('label') or x['sku'])} × {x['quantity']}" for x in clean_lines(lines)]:
        out.append("🔖 " + ", ".join(wanted))
    if note:
        out.append(f"📝 {escape(note)}")
    out.append("Operator, mijoz bilan bog'laning.")
    return "\n".join(out)
