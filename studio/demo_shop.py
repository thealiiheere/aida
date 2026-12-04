"""A demo clothing and shoe shop for Aida to read and take orders from.

    uv run python -m studio.demo_shop studio/data/demo-shop.db

It has the tables the dashboard's shop pages read (Brand, Category, Product,
ProductVariant, Inventory, Order, OrderItem, laid out as Prisma shop templates make them)
and StoreInfo: delivery, payment and returns in words, for customers' questions. Connect it
in the dashboard's database section by its path. Making it again replaces it.
"""

import random
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

SCHEMA = """
CREATE TABLE "Brand" (id TEXT PRIMARY KEY, name TEXT NOT NULL, country TEXT);
CREATE TABLE "Category" (id TEXT PRIMARY KEY, name TEXT NOT NULL, slug TEXT);
CREATE TABLE "Product" (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT, material TEXT,
    price INTEGER NOT NULL, "oldPrice" INTEGER, currency TEXT DEFAULT 'UZS',
    "brandId" TEXT REFERENCES "Brand"(id), "categoryId" TEXT REFERENCES "Category"(id),
    archived INTEGER DEFAULT 0, demo INTEGER DEFAULT 1, "createdAt" TEXT
);
CREATE TABLE "ProductVariant" (
    id TEXT PRIMARY KEY, "productId" TEXT NOT NULL REFERENCES "Product"(id),
    sku TEXT NOT NULL UNIQUE, color TEXT, size TEXT
);
CREATE TABLE "Inventory" (
    id TEXT PRIMARY KEY, "variantId" TEXT NOT NULL UNIQUE REFERENCES "ProductVariant"(id),
    quantity INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE "Order" (
    id TEXT PRIMARY KEY, number TEXT NOT NULL UNIQUE, "createdAt" TEXT,
    "firstName" TEXT, "lastName" TEXT, phone TEXT, region TEXT, city TEXT, address TEXT,
    total INTEGER, currency TEXT DEFAULT 'UZS', status TEXT
);
CREATE TABLE "OrderItem" (
    id TEXT PRIMARY KEY, "orderId" TEXT NOT NULL REFERENCES "Order"(id),
    "variantId" TEXT REFERENCES "ProductVariant"(id), name TEXT, size TEXT,
    quantity INTEGER, price INTEGER
);
CREATE TABLE "StoreInfo" (topic TEXT PRIMARY KEY, text TEXT NOT NULL);
"""

BRANDS = [
    ("b1", "Urban Line", "O'zbekiston"),
    ("b2", "Samarqand Textile", "O'zbekiston"),
    ("b3", "Nordwind", "Turkiya"),
    ("b4", "StepUp", "Turkiya"),
    ("b5", "Denim Co", "Bangladesh"),
]
CATEGORIES = [
    ("c1", "Futbolkalar", "futbolkalar"),
    ("c2", "Jinsilar", "jinsilar"),
    ("c3", "Ko'ylaklar", "koylaklar"),
    ("c4", "Kurtkalar", "kurtkalar"),
    ("c5", "Krossovkalar", "krossovkalar"),
    ("c6", "Aksessuarlar", "aksessuarlar"),
]
CLOTHES = ["S", "M", "L", "XL"]
JEANS = ["28", "30", "32", "34"]
SHOES = ["39", "40", "41", "42", "43", "44"]
ONE = ["Yagona"]

