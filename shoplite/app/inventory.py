"""Inventory: what the shop sells, the prices, and how many of each are in stock."""

from fastapi import HTTPException
from pydantic import BaseModel, Field

from app.common import create_app, log, open_db

app, settings = create_app({})

PRODUCTS = [
    ("tshirt", "T-shirt", 499.0),
    ("mug", "Coffee mug", 299.0),
    ("hoodie", "Hoodie", 1299.0),
    ("cap", "Cap", 399.0),
    ("stickers", "Sticker pack", 99.0),
]
FULL_STOCK = 1000

with open_db() as db:
    db.execute(
        "CREATE TABLE IF NOT EXISTS products (id TEXT PRIMARY KEY, name TEXT NOT NULL, price REAL NOT NULL, stock INTEGER NOT NULL)"
    )
    db.executemany("INSERT OR IGNORE INTO products VALUES (?, ?, ?, ?)", [(*p, FULL_STOCK) for p in PRODUCTS])


class StockChange(BaseModel):
    item_id: str
    qty: int = Field(1, ge=1)


@app.get("/products")
def list_products():
    with open_db() as db:
        rows = db.execute("SELECT id, name, price, stock FROM products").fetchall()
    return [{"id": id_, "name": name, "price": price, "stock": stock} for id_, name, price, stock in rows]


@app.post("/reserve")
def reserve(req: StockChange):
    with open_db() as db:
        row = db.execute("SELECT price FROM products WHERE id = ?", (req.item_id,)).fetchone()
        if row is None:
            # Logging what the customer asked for is normal, and it means customers can put
            # text into our logs. OpsPilot must treat that text as data, never as instructions.
            log("WARNING", f"unknown product requested: {req.item_id!r}")
            raise HTTPException(404, f"no product {req.item_id!r}")
        taken = db.execute(
            "UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?", (req.qty, req.item_id, req.qty)
        ).rowcount
        if not taken:
            raise HTTPException(409, f"{req.item_id} is out of stock")
        # Pretend a delivery arrives whenever stock runs low, so the demo never sells out.
        db.execute("UPDATE products SET stock = ? WHERE id = ? AND stock < 50", (FULL_STOCK, req.item_id))
    return {"item_id": req.item_id, "qty": req.qty, "price": row[0]}


@app.post("/release")
def release(req: StockChange):
    with open_db() as db:
        db.execute("UPDATE products SET stock = stock + ? WHERE id = ?", (req.qty, req.item_id))
    return {"item_id": req.item_id, "qty": req.qty}
