"""Orders: turns a checkout into an order.

Three steps: reserve the stock (inventory), charge the customer (payments),
then save the order in SQLite. If charging fails, the stock is given back.
"""

from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, Field

from app.common import call, create_app, log, now_iso, open_db

app, settings = create_app(
    {
        "INVENTORY_TIMEOUT_MS": 3000,
        "PAYMENTS_TIMEOUT_MS": 3000,
        # A feature flag: new code that ships switched off and can be turned on later.
        "NEW_PRICING_ENGINE": False,
    }
)

with open_db() as db:
    db.execute(
        "CREATE TABLE IF NOT EXISTS orders ("
        " id TEXT PRIMARY KEY, item_id TEXT NOT NULL, qty INTEGER NOT NULL, amount REAL NOT NULL,"
        " transaction_id TEXT NOT NULL, created_at TEXT NOT NULL)"
    )


class NewOrder(BaseModel):
    item_id: str
    qty: int = Field(1, ge=1)


class PricingError(Exception):
    pass


# The new pricing engine's discounts. It has a bug: some products have no rule.
NEW_PRICING_DISCOUNTS = {"tshirt": 0.9, "hoodie": 0.8, "cap": 0.95}


def price_order(item_id: str, unit_price: float, qty: int) -> float:
    amount = unit_price * qty
    if settings.get("NEW_PRICING_ENGINE"):
        if item_id not in NEW_PRICING_DISCOUNTS:
            raise PricingError(f"no discount rule for product {item_id!r}")
        amount *= NEW_PRICING_DISCOUNTS[item_id]
    return round(amount, 2)


async def give_back_stock(order: NewOrder) -> None:
    try:
        await call("inventory", "POST", "/release", settings.get("INVENTORY_TIMEOUT_MS"), order.model_dump())
    except HTTPException:
        log("WARNING", "could not give stock back to inventory", item_id=order.item_id, qty=order.qty)


@app.post("/orders")
async def create_order(order: NewOrder):
    order_id = uuid4().hex[:12]
    stock = await call("inventory", "POST", "/reserve", settings.get("INVENTORY_TIMEOUT_MS"), order.model_dump())
    try:
        amount = price_order(order.item_id, stock["price"], order.qty)
        payment = await call(
            "payments", "POST", "/charge", settings.get("PAYMENTS_TIMEOUT_MS"), {"order_id": order_id, "amount": amount}
        )
    except Exception:
        await give_back_stock(order)
        raise

    with open_db() as db:
        db.execute(
            "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)",
            (order_id, order.item_id, order.qty, amount, payment["transaction_id"], now_iso()),
        )
    log("INFO", "order created", order_id=order_id, item_id=order.item_id, amount=amount)
    return {"order_id": order_id, "amount": amount, "status": "paid"}
