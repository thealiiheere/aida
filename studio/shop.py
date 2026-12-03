"""Products, stock and orders from the connected shop database, read-only.

For a shop with Product, ProductVariant, Inventory, Order and OrderItem tables (the
layout Prisma shop templates make). The SQL here is fixed: nothing typed reaches it.
"""

import re

from .database import Database, DbError

NEEDED = {"Product", "ProductVariant", "Inventory", "Brand", "Category", "Order", "OrderItem"}

SHELF = """
SELECT p.name, b.name, c.name, p.price, p."oldPrice",
  (SELECT coalesce(sum(i.quantity), 0) FROM "ProductVariant" v
     JOIN "Inventory" i ON i."variantId" = v.id WHERE v."productId" = p.id),
  (SELECT coalesce(sum(o.quantity), 0) FROM "ProductVariant" v
     JOIN "OrderItem" o ON o."variantId" = v.id WHERE v."productId" = p.id),
  p.demo
FROM "Product" p
LEFT JOIN "Brand" b ON b.id = p."brandId"
LEFT JOIN "Category" c ON c.id = p."categoryId"
WHERE NOT p.archived
ORDER BY b.name, p.name
"""
COUNTS = 'SELECT status, count(*), coalesce(sum(total), 0) FROM "Order" GROUP BY status'
# One row an item, newest orders first: one trip to a database that may be far away.
ORDERS = """
SELECT o.number, o."createdAt", o."firstName", o."lastName", o.phone, o.region, o.city,
  o.address, o.total, o.currency, o.status, i.name, i.size, i.quantity
FROM (SELECT * FROM "Order" ORDER BY "createdAt" DESC LIMIT 30) o
LEFT JOIN "OrderItem" i ON i."orderId" = o.id
ORDER BY o."createdAt" DESC, o.number
"""


NOISE = {"razmer", "razmerli", "o'lcham", "o'lchamli", "olcham", "dona", "ta", "ombor", "kerak",
         "bor", "bormi", "uchun", "rang", "rangli", "rangda", "iltimos", "menga", "men"}  # fmt: skip
COUNT = re.compile(r"(?:(\d{1,2})\s*(?:ta|dona|ta\b|шт)|[x×]\s*(\d{1,2}))", re.IGNORECASE)


def guess(database: Database, request: str) -> list[dict] | None:
    """The one variant a request's words point at, as lines; None unless it is clear.

    Words are weighed against each variant's name, colour and size: the best must be alone
    at the top. "Mom jinsi, 28" with three colours is not clear, so a person chooses.
    """
    text = request.lower().replace("’", "'").replace("`", "'").replace("ʻ", "'")
    asked = COUNT.search(text)
    quantity = int(asked.group(1) or asked.group(2)) if asked else 1
    rest = COUNT.sub(" ", text)
    sizes = set(re.findall(r"\d+", rest))
    words = {w for w in re.findall(r"[^\W\d_][\w']*", rest) if len(w) >= 3 and w not in NOISE}
    if not words:
        return None
    found = database.variants_matching(sorted(words | sizes))
    best, top = 0, []
    for v in found:
        have = f"{v['name']} {v['color']}".lower()
        score = sum(w in have for w in words) + sum(str(v["size"]).lower() == s for s in sizes)
        if score > best:
            best, top = score, [v]
        elif score == best:
            top.append(v)
    if best < 2 or len(top) != 1 or top[0]["quantity"] < 1:
        return None
    v = top[0]
    return [{"sku": v["sku"], "quantity": max(1, min(quantity, 99)), "label": f"{v['name']} · {v['color']} · {v['size']}"}]


def fits(database: Database) -> bool:
    return NEEDED <= set(database.tables())


def overview(database: Database) -> dict:
    if not fits(database):
        raise DbError("Bu bazada do'kon jadvallari (Product, Inventory, Order) topilmadi.")
    shelf = [
        dict(zip(("title", "brand", "category", "price", "old_price", "on_shelf", "ordered",
                  "demo"), row, strict=True))
        for row in database.read(SHELF)["rows"]
    ]  # fmt: skip
    counts = {
        status: {"count": count, "total": total}
        for status, count, total in database.read(COUNTS)["rows"]
    }
    orders: dict[str, dict] = {}
    for row in database.read(ORDERS)["rows"]:
        number, created, first, last, phone, region, city, address = row[:8]
        total, currency, status, item, size, quantity = row[8:]
        order = orders.setdefault(
            number,
            {
                "number": number,
                "created_at": created,
                "customer": " ".join(filter(None, (first, last))),
                "phone": phone,
                "address": ", ".join(filter(None, (region, city, address))),
                "total": total,
                "currency": currency,
                "status": status,
                "items": [],
            },
        )
        if item:
            order["items"].append(f"{item} ({size}) x {quantity}")
    return {"counts": counts, "orders": list(orders.values()), "shelf": shelf}