# name, description, material, price, old price, brand, category, colours, sizes, archived
PRODUCTS = [
    ("Basic futbolka", "Har kunlik oddiy futbolka, yumshoq va ter o'tkazadi.", "100% paxta",
     89000, None, "b2", "c1", ["Qora", "Oq", "Kulrang"], CLOTHES, 0),
    ("Oversize futbolka", "Keng bichimli futbolka, yelkasi tushgan.", "Paxta, 220 g/m²",
     129000, 159000, "b1", "c1", ["Qora", "Bej", "Ko'k"], CLOTHES, 0),
    ("Polo futbolka", "Yoqali polo, ofis va dam olish uchun.", "Paxta pike",
     149000, None, "b3", "c1", ["Oq", "To'q ko'k"], CLOTHES, 0),
    ("Printli futbolka \"Samarqand\"", "Registon rasmi tushirilgan futbolka.", "100% paxta",
     109000, None, "b2", "c1", ["Oq"], CLOTHES, 0),
    ("Mom jinsi", "Beli baland, keng bichimli ayollar jinsisi.", "Denim, 98% paxta",
     239000, None, "b5", "c2", ["Ko'k", "Och ko'k", "Qora"], JEANS, 0),
    ("Slim jinsi", "Tor bichimli erkaklar jinsisi, cho'ziluvchan.", "Denim, 2% elastan",
     259000, 299000, "b5", "c2", ["To'q ko'k", "Qora"], JEANS, 0),
    ("Straight jinsi", "To'g'ri bichimli klassik jinsi.", "Denim, 100% paxta",
     249000, None, "b3", "c2", ["Ko'k"], JEANS, 0),
    ("Oksford ko'ylak", "Klassik oksford ko'ylak, uzun yengli.", "Paxta oksford",
     199000, None, "b3", "c3", ["Oq", "Havorang"], CLOTHES, 0),
    ("Zig'ir ko'ylak", "Yozgi yengil ko'ylak, issiqda qulay.", "100% zig'ir",
     229000, 269000, "b2", "c3", ["Bej", "Oq"], CLOTHES, 0),
    ("Katak ko'ylak", "Flanel katak ko'ylak.", "Paxta flanel",
     189000, None, "b1", "c3", ["Qizil", "Yashil"], CLOTHES, 0),
    ("Puxovik", "Qishki issiq kurtka, kapyushonli, -20°C gacha.", "Poliester, sintepon",
     599000, 749000, "b3", "c4", ["Qora", "Xaki"], CLOTHES, 0),
    ("Bomber kurtka", "Kuz-bahor uchun yengil bomber.", "Neylon",
     389000, None, "b1", "c4", ["Qora", "Xaki"], CLOTHES, 0),
    ("Denim kurtka", "Klassik jinsi kurtka.", "Denim",
     349000, None, "b5", "c4", ["Ko'k"], CLOTHES, 0),
    ("Run Pro krossovka", "Yugurish uchun yengil krossovka, yumshoq taglik.", "To'r, EVA taglik",
     459000, None, "b4", "c5", ["Qora", "Oq"], SHOES, 0),
    ("City krossovka", "Har kunlik shahar krossovkasi.", "Eko-teri",
     389000, 429000, "b4", "c5", ["Oq", "Bej"], SHOES, 0),
    ("Trek botinka", "Tog' va qish uchun suv o'tkazmaydigan botinka.", "Nubuk, rezina taglik",
     549000, None, "b4", "c5", ["Jigarrang"], SHOES, 0),
    ("Beysbolka", "Sozlanadigan beysbolka.", "Paxta",
     69000, None, "b1", "c6", ["Qora", "Oq", "Bej"], ONE, 0),
    ("Teri kamar", "Haqiqiy teridan kamar.", "Teri",
     119000, None, "b2", "c6", ["Qora", "Jigarrang"], ONE, 0),
    ("Ryukzak Urban", "Noutbuk uchun bo'limli ryukzak, 20 L.", "Suv o'tkazmaydigan mato",
     279000, None, "b1", "c6", ["Qora", "Kulrang"], ONE, 0),
    ("Eski model krossovka", "Sotuvdan olingan model.", "Teri",
     299000, None, "b4", "c5", ["Oq"], SHOES, 1),
]

INFO = [
    ("Do'kon", "Urban Style: kiyim va poyabzal do'koni. Toshkent, Chilonzor tumani, Bunyodkor "
     "ko'chasi 12. Har kuni 10:00 dan 21:00 gacha. Telefon: +998 71 200 00 00."),
    ("Yetkazib berish", "Toshkent shahri bo'ylab 1 kunda, 25 000 so'm; 500 000 so'mdan ortiq "
     "buyurtmaga bepul. Viloyatlarga 2-4 kunda, 35 000 so'm, BTS yoki Yandex orqali."),
    ("To'lov", "Click, Payme, Uzum karta yoki yetkazib berilganda naqd pul bilan. Viloyatlarga "
     "faqat oldindan to'lov."),
    ("Qaytarish", "Kiyilmagan, yorlig'i bor tovarni 14 kun ichida qaytarish yoki almashtirish "
     "mumkin. Aksiyadagi tovarni faqat almashtirish mumkin."),
    ("O'lcham", "Kiyimlar: S (44-46), M (48), L (50-52), XL (54). Jinsilar bel o'lchami "
     "dyuymda: 28, 30, 32, 34. Poyabzal Yevropa o'lchamida, 39 dan 44 gacha."),
    ("Kafolat", "Poyabzalga 30 kunlik kafolat: taglik ko'chsa yoki tikuv so'kilsa almashtiriladi."),
]

