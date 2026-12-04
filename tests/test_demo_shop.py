"""The demo shop works with everything that reads a shop database."""

from studio import shop
from studio.database import Database
from studio.demo_shop import make


def test_the_demo_shop_is_read_searched_and_its_stock_taken(tmp_path):
    path = tmp_path / "demo-shop.db"
    counts = make(path)
    assert counts["Product"] == 20 and counts["ProductVariant"] > 100 and counts["Order"] == 12
    database = Database(str(path))
    try:
        assert shop.fits(database)
        seen = shop.overview(database)
        assert len(seen["shelf"]) == 19  # the archived model is left out
        assert seen["orders"] and all(o["items"] for o in seen["orders"])
        assert "StoreInfo" in database.tables()
        archived = database.read('SELECT sum(i.quantity) FROM "Inventory" i JOIN "ProductVariant" v ON v.id = i."variantId" JOIN "Product" p ON p.id = v."productId" WHERE p.archived = 1')
        assert archived["rows"][0][0] == 0

        # A customer's words point at one variant, by name, colour and size.
        (line,) = shop.guess(database, "Slim jinsi qora 32 razmer, 2 ta")
        assert line["sku"] == "P06-QOR-32" and line["quantity"] == 2

        # Aida may read anything, but never write.
        rows = database.read('SELECT text FROM "StoreInfo" WHERE topic = \'Yetkazib berish\'')["rows"]
        assert "25 000" in rows[0][0]
        before = database.find_variants("P06-QOR-32")[0]["quantity"]
        database.adjust_stock([{"sku": "P06-QOR-32", "quantity": 1}], -1)
        assert database.find_variants("P06-QOR-32")[0]["quantity"] == before - 1
    finally:
        database.close()
    assert make(path) == counts  # made again, the same shop
