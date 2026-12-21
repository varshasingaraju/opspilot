"""Bank: stands in for a real outside bank. Normally approves a payment in 50-120 ms."""

import asyncio
import random
from uuid import uuid4

from pydantic import BaseModel

from app.common import create_app

app, settings = create_app({})


class Payment(BaseModel):
    order_id: str
    amount: float


@app.post("/pay")
async def pay(payment: Payment):
    await asyncio.sleep(random.uniform(0.05, 0.12))
    return {"approved": True, "transaction_id": "tx_" + uuid4().hex[:10]}