PEOPLE = [
    ("Aziza", "Karimova", "+998 90 123 45 67", "Toshkent", "Toshkent", "Yunusobod 4-mavze, 12-uy"),
    ("Jasur", "Toshmatov", "+998 93 555 12 34", "Samarqand", "Samarqand", "Registon ko'chasi 5"),
    ("Malika", "Rahimova", "+998 97 700 88 99", "Toshkent", "Toshkent", "Chilonzor 9-kvartal, 3-uy"),
    ("Bobur", "Aliyev", "+998 91 234 56 78", "Farg'ona", "Qo'qon", "Navoiy ko'chasi 18"),
    ("Dilnoza", "Yusupova", "+998 99 876 54 32", "Buxoro", "Buxoro", "Mustaqillik ko'chasi 41"),
    ("Sardor", "Qodirov", "+998 94 111 22 33", "Toshkent", "Toshkent", "Mirzo Ulug'bek, Buyuk Ipak Yo'li 70"),
]
STATUSES = ["DELIVERED", "DELIVERED", "DELIVERED", "SHIPPED", "PROCESSING", "NEW", "NEW", "CANCELLED"]
COLOR_CODES = {"Qora": "QOR", "Oq": "OQ", "Kulrang": "KUL", "Bej": "BEJ", "Ko'k": "KOK",
               "Och ko'k": "OKK", "To'q ko'k": "TKK", "Havorang": "HAV", "Qizil": "QIZ",
               "Yashil": "YAS", "Xaki": "XAK", "Jigarrang": "JIG"}  # fmt: skip


def make(path: Path, seed: int = 7) -> dict:
    """Write the demo shop to path, replacing any file there. Says what it holds."""
    chance = random.Random(seed)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    now = datetime(2026, 12, 1, 12, 0)
    variants: list[tuple] = []  # on sale: (id, product id, name, size, price)
    made = 0
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(SCHEMA)
        db.executemany('INSERT INTO "Brand" VALUES (?, ?, ?)', BRANDS)
        db.executemany('INSERT INTO "Category" VALUES (?, ?, ?)', CATEGORIES)
        db.executemany('INSERT INTO "StoreInfo" VALUES (?, ?)', INFO)
        for n, (name, about, material, price, old, brand, category, colours, sizes, archived) in enumerate(
            PRODUCTS, 1
        ):
            product = f"p{n:02}"
            created = (now - timedelta(days=chance.randint(20, 300))).isoformat(timespec="seconds")
            db.execute(
                'INSERT INTO "Product" VALUES (?, ?, ?, ?, ?, ?, \'UZS\', ?, ?, ?, 1, ?)',
                (product, name, about, material, price, old, brand, category, archived, created),
            )
            for colour in colours:
                for size in sizes:
                    made += 1
                    variant = f"v{made:03}"
                    sku = f"P{n:02}-{COLOR_CODES[colour]}-{size if size != 'Yagona' else 'ONE'}"
                    # Mostly in stock; now and then sold out, and the edge sizes run low.
                    stock = 0 if chance.random() < 0.12 else chance.randint(1, 4 if size in ("S", "XL", "39", "44") else 15)
                    if archived:  # withdrawn from sale: nothing left
                        stock = 0
                    db.execute('INSERT INTO "ProductVariant" VALUES (?, ?, ?, ?, ?)', (variant, product, sku, colour, size))
                    db.execute('INSERT INTO "Inventory" VALUES (?, ?, ?)', (f"i{variant[1:]}", variant, stock))
                    if not archived:
                        variants.append((variant, product, name, size, price))
        for n in range(1, 13):
            first, last, phone, region, city, address = chance.choice(PEOPLE)
            picked = chance.sample(variants, chance.randint(1, 3))
            items = [(v, chance.randint(1, 2)) for v in picked]
            total = sum(v[4] * q for v, q in items)
            order = f"o{n:02}"
            created = (now - timedelta(days=30 - 2 * n, hours=chance.randint(0, 9))).isoformat(timespec="seconds")
            status = STATUSES[n % len(STATUSES)] if n < 11 else "NEW"
            db.execute(
                'INSERT INTO "Order" VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, \'UZS\', ?)',
                (order, f"US-{1000 + n}", created, first, last, phone, region, city, address, total, status),
            )
            for k, ((variant, _, name, size, price), quantity) in enumerate(items, 1):
                db.execute(
                    'INSERT INTO "OrderItem" VALUES (?, ?, ?, ?, ?, ?, ?)',
                    (f"{order}-{k}", order, variant, name, size, quantity, price),
                )
        counts = {t: db.execute(f'SELECT count(*) FROM "{t}"').fetchone()[0]
                  for t in ("Product", "ProductVariant", "Order")}  # fmt: skip
    return counts


def main() -> int:
    if len(sys.argv) != 2 or not sys.argv[1].endswith(".db"):
        print("uv run python -m studio.demo_shop <path ending in .db>")
        return 2
    path = Path(sys.argv[1]).resolve()
    counts = make(path)
    print(f"{path}: {counts['Product']} products, {counts['ProductVariant']} variants, {counts['Order']} orders.")
    print("Connect it in the dashboard's database section with this path.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
