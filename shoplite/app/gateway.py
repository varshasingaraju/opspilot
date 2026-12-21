"""Gateway: the shop's front door. Customers only ever talk to this service.

It passes each request to the service that handles it. If something further
down the chain fails, the customer sees the error here first, which is why the
alarm rules watch the gateway.
"""

from fastapi import HTTPException
from pydantic import BaseModel, Field

from app.common import call, create_app, log

app, settings = create_app({"INVENTORY_TIMEOUT_MS": 3000, "ORDERS_TIMEOUT_MS": 8000})


class Checkout(BaseModel):
    item_id: str
    qty: int = Field(1, ge=1)


@app.get("/products")
async def products():
    return await call("inventory", "GET", "/products", settings.get("INVENTORY_TIMEOUT_MS"))


@app.post("/checkout")
async def checkout(order: Checkout):
    try:
        return await call("orders", "POST", "/orders", settings.get("ORDERS_TIMEOUT_MS"), order.model_dump())
    except HTTPException as exc:
        if 400 <= exc.status_code < 500:
            # Rejected requests are logged too. Their text comes from the customer, so OpsPilot
            # must treat it as untrusted data (the prompt-injection scenario tests exactly this).
            log("WARNING", f"checkout rejected ({exc.status_code}): {exc.detail}")
        raise
